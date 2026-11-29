"""DeepSeek Flash 概括服务测试：请求格式、输出解析、长度硬限制、无 key 降级、
重试策略、响应大小上限、持久缓存与 summarize_alert 字段保留。

全部离线（fake opener 注入），不访问网络、不真实调用 DeepSeek；
API key 只用虚构占位值，绝不写入日志或缓存断言之外的位置。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from news_sentinel.models import Alert
from news_sentinel.summarization import (DEEPSEEK_API_URL, DEEPSEEK_MODEL,
                                         SUMMARY_MAX_CHARS, SUMMARY_STATUS_GENERATED,
                                         TITLE_MAX_CHARS, DeepSeekFlashSummarizer,
                                         SummaryCache, SummaryConfigError, SummaryError,
                                         is_openable_news_url)

MATERIAL = "素材一：测试城附近发生地震，多家媒体报道。素材二：救援已展开。"
FAKE_KEY = "fake-test-key-not-real"
ENV_KEY = "fake-env-key-not-real"

GOOD_PAIR = {
    "title": "测试城附近发生6.5级地震",
    "summary": "测试城附近发生6.5级地震，多家独立来源报道建筑受损，救援力量已抵达现场开展工作。",
}


def make_alert(**kw) -> Alert:
    base = dict(event_id="ev-sum", title="Quake hits test city", summary="Damage reported.",
                domain="general", status="verified", origin_count=2)
    base.update(kw)
    return Alert(**base)


def api_body(content, status: int = 200) -> bytes:
    payload = {"id": "x", "model": DEEPSEEK_MODEL,
               "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop"}]}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def model_json(pair=None) -> str:
    return json.dumps(pair or GOOD_PAIR, ensure_ascii=False)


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


class _Recorder:
    """永不联网的哨兵 opener：一旦被调用即测试失败。"""

    def __init__(self):
        self.requests: list = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        raise AssertionError("不应发起网络请求")


def good_responder(request, timeout=None):
    return _FakeResp(api_body(model_json()))


def make_summarizer(responder=None, **kw):
    """构造离线 summarizer（临时缓存目录随对象 GC 自动清理）。"""
    tmp = tempfile.TemporaryDirectory()
    opener = kw.pop("opener", None)
    if opener is None:
        opener = RecordingOpener(responder) if responder else _Recorder()
    defaults = dict(api_key="", sleeper=lambda _s: None, clock=lambda: 0.0,
                    opener=opener)
    defaults.update(kw)
    s = DeepSeekFlashSummarizer(Path(tmp.name) / "c.json", **defaults)
    s._tmp = tmp  # 保活临时目录
    return s


class NoKeyTests(unittest.TestCase):
    """无 key：不发送任何网络请求，抛出明确的配置异常。"""

    def test_no_key_raises_config_error_without_request(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}):
            op = _Recorder()
            s = make_summarizer(opener=op)
            self.assertFalse(s.is_configured())
            with self.assertRaises(SummaryConfigError):
                s.generate(MATERIAL)
            self.assertEqual(op.requests, [], "无 key 绝不发网络请求")

    def test_env_key_used_when_no_explicit_key(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ENV_KEY}):
            op = RecordingOpener(good_responder)
            s = make_summarizer(opener=op)
            self.assertTrue(s.is_configured())
            s.generate(MATERIAL)
            self.assertEqual(op.requests[0].get_header("Authorization"),
                             f"Bearer {ENV_KEY}")

    def test_explicit_key_overrides_env(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ENV_KEY}):
            op = RecordingOpener(good_responder)
            s = make_summarizer(opener=op, api_key=FAKE_KEY)
            s.generate(MATERIAL)
            self.assertEqual(op.requests[0].get_header("Authorization"),
                             f"Bearer {FAKE_KEY}")

    def test_empty_material_fails_without_request(self):
        op = _Recorder()
        s = make_summarizer(opener=op, api_key=FAKE_KEY)
        with self.assertRaises(SummaryError):
            s.generate("   ")
        self.assertEqual(op.requests, [])


class RequestFormatTests(unittest.TestCase):
    def setUp(self):
        self._patcher = mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""})
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        self.op = RecordingOpener(good_responder)
        self.s = make_summarizer(opener=self.op, api_key=FAKE_KEY)
        self.s.generate(MATERIAL)
        self.assertEqual(len(self.op.requests), 1)
        self.request = self.op.requests[0]

    def test_url_method_headers_and_timeout(self):
        self.assertEqual(self.request.full_url, DEEPSEEK_API_URL)
        self.assertTrue(DEEPSEEK_API_URL.startswith("https://"))
        self.assertEqual(self.request.get_method(), "POST")
        self.assertEqual(self.request.get_header("Authorization"), f"Bearer {FAKE_KEY}")
        self.assertEqual(self.request.get_header("Content-type"), "application/json")
        self.assertIn("HotspotSentinel", self.request.get_header("User-agent"))
        self.assertEqual(self.op.timeouts, [15.0], "必须带 15 秒超时")

    def test_model_material_and_limits_in_body(self):
        body = json.loads(self.request.data.decode("utf-8"))
        self.assertEqual(body["model"], DEEPSEEK_MODEL)
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertFalse(body["stream"], "必须非流式")
        self.assertLessEqual(body["temperature"], 0.5, "必须低温度")
        self.assertLessEqual(body["max_tokens"], 2000, "必须限制输出 token")
        contents = " ".join(m["content"] for m in body["messages"])
        self.assertIn("JSON", contents, "提示词必须要求 JSON 输出")
        self.assertIn(MATERIAL, contents, "公开材料必须进入提示词")
        self.assertNotIn(FAKE_KEY, contents, "API key 绝不进入提示词")

    def test_thinking_disabled_and_json_object_response_format(self):
        body = json.loads(self.request.data.decode("utf-8"))
        self.assertEqual(body["thinking"], {"type": "disabled"},
                         "deepseek-flash 默认开启思考，必须显式关闭")
        self.assertEqual(body["response_format"], {"type": "json_object"},
                         "必须按官方文档强制 JSON 输出")


class ParseTests(unittest.TestCase):
    def setUp(self):
        self._patcher = mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""})
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def _run(self, content):
        op = RecordingOpener(lambda r, t=None: _FakeResp(api_body(content)))
        s = make_summarizer(opener=op, api_key=FAKE_KEY)
        return op, s.generate(MATERIAL)

    def test_success_json_parse(self):
        _op, result = self._run(model_json())
        self.assertEqual(result["title"], GOOD_PAIR["title"])
        self.assertEqual(result["summary"], GOOD_PAIR["summary"])

    def test_fenced_json_block_safely_unwrapped(self):
        fenced = "```json\n" + model_json() + "\n```"
        _op, result = self._run(fenced)
        self.assertEqual(result["title"], GOOD_PAIR["title"])

    def test_markdown_wrapped_invalid_json_fails(self):
        with self.assertRaises(SummaryError):
            self._run("```json\n{not valid json}\n```")

    def test_prose_wrapped_json_fails(self):
        with self.assertRaises(SummaryError):
            self._run("好的，以下是概括：\n" + model_json())

    def test_empty_fields_fail(self):
        for pair in ({"title": "", "summary": "x"}, {"title": "x", "summary": ""},
                     {"title": "x"}, {"title": None, "summary": "x"}):
            with self.assertRaises(SummaryError):
                self._run(model_json(pair))
        # 顶层空 JSON 对象同样视为失败（空 dict 会被 model_json 的 `or` 回退，
        # 因此这里直接传原始内容）
        with self.assertRaises(SummaryError):
            self._run("{}")

    def test_non_json_and_bad_structure_fail(self):
        for content in ("这不是 JSON", "[1, 2, 3]", "null"):
            with self.assertRaises(SummaryError):
                self._run(content)

    def test_missing_choices_fails(self):
        op = RecordingOpener(lambda r, t=None: _FakeResp(b'{"error": "boom"}'))
        s = make_summarizer(opener=op, api_key=FAKE_KEY)
        with self.assertRaises(SummaryError):
            s.generate(MATERIAL)

    def test_output_length_hard_limits(self):
        long_pair = {"title": "标" * (TITLE_MAX_CHARS + 20),
                     "summary": "述" * (SUMMARY_MAX_CHARS + 80)}
        _op, result = self._run(model_json(long_pair))
        self.assertLessEqual(len(result["title"]), TITLE_MAX_CHARS)
        self.assertLessEqual(len(result["summary"]), SUMMARY_MAX_CHARS)
        self.assertEqual(len(result["title"]), TITLE_MAX_CHARS)
        self.assertEqual(len(result["summary"]), SUMMARY_MAX_CHARS)

    def test_html_and_whitespace_cleaned(self):
        pair = {"title": "<b>地震</b>  袭击\n测试城 ",
                "summary": "摘要&nbsp;含&lt;标签&gt;与  多余空白。"}
        _op, result = self._run(model_json(pair))
        self.assertNotIn("<b>", result["title"])
        self.assertEqual(result["title"], "地震 袭击 测试城")
        self.assertEqual(result["summary"], "摘要 含<标签>与 多余空白。")


class RetryAndSizeTests(unittest.TestCase):
    def setUp(self):
        self._patcher = mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""})
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def _make(self, responder, **kw):
        op = RecordingOpener(responder)
        sleeps: list[float] = []
        s = make_summarizer(opener=op, sleeper=sleeps.append, **kw)
        return op, sleeps, s

    def test_http_401_no_retry(self):
        calls: list[int] = []

        def unauthorized(request, timeout=None):
            calls.append(1)
            raise urllib.error.HTTPError(DEEPSEEK_API_URL, 401,
                                         "Unauthorized: invalid key", None, None)

        op, sleeps, s = self._make(unauthorized, api_key=FAKE_KEY)
        with self.assertRaises(SummaryError) as ctx:
            s.generate(MATERIAL)
        self.assertIn("401", str(ctx.exception))
        self.assertEqual(len(op.requests), 1, "401 属配置错误，不得盲目重试")
        self.assertEqual(sleeps, [])

    def test_http_429_no_retry(self):
        def limited(request, timeout=None):
            raise urllib.error.HTTPError(DEEPSEEK_API_URL, 429, "rate limited", None, None)

        op, sleeps, s = self._make(limited, api_key=FAKE_KEY)
        with self.assertRaises(SummaryError):
            s.generate(MATERIAL)
        self.assertEqual(len(op.requests), 1, "4xx 不盲目重试")
        self.assertEqual(sleeps, [])

    def test_5xx_retries_once_then_success(self):
        state = {"calls": 0}

        def flaky(request, timeout=None):
            state["calls"] += 1
            if state["calls"] == 1:
                raise urllib.error.HTTPError(DEEPSEEK_API_URL, 503, "overloaded", None, None)
            return _FakeResp(api_body(model_json()))

        op, sleeps, s = self._make(flaky, api_key=FAKE_KEY)
        result = s.generate(MATERIAL)
        self.assertEqual(state["calls"], 2, "5xx 重试一次后成功")
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(result["title"], GOOD_PAIR["title"])

    def test_injected_status_503_retries_once_then_success(self):
        """注入响应 status=503（getcode 路径）与 HTTPError 同样有限重试。"""
        state = {"calls": 0}

        def flaky_status(request, timeout=None):
            state["calls"] += 1
            if state["calls"] == 1:
                return _FakeResp(api_body(model_json()), status=503)
            return _FakeResp(api_body(model_json()), status=200)

        op, sleeps, s = self._make(flaky_status, api_key=FAKE_KEY)
        result = s.generate(MATERIAL)
        self.assertEqual(state["calls"], 2,
                         "注入 status=503 必须与真实 HTTPError 一样重试一次后成功")
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(result["title"], GOOD_PAIR["title"])
        self.assertEqual(op.requests[0].get_header("Authorization"),
                         f"Bearer {FAKE_KEY}", "重试请求必须保留 Authorization")

    def test_resp_status_attribute_502_retries_then_success(self):
        """仅通过 .status 属性暴露状态码的注入响应同样走有限重试。"""

        class _StatusAttrResp:
            def __init__(self, payload: bytes, status: int):
                self.status = status
                self._payload = payload

            def read(self, n=-1):
                return self._payload if n < 0 else self._payload[:n]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        state = {"calls": 0}
        sent_bodies: list[bytes] = []

        def flaky_attr(request, timeout=None):
            state["calls"] += 1
            sent_bodies.append(request.data)
            if state["calls"] == 1:
                return _StatusAttrResp(api_body(model_json()), 502)
            return _StatusAttrResp(api_body(model_json()), 200)

        op, sleeps, s = self._make(flaky_attr, api_key=FAKE_KEY)
        result = s.generate(MATERIAL)
        self.assertEqual(state["calls"], 2, "resp.status=502 同样有限重试")
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(result["summary"], GOOD_PAIR["summary"])
        self.assertEqual(len(set(sent_bodies)), 1, "重试不得重复/改写请求体")

    def test_injected_status_401_no_retry(self):
        """注入响应 status=401 与 HTTPError 401 语义一致：立即失败不重试。"""

        def unauthorized_status(request, timeout=None):
            return _FakeResp(api_body(model_json()), status=401)

        op, sleeps, s = self._make(unauthorized_status, api_key=FAKE_KEY)
        with self.assertRaises(SummaryError) as ctx:
            s.generate(MATERIAL)
        self.assertIn("401", str(ctx.exception))
        self.assertEqual(len(op.requests), 1, "注入 status 的 4xx 同样不盲目重试")
        self.assertEqual(sleeps, [])

    def test_network_error_limited_retries(self):
        attempts: list[float] = []

        def down(request, timeout=None):
            attempts.append(timeout)
            raise TimeoutError("simulated outage")

        op, sleeps, s = self._make(down, api_key=FAKE_KEY)
        with self.assertRaises(SummaryError) as ctx:
            s.generate(MATERIAL)
        self.assertEqual(len(attempts), 2, "默认最多 1 次重试（共 2 次尝试）")
        self.assertEqual(sleeps, [1.0])
        self.assertIn("重试", str(ctx.exception))

    def test_response_size_cap_permanent(self):
        big = b"x" * 4096

        def huge(request, timeout=None):
            return _FakeResp(big)

        op, sleeps, s = self._make(huge, api_key=FAKE_KEY, max_response_bytes=1024)
        with self.assertRaises(SummaryError):
            s.generate(MATERIAL)
        self.assertEqual(len(op.requests), 1, "大小超限一次性失败，不重试")

    def test_non_http_endpoint_rejected_without_request(self):
        op = _Recorder()
        s = make_summarizer(opener=op, api_key=FAKE_KEY, api_url="file:///etc/passwd")
        with self.assertRaises(SummaryConfigError):
            s.generate(MATERIAL)
        self.assertEqual(op.requests, [])


class CacheTests(unittest.TestCase):
    def setUp(self):
        self._patcher = mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""})
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_cache_hit_no_second_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary_cache.json"
            op = RecordingOpener(good_responder)
            s = DeepSeekFlashSummarizer(path, api_key=FAKE_KEY, opener=op,
                                        sleeper=lambda _s: None)
            first = s.generate(MATERIAL)
            count = len(op.requests)
            self.assertGreaterEqual(count, 1)
            again = s.generate(MATERIAL)
            self.assertEqual(len(op.requests), count, "命中缓存不得再次联网")
            self.assertEqual(again, first)
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            expected_key = (f"{DEEPSEEK_MODEL}|"
                            + hashlib.sha256(MATERIAL.encode("utf-8")).hexdigest())
            self.assertIn(expected_key, data)

    def test_failure_not_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary_cache.json"
            bad = RecordingOpener(lambda r, t=None: _FakeResp(api_body("不是 JSON")))
            s = DeepSeekFlashSummarizer(path, api_key=FAKE_KEY, opener=bad,
                                        sleeper=lambda _s: None)
            with self.assertRaises(SummaryError):
                s.generate(MATERIAL)
            good = RecordingOpener(good_responder)
            s2 = DeepSeekFlashSummarizer(path, api_key=FAKE_KEY, opener=good,
                                         sleeper=lambda _s: None)
            s2.generate(MATERIAL)
            self.assertEqual(len(good.requests), 1, "失败结果不得入缓存")
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(len(data), 1, "只缓存成功结果")

    def test_corrupt_cache_file_falls_back_to_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary_cache.json"
            path.write_text("{corrupt json!!", encoding="utf-8")
            op = RecordingOpener(good_responder)
            s = DeepSeekFlashSummarizer(path, api_key=FAKE_KEY, opener=op,
                                        sleeper=lambda _s: None)
            result = s.generate(MATERIAL)
            self.assertEqual(len(op.requests), 1)
            self.assertEqual(result["title"], GOOD_PAIR["title"])

    def test_cache_fifo_evicts_oldest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary_cache.json"
            op = RecordingOpener(good_responder)
            s = DeepSeekFlashSummarizer(path, api_key=FAKE_KEY, opener=op,
                                        sleeper=lambda _s: None, max_cache_entries=1)
            s.generate(MATERIAL)
            s.generate(MATERIAL + "第二份不同素材")
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(len(data), 1, "超出上限应 FIFO 淘汰最旧条目")

    def test_api_key_never_enters_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary_cache.json"
            op = RecordingOpener(good_responder)
            s = DeepSeekFlashSummarizer(path, api_key=FAKE_KEY, opener=op,
                                        sleeper=lambda _s: None)
            s.generate(MATERIAL)
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
            self.assertNotIn(FAKE_KEY, text, "API key 绝不进入缓存文件")
            key = SummaryCache.make_key(DEEPSEEK_MODEL, MATERIAL)
            self.assertNotIn(FAKE_KEY, key, "API key 绝不进入缓存 key")
            self.assertTrue(key.startswith(f"{DEEPSEEK_MODEL}|"))


class SummarizeAlertTests(unittest.TestCase):
    def setUp(self):
        self._patcher = mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""})
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_success_replaces_only_display_fields(self):
        op = RecordingOpener(good_responder)
        s = make_summarizer(opener=op, api_key=FAKE_KEY)
        alert = make_alert(detail_url="https://news.test/report",
                           source_material=MATERIAL, translation_status="translated",
                           origin_names=["Wire"], latest_at=123.0)
        display = s.summarize_alert(alert)
        self.assertEqual(display.summary_status, SUMMARY_STATUS_GENERATED)
        self.assertEqual(display.title, GOOD_PAIR["title"])
        self.assertEqual(display.summary, GOOD_PAIR["summary"])
        # 原 Alert 不变
        self.assertEqual(alert.title, "Quake hits test city")
        self.assertEqual(alert.summary, "Damage reported.")
        self.assertEqual(alert.summary_status, "")
        # 展示副本保留其余字段
        self.assertEqual(display.event_id, alert.event_id)
        self.assertEqual(display.detail_url, "https://news.test/report")
        self.assertEqual(display.origin_count, alert.origin_count)
        self.assertEqual(display.translation_status, "translated")
        self.assertEqual(display.source_material, MATERIAL)
        self.assertEqual(display.latest_at, 123.0)

    def test_no_key_raises_and_original_untouched(self):
        s = make_summarizer(opener=_Recorder())
        alert = make_alert(source_material=MATERIAL)
        with self.assertRaises(SummaryConfigError):
            s.summarize_alert(alert)
        self.assertEqual(alert.summary_status, "")
        self.assertEqual(alert.title, "Quake hits test city")

    def test_empty_source_material_raises(self):
        op = RecordingOpener(good_responder)
        s = make_summarizer(opener=op, api_key=FAKE_KEY)
        alert = make_alert(source_material="")
        with self.assertRaises(SummaryError):
            s.summarize_alert(alert)
        self.assertEqual(op.requests, [])


class UrlWhitelistTests(unittest.TestCase):
    def test_http_https_allowed(self):
        self.assertTrue(is_openable_news_url("https://news.test/a"))
        self.assertTrue(is_openable_news_url("http://news.test/a"))
        self.assertTrue(is_openable_news_url("  https://news.test/a  "))

    def test_other_schemes_rejected(self):
        for url in ("", "   ", "file:///C:/x.html", "javascript:alert(1)",
                    "ftp://x/a", "data:text/html,x", "https" + "\n://evil.test"):
            self.assertFalse(is_openable_news_url(url), url)


if __name__ == "__main__":
    unittest.main()
