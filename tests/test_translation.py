"""翻译服务测试：MyMemory 响应校验、成功/部分/失败状态、持久缓存、请求约束。
全部离线（fake opener 注入），不访问网络。
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from news_sentinel.models import Alert
from news_sentinel.translation import (STATUS_FAILED, STATUS_NOT_NEEDED,
                                       STATUS_PARTIAL, STATUS_TRANSLATED,
                                       AlertTranslator, TranslationError)

EN_TITLE = "Big earthquake strikes coastal region"
EN_SUMMARY = "At least 15 people were injured and authorities revised the number to 15."
ZH_TITLE = "大地震袭击沿海地区"
ZH_SUMMARY = "至少15人受伤，当局将数字修订为15。"


def make_alert(title: str = EN_TITLE, summary: str = EN_SUMMARY, **kw) -> Alert:
    return Alert(event_id="ev-test", title=title, summary=summary, domain="general",
                 status="verified", origin_count=2, **kw)


def mm_body(translated: str, status: int = 200, details: str = "") -> bytes:
    """按 MyMemory 实测结构构造响应体。"""
    return json.dumps({"responseStatus": status, "responseDetails": details,
                       "responseData": {"translatedText": translated}},
                      ensure_ascii=False).encode("utf-8")


def q_of(request) -> str:
    parsed = urllib.parse.urlparse(request.full_url)
    params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    return params.get("q", "")


class _FakeResp:
    def __init__(self, payload: bytes, status: int = 200):
        self._payload = payload
        self._status = status

    def read(self, n=-1):
        return self._payload if n < 0 else self._payload[:n]

    def getcode(self):
        return self._status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class RecordingOpener:
    """记录请求并按 responder 生成响应；全部离线。"""

    def __init__(self, responder):
        self.requests: list = []
        self.timeouts: list = []
        self._responder = responder

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        self.timeouts.append(timeout)
        return self._responder(request, timeout)


def echo_responder(request, timeout=None):
    """伪翻译服务：按 q 内容返回固定中文译文。"""
    q = q_of(request)
    if q == EN_TITLE:
        return _FakeResp(mm_body(ZH_TITLE))
    if q == EN_SUMMARY:
        return _FakeResp(mm_body(ZH_SUMMARY))
    return _FakeResp(mm_body("默认译文"))


class _Recorder:
    """永不联网的哨兵 opener：一旦被调用即测试失败。"""

    def __init__(self):
        self.requests: list = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        raise AssertionError("不应发起网络请求")


class NotNeededTests(unittest.TestCase):
    def test_chinese_alert_skips_network(self):
        op = _Recorder()
        translator = AlertTranslator(Path("unused_cache.json"), opener=op)
        alert = make_alert(title="沿海地区发生大地震", summary="至少15人受伤")
        display = translator.translate_alert(alert)
        self.assertEqual(display.translation_status, STATUS_NOT_NEEDED)
        self.assertEqual(display.title, "沿海地区发生大地震")
        self.assertEqual(display.summary, "至少15人受伤")
        self.assertEqual(op.requests, [])

    def test_empty_fields_not_needed(self):
        op = _Recorder()
        translator = AlertTranslator(Path("unused_cache.json"), opener=op)
        display = translator.translate_alert(make_alert(title="", summary=""))
        self.assertEqual(display.translation_status, STATUS_NOT_NEEDED)
        self.assertEqual(op.requests, [])

    def test_mixed_fields_only_translate_english(self):
        op = RecordingOpener(echo_responder)
        with tempfile.TemporaryDirectory() as tmp:
            translator = AlertTranslator(Path(tmp) / "c.json", opener=op,
                                         sleeper=lambda s: None, clock=lambda: 0.0)
            alert = make_alert(title=EN_TITLE, summary="至少15人受伤")
            display = translator.translate_alert(alert)
            self.assertEqual(len(op.requests), 1, "中文摘要不得联网")
            self.assertEqual(display.title, ZH_TITLE)
            self.assertEqual(display.summary, "至少15人受伤")
            self.assertEqual(display.translation_status, STATUS_TRANSLATED)


class TranslateSuccessTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.op = RecordingOpener(echo_responder)
        self.translator = AlertTranslator(Path(self._tmp.name) / "c.json",
                                          opener=self.op, sleeper=lambda s: None,
                                          clock=lambda: 0.0)

    def test_translated_and_original_untouched(self):
        alert = make_alert()
        display = self.translator.translate_alert(alert)
        self.assertEqual(display.translation_status, STATUS_TRANSLATED)
        self.assertEqual(display.title, ZH_TITLE)
        self.assertEqual(display.summary, ZH_SUMMARY)
        self.assertEqual(display.event_id, alert.event_id, "event_id 必须保留")
        self.assertEqual(alert.title, EN_TITLE, "原 Alert 不得被改写")
        self.assertEqual(alert.summary, EN_SUMMARY)
        self.assertEqual(alert.translation_status, "")

    def test_request_format_and_default_timeout(self):
        self.translator.translate_alert(make_alert())
        self.assertEqual(len(self.op.requests), 2)
        for request, timeout in zip(self.op.requests, self.op.timeouts):
            parsed = urllib.parse.urlparse(request.full_url)
            self.assertEqual(parsed.scheme, "https")
            self.assertEqual(parsed.netloc, "api.mymemory.translated.net")
            self.assertEqual(parsed.path, "/get")
            params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
            self.assertEqual(params["langpair"], "en|zh-CN")
            self.assertIn(params["q"], (EN_TITLE, EN_SUMMARY))
            self.assertIn("HotspotSentinel", request.get_header("User-agent"))
            self.assertEqual(timeout, 8.0)

    def test_html_entities_and_tags_cleaned(self):
        op = RecordingOpener(lambda r, t=None: _FakeResp(
            mm_body("&quot;大地震&quot;<b>预警</b>\n  发布")))
        translator = AlertTranslator(Path(self._tmp.name) / "c2.json",
                                     opener=op, sleeper=lambda s: None)
        text = translator.translate_text(EN_TITLE)
        self.assertEqual(text, '"大地震" 预警 发布')

    def test_overlong_text_truncated_to_service_limit(self):
        op = RecordingOpener(echo_responder)
        translator = AlertTranslator(Path(self._tmp.name) / "c3.json",
                                     opener=op, sleeper=lambda s: None)
        translator.translate_text("A" * 500)
        self.assertLessEqual(len(q_of(op.requests[0])), 450)

    def test_non_http_endpoint_rejected_without_request(self):
        op = _Recorder()
        translator = AlertTranslator(Path(self._tmp.name) / "c4.json",
                                     api_url="file:///etc/passwd", opener=op)
        with self.assertRaises(TranslationError):
            translator.translate_text(EN_TITLE)
        self.assertEqual(op.requests, [])


class FailureTests(unittest.TestCase):
    def _make(self, responder):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        op = RecordingOpener(responder)
        translator = AlertTranslator(Path(tmp.name) / "c.json", opener=op,
                                     sleeper=lambda s: None, clock=lambda: 0.0)
        return op, translator

    def test_response_status_non_200_fails_without_fabrication(self):
        body = mm_body("伪造译文", status=403, details="MYMEMORY WARNING: QUOTA EXCEEDED")
        op, translator = self._make(lambda r, t=None: _FakeResp(body))
        with self.assertRaises(TranslationError) as ctx:
            translator.translate_text(EN_TITLE)
        self.assertIn("responseStatus", str(ctx.exception))
        display = translator.translate_alert(make_alert())
        self.assertEqual(display.translation_status, STATUS_FAILED)
        self.assertEqual(display.title, EN_TITLE, "失败必须回退原文，不得伪造译文")
        self.assertEqual(display.summary, EN_SUMMARY)
        # 失败结果不缓存：换可用的服务后仍需发起新请求。
        op2 = RecordingOpener(echo_responder)
        translator2 = AlertTranslator(
            translator.cache.path, opener=op2, sleeper=lambda s: None)
        translator2.translate_text(EN_TITLE)
        self.assertEqual(len(op2.requests), 1)

    def test_invalid_json_fails_safely(self):
        op, translator = self._make(lambda r, t=None: _FakeResp(b"<html>not json</html>"))
        with self.assertRaises(TranslationError) as ctx:
            translator.translate_text(EN_TITLE)
        self.assertIn("JSON", str(ctx.exception))
        display = translator.translate_alert(make_alert())
        self.assertEqual(display.translation_status, STATUS_FAILED)

    def test_empty_or_blank_translation_fails(self):
        for payload in (mm_body(""), mm_body("   "), mm_body(None)):
            op, translator = self._make(lambda r, t=None, p=payload: _FakeResp(p))
            with self.assertRaises(TranslationError):
                translator.translate_text(EN_TITLE)
            self.assertEqual(op.requests, [op.requests[0]], "空译文不得重试")

    def test_non_2xx_http_status_fails_permanently(self):
        op, translator = self._make(lambda r, t=None: _FakeResp(mm_body("x"), status=503))
        with self.assertRaises(TranslationError) as ctx:
            translator.translate_text(EN_TITLE)
        self.assertIn("503", str(ctx.exception))
        self.assertEqual(len(op.requests), 1, "HTTP 非 2xx 属永久失败，不重试")

    def test_all_failed_retries_once_per_field_and_falls_back(self):
        attempts: list[float] = []
        sleeps: list[float] = []

        def down_opener(request, timeout=None):
            attempts.append(timeout)
            raise TimeoutError("simulated outage")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        translator = AlertTranslator(Path(tmp.name) / "c.json", opener=down_opener,
                                     sleeper=sleeps.append, clock=lambda: 0.0)
        display = translator.translate_alert(make_alert())
        self.assertEqual(display.translation_status, STATUS_FAILED)
        self.assertEqual(display.title, EN_TITLE)
        self.assertEqual(display.summary, EN_SUMMARY)
        self.assertEqual(len(attempts), 4, "每字段最多 1 次重试（2 次尝试）× 2 字段")
        self.assertEqual(sleeps, [1.0, 1.0])


class PartialTests(unittest.TestCase):
    def test_title_success_summary_failure_is_partial(self):
        def title_ok_summary_down(request, timeout=None):
            if q_of(request) == EN_TITLE:
                return _FakeResp(mm_body(ZH_TITLE))
            return _FakeResp(mm_body("服务维护中", status=500, details="internal"))

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        op = RecordingOpener(title_ok_summary_down)
        translator = AlertTranslator(Path(tmp.name) / "c.json", opener=op,
                                     sleeper=lambda s: None, clock=lambda: 0.0)
        display = translator.translate_alert(make_alert())
        self.assertEqual(display.translation_status, STATUS_PARTIAL)
        self.assertEqual(display.title, ZH_TITLE)
        self.assertEqual(display.summary, EN_SUMMARY, "失败字段回退原文")
        self.assertEqual(len(op.requests), 2)


class CacheTests(unittest.TestCase):
    def test_success_cached_second_call_no_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "translation_cache.json"
            op = RecordingOpener(echo_responder)
            translator = AlertTranslator(path, opener=op, sleeper=lambda s: None,
                                         clock=lambda: 0.0)
            first = translator.translate_alert(make_alert())
            count = len(op.requests)
            self.assertGreaterEqual(count, 2)
            again = translator.translate_alert(make_alert())
            self.assertEqual(len(op.requests), count, "命中缓存不得再次联网")
            self.assertEqual(again.title, first.title)
            # 缓存 key 形如 "en|zh-CN|<sha256>"
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            expected_key = ("en|zh-CN|" +
                            hashlib.sha256(EN_TITLE.encode("utf-8")).hexdigest())
            self.assertIn(expected_key, data)
            self.assertEqual(data[expected_key], ZH_TITLE)

    def test_cache_reloaded_by_new_translator_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "translation_cache.json"
            t1 = AlertTranslator(path, opener=RecordingOpener(echo_responder),
                                 sleeper=lambda s: None, clock=lambda: 0.0)
            expected = t1.translate_alert(make_alert()).title
            op = RecordingOpener(echo_responder)
            t2 = AlertTranslator(path, opener=op, sleeper=lambda s: None,
                                 clock=lambda: 0.0)
            got = t2.translate_alert(make_alert())
            self.assertEqual(op.requests, [], "重新实例化后应命中持久缓存")
            self.assertEqual(got.title, expected)
            self.assertEqual(got.translation_status, STATUS_TRANSLATED)

    def test_corrupt_cache_file_falls_back_to_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "translation_cache.json"
            path.write_text("{corrupt json!!", encoding="utf-8")
            op = RecordingOpener(echo_responder)
            translator = AlertTranslator(path, opener=op, sleeper=lambda s: None,
                                         clock=lambda: 0.0)
            display = translator.translate_alert(make_alert())
            self.assertEqual(display.translation_status, STATUS_TRANSLATED)
            self.assertGreaterEqual(len(op.requests), 2)

    def test_cache_fifo_evicts_oldest_at_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "translation_cache.json"
            op = RecordingOpener(echo_responder)
            translator = AlertTranslator(path, opener=op, sleeper=lambda s: None,
                                         clock=lambda: 0.0, max_cache_entries=1)
            translator.translate_text(EN_TITLE)
            translator.translate_text(EN_SUMMARY)
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(len(data), 1, "超出上限应 FIFO 淘汰最旧条目")
            requests_before = len(op.requests)
            translator.translate_text(EN_TITLE)
            self.assertEqual(len(op.requests), requests_before + 1,
                             "被淘汰的条目需重新联网")


class AlertSerialGateTests(unittest.TestCase):
    """提醒串行序号发生器（纯逻辑；不涉及真实网络与 Tk）。

    v1.0.2 起 dispatch 只用于按入队顺序分配序号（顺序标识/日志）；展示路径
    严格 FIFO，不再调用 should_show 丢弃“过期”提醒（不丢弃、不覆盖语义由
    tests.test_alert_presentation 锁定）。should_show 仅作为兼容保留。
    """

    def test_dispatch_assigns_increasing_fifo_serials(self):
        from news_sentinel.ui import AlertSerialGate
        gate = AlertSerialGate()
        self.assertEqual(gate.latest, 0)
        first = gate.dispatch()
        second = gate.dispatch()
        third = gate.dispatch()
        self.assertEqual((first, second, third), (1, 2, 3),
                         "串行号必须按入队顺序连续递增，供 FIFO 顺序标识")
        self.assertEqual(gate.latest, 3)
        # 兼容保留的纯比较函数行为不变（展示路径不再依赖它丢弃提醒）。
        self.assertFalse(gate.should_show(first))
        self.assertTrue(gate.should_show(third))


if __name__ == "__main__":
    unittest.main()
