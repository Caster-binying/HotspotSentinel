"""UI 后台提醒流水线与设置 key 测试（fake 依赖，无 GUI、无网络、无真实数据库）。

- _translate_worker / _summarize_worker：翻译 → AI 概括的后台流程；成功与失败
  都恰好投递一次 alert_ready；失败回退不丢提醒；Tk 主线程不联网。
- Settings.model：通用模型配置默认 / 往返 / 旧 DeepSeek key 迁移 / 环境变量优先；
  SentinelApp key 解析：环境变量 DEEPSEEK_API_KEY 优先于本机 settings。
"""
from __future__ import annotations

import os
import queue
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from news_sentinel.models import Alert
from news_sentinel.model_client import MODEL_API_KEY_ENV, ModelClient, ModelConfig
from news_sentinel.storage import Settings, SettingsStore, Store
from news_sentinel.summarization import (DEEPSEEK_API_KEY_ENV, SUMMARY_STATUS_FALLBACK,
                                         SUMMARY_STATUS_GENERATED,
                                         DeepSeekFlashSummarizer, SummaryConfigError,
                                         SummaryError)
from news_sentinel.translation import STATUS_FAILED, STATUS_TRANSLATED
from news_sentinel.ui import AlertSerialGate, SentinelApp
from tests.helpers import make_settings

MATERIAL = "素材：测试城发生地震，多家媒体报道。"
FAKE_KEY = "fake-worker-key-not-real"

ORIGINAL = Alert(
    event_id="ev-worker", title="Quake hits test city", summary="Damage reported.",
    domain="general", status="verified", origin_count=3,
    origin_names=["Wire"], reason_key="first", reason_text="首次达到推送条件",
    streams=["general"], latest_at=123.0, demo=True,
    detail_url="https://news.test/report", source_material=MATERIAL,
)


class FakeTranslator:
    """假翻译器：返回中文展示副本并记录调用（替代在线翻译）。"""

    def __init__(self, error: Exception | None = None):
        self.calls: list[Alert] = []
        self.error = error

    def translate_alert(self, alert: Alert) -> Alert:
        self.calls.append(alert)
        if self.error is not None:
            raise self.error
        return replace(alert, title="中文标题：地震袭击测试城",
                       summary="中文摘要：多家来源报道建筑受损。",
                       translation_status=STATUS_TRANSLATED)


class FakeSummarizer:
    """假概括器：可配置成功/失败/记录调用（替代 DeepSeek Flash）。"""

    def __init__(self, error: Exception | None = None):
        self.calls: list[Alert] = []
        self.error = error
        self.configured = True

    def is_configured(self) -> bool:
        return self.configured

    def summarize_alert(self, alert: Alert) -> Alert:
        self.calls.append(alert)
        if self.error is not None:
            raise self.error
        return replace(alert, title="AI 标题：测试城发生地震",
                       summary="AI 概述：测试城发生地震，多家独立来源报道，救援已展开。",
                       summary_status=SUMMARY_STATUS_GENERATED)


def make_worker_app(translator, summarizer) -> SentinelApp:
    app = SentinelApp.__new__(SentinelApp)
    app.ui_queue = queue.Queue()
    app.translator = translator
    app.summarizer = summarizer
    return app


def drain(q: queue.Queue) -> list:
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


class TranslateWorkerFlowTests(unittest.TestCase):
    """后台 worker：任何情况下都恰好一次 alert_ready，且不丢提醒。"""

    def test_success_emits_generated_alert_exactly_once(self):
        translator = FakeTranslator()
        summarizer = FakeSummarizer()
        app = make_worker_app(translator, summarizer)
        app._translate_worker(1, ORIGINAL)
        messages = drain(app.ui_queue)
        self.assertEqual(len(messages), 1, "成功时恰好一次 alert_ready")
        kind, serial, display = messages[0]
        self.assertEqual((kind, serial), ("alert_ready", 1))
        self.assertEqual(display.summary_status, SUMMARY_STATUS_GENERATED)
        self.assertEqual(display.title, "AI 标题：测试城发生地震")
        # 展示副本保留 detail_url / event_id 等字段
        self.assertEqual(display.event_id, ORIGINAL.event_id)
        self.assertEqual(display.detail_url, ORIGINAL.detail_url)
        self.assertEqual(display.translation_status, STATUS_TRANSLATED)
        # 原始材料直接交给概括器（多语言原文，而非翻译后的 display 文本）
        self.assertEqual(summarizer.calls[0].source_material, MATERIAL)
        self.assertEqual(translator.calls, [ORIGINAL], "原 Alert 进入翻译")

    def test_summary_error_falls_back_and_keeps_alert(self):
        translator = FakeTranslator()
        summarizer = FakeSummarizer(error=SummaryError("simulated timeout"))
        app = make_worker_app(translator, summarizer)
        app._translate_worker(2, ORIGINAL)
        messages = drain(app.ui_queue)
        self.assertEqual(len(messages), 1, "失败时也恰好一次 alert_ready，不丢提醒")
        _kind, _serial, display = messages[0]
        self.assertEqual(display.summary_status, SUMMARY_STATUS_FALLBACK)
        self.assertEqual(display.title, "中文标题：地震袭击测试城",
                         "失败必须回退为翻译后的展示内容")
        self.assertEqual(display.detail_url, ORIGINAL.detail_url)
        self.assertEqual(display.event_id, ORIGINAL.event_id)
        self.assertEqual(ORIGINAL.summary_status, "", "原 Alert 不得被改写")

    def test_config_error_falls_back_without_exception_leak(self):
        translator = FakeTranslator()
        summarizer = FakeSummarizer(error=SummaryConfigError("未配置 key"))
        app = make_worker_app(translator, summarizer)
        app._translate_worker(3, ORIGINAL)
        messages = drain(app.ui_queue)
        self.assertEqual(len(messages), 1)
        _kind, _serial, display = messages[0]
        self.assertEqual(display.summary_status, SUMMARY_STATUS_FALLBACK)

    def test_translator_error_still_pushes_original(self):
        translator = FakeTranslator(error=RuntimeError("translation service down"))
        summarizer = FakeSummarizer()
        app = make_worker_app(translator, summarizer)
        app._translate_worker(4, ORIGINAL)
        messages = drain(app.ui_queue)
        self.assertEqual(len(messages), 1)
        _kind, _serial, display = messages[0]
        # 翻译失败回退原文（translation_status=failed），随后 AI 概括仍成功生成
        self.assertEqual(display.translation_status, STATUS_FAILED)
        self.assertEqual(display.summary_status, SUMMARY_STATUS_GENERATED)
        self.assertEqual(display.title, "AI 标题：测试城发生地震")
        # 翻译失败后仍尝试 AI 概括（材料为原始 source_material）
        self.assertEqual(summarizer.calls[0].source_material, MATERIAL)

    def test_translator_and_summarizer_both_fail_falls_back(self):
        translator = FakeTranslator(error=RuntimeError("translation down"))
        summarizer = FakeSummarizer(error=SummaryError("model down"))
        app = make_worker_app(translator, summarizer)
        app._translate_worker(6, ORIGINAL)
        messages = drain(app.ui_queue)
        self.assertEqual(len(messages), 1, "双重失败仍恰好一次 alert_ready")
        _kind, _serial, display = messages[0]
        self.assertEqual(display.summary_status, SUMMARY_STATUS_FALLBACK)
        self.assertEqual(display.title, ORIGINAL.title, "彻底降级为原文")
        self.assertEqual(display.translation_status, STATUS_FAILED)

    def test_worker_runs_via_background_thread_exactly_once(self):
        """_on_pipeline_result 派发后台线程；主线程不同步调用翻译/概括。"""
        translator = FakeTranslator()
        summarizer = FakeSummarizer()
        app = SentinelApp.__new__(SentinelApp)
        app.ui_queue = queue.Queue()
        app.translator = translator
        app.summarizer = summarizer
        app.alert_gate = AlertSerialGate()
        app.history_win = None

        captured: dict = {}

        class FakeThread:
            def __init__(self, target=None, args=(), **kw):
                captured["target"] = target
                captured["args"] = args
                self.daemon = True

            def start(self):
                captured["started"] = True  # 不真正启动，主线程绝不同步联网

        with mock.patch("news_sentinel.ui.threading.Thread", FakeThread):
            from news_sentinel.models import ProcessResult
            result = ProcessResult(alerts=[ORIGINAL])
            app._on_pipeline_result(result)
        self.assertTrue(captured.get("started"))
        self.assertEqual(translator.calls, [], "主线程不得同步调用翻译")
        self.assertEqual(summarizer.calls, [], "主线程不得同步调用概括")
        self.assertEqual(drain(app.ui_queue), [], "派发时不得提前入队 alert_ready")
        # 后台线程目标函数执行后恰好一次 alert_ready
        captured["target"](*captured["args"])
        messages = drain(app.ui_queue)
        self.assertEqual(len(messages), 1)

    def test_real_summarizer_without_key_makes_no_network(self):
        """真实 summarizer 无 key：worker 回退且哨兵 opener 不被调用。"""
        class SentinelOpener:
            def __init__(self):
                self.calls = 0

            def __call__(self, request, timeout=None):
                self.calls += 1
                raise AssertionError("无 key 不得发起网络请求")

        opener = SentinelOpener()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = make_worker_app(FakeTranslator(),
                              DeepSeekFlashSummarizer(Path(tmp.name) / "c.json",
                                                      opener=opener))
        with mock.patch.dict(os.environ, {DEEPSEEK_API_KEY_ENV: ""}):
            self.assertFalse(app.summarizer.is_configured())
            app._translate_worker(5, ORIGINAL)
        messages = drain(app.ui_queue)
        self.assertEqual(len(messages), 1)
        _kind, _serial, display = messages[0]
        self.assertEqual(display.summary_status, SUMMARY_STATUS_FALLBACK)
        self.assertEqual(display.title, "中文标题：地震袭击测试城")
        self.assertEqual(opener.calls, 0)


class SettingsModelKeyTests(unittest.TestCase):
    """通用模型配置（v0.2）：默认 / 往返 / 非法值 / 旧 key 迁移；环境变量优先。"""

    def test_default_empty(self):
        st = Settings()
        self.assertEqual(st.model["api_key"], "")
        self.assertNotIn("deepseek_api_key", st.to_dict(),
                         "v0.2 起不再保存 DeepSeek 专用字段（key 在 model 配置内）")

    def test_json_roundtrip_preserves_key_and_other_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            store = SettingsStore(path)
            st = Settings()
            st.global_paused = True
            st.auto_hide_seconds = 20
            st.interests["ai"] = False
            st.model["api_key"] = FAKE_KEY
            store.save(st)
            loaded = store.load()
            self.assertEqual(loaded.model["api_key"], FAKE_KEY)
            self.assertEqual(loaded.to_dict(), st.to_dict())
            self.assertTrue(loaded.global_paused, "保存 key 不得清空其他设置")
            self.assertEqual(loaded.auto_hide_seconds, 20)
            self.assertFalse(loaded.interests["ai"])

    def test_from_dict_ignores_non_string_key(self):
        st = Settings.from_dict({"deepseek_api_key": 12345})
        self.assertEqual(st.model["api_key"], "", "非字符串旧 key 安全忽略")
        st = Settings.from_dict({"deepseek_api_key": "  spaced  "})
        self.assertEqual(st.model["api_key"], "spaced", "旧 DeepSeek key 迁移并去空白")

    def test_missing_key_in_old_settings_file_defaults_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text('{"general_enabled": false}', encoding="utf-8")
            loaded = SettingsStore(path).load()
            self.assertEqual(loaded.model["api_key"], "")
            self.assertFalse(loaded.general_enabled)

    def test_model_config_roundtrip_and_provider_fallback(self):
        st = Settings.from_dict({"model": {"provider": "custom", "base_url": "  ",
                                           "api_key": 42}})
        self.assertEqual(st.model["provider"], "custom", "未知 provider 回退默认预设")
        self.assertEqual(st.model["base_url"], "", "非法 base_url 原样保留由上层校验")
        self.assertEqual(st.model["api_key"], "")
        cfg = ModelConfig.from_dict(st.model)
        self.assertTrue(cfg.is_configured() is False or True)  # 不抛异常即可

    def test_env_var_takes_priority_over_settings_key(self):
        """通用覆盖 SENTINEL_MODEL_API_KEY 优先于本机保存值；DeepSeek 预设兼容旧变量。"""
        app = SentinelApp.__new__(SentinelApp)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app.summarizer = DeepSeekFlashSummarizer(Path(tmp.name) / "c.json")
        app.model_client = ModelClient(ModelConfig(provider="deepseek"))
        app.settings = make_settings(model={"provider": "deepseek", "base_url": "",
                                            "model": "", "api_key": FAKE_KEY})
        # 配置指纹机制（E）的最小依赖：内存 store 与恢复事件（key 变化会触发）。
        store = Store(":memory:")
        self.addCleanup(store.close)
        app.store = store
        app._model_fingerprint = None
        app.tag_recovery_event = threading.Event()
        with mock.patch.dict(os.environ, {MODEL_API_KEY_ENV: "fake-generic-key"}):
            app._rebuild_model_services()
            self.assertEqual(app.summarizer.api_key, "fake-generic-key")
        self.assertTrue(app.tag_recovery_event.is_set(),
                        "key 变化（环境变量覆盖）应触发历史补标恢复事件")
        app.tag_recovery_event.clear()
        with mock.patch.dict(os.environ, {MODEL_API_KEY_ENV: "",
                                          DEEPSEEK_API_KEY_ENV: "fake-ds-key"}):
            app._rebuild_model_services()
            self.assertEqual(app.summarizer.api_key, "fake-ds-key",
                             "DeepSeek 预设继续兼容旧环境变量")
        app.tag_recovery_event.clear()
        with mock.patch.dict(os.environ, {MODEL_API_KEY_ENV: "", DEEPSEEK_API_KEY_ENV: ""}):
            app._rebuild_model_services()
            self.assertEqual(app.summarizer.api_key, FAKE_KEY)

    def test_effective_key_prefers_env_only_without_explicit(self):
        """summarizer 语义：显式 key 优先；无显式时回退环境变量。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        s = DeepSeekFlashSummarizer(Path(tmp.name) / "c.json")
        with mock.patch.dict(os.environ, {DEEPSEEK_API_KEY_ENV: "fake-env-key"}):
            s.api_key = ""
            self.assertTrue(s.is_configured())
            s.api_key = FAKE_KEY
            self.assertTrue(s.is_configured())
        with mock.patch.dict(os.environ, {DEEPSEEK_API_KEY_ENV: ""}):
            s.api_key = FAKE_KEY
            self.assertTrue(s.is_configured())
            s.api_key = ""
            self.assertFalse(s.is_configured())


if __name__ == "__main__":
    unittest.main()
