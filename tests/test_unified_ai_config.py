"""统一 AI 配置回归测试（全程 mock，不联网）：

- DeepSeekFlashSummarizer(use_env_key=False) 只读显式 key：即使
  DEEPSEEK_API_KEY 环境变量存在，UI 统一配置为 custom/OpenAI 兼容服务且
  没有保存 key 时，概括服务绝不得把旧 DeepSeek 环境密钥带到其他服务商；
- use_env_key 默认 True 保持直接实例化（独立使用/旧测试）的回退行为；
- 设置页保存一套自定义 provider/base_url/model/key 后：model_client 收到
  同一配置，summarizer 的 chat URL/模型名/key 与 resolved 配置一致，
  _build_web_retriever 读取同一 settings.model——全应用只有一个 AI 配置。

约定（与 test_settings_model_tk 相同）：SentinelApp.__new__ + fake 依赖 +
真实隐藏 tk.Tk；messagebox / 网络全程 mock，不触网、不弹真实对话框。
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import tkinter as tk
except ImportError:  # pragma: no cover
    tk = None

from news_sentinel.model_client import MODEL_API_KEY_ENV, ModelClient, ModelConfig
from news_sentinel.storage import SettingsStore, Store
from news_sentinel.summarization import (DEEPSEEK_API_KEY_ENV,
                                         DeepSeekFlashSummarizer,
                                         SummaryConfigError)
from news_sentinel.ui import SettingsWindow, SentinelApp, _set_palette_globals
from tests.helpers import make_settings

CUSTOM_LABEL = "自定义 OpenAI 兼容服务"
FAKE_KEY = "sk-local-fake-key-not-real"
DEEPSEEK_ENV_KEY = "sk-old-deepseek-env-key-not-real"
BASE_URL = "https://api.example.com/v1"
MODEL_NAME = "test-model"

SAVE_BUTTON_TEXT = "应用"


def _all_widgets(w):
    for child in w.winfo_children():
        yield child
        yield from _all_widgets(child)


def _sentinel_opener(calls: list):
    def opener(request, timeout=None):
        calls.append(request)
        raise AssertionError("不得发起网络请求")
    return opener


class UseEnvKeyFlagTests(unittest.TestCase):
    """use_env_key=False：绝不读环境变量；默认 True 保持旧回退语义。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache_path = Path(tmp.name) / "c.json"

    def test_env_key_ignored_when_use_env_key_false(self):
        with mock.patch.dict(os.environ, {DEEPSEEK_API_KEY_ENV: DEEPSEEK_ENV_KEY,
                                          MODEL_API_KEY_ENV: ""}):
            s = DeepSeekFlashSummarizer(self.cache_path, api_key="",
                                        use_env_key=False)
            self.assertEqual(s._effective_key(), "",
                             "use_env_key=False 时不得回退 DEEPSEEK_API_KEY")
            self.assertFalse(s.is_configured())
            s.api_key = FAKE_KEY
            self.assertEqual(s._effective_key(), FAKE_KEY,
                             "显式 key（统一配置注入）仍优先生效")
            self.assertTrue(s.is_configured())

    def test_generate_without_key_makes_no_request_when_env_present(self):
        """UI 统一配置为 custom 且无 key、DEEPSEEK_API_KEY 存在：不得联网。"""
        calls: list = []
        s = DeepSeekFlashSummarizer(self.cache_path, api_key="",
                                    use_env_key=False,
                                    opener=_sentinel_opener(calls))
        with mock.patch.dict(os.environ, {DEEPSEEK_API_KEY_ENV: DEEPSEEK_ENV_KEY,
                                          MODEL_API_KEY_ENV: ""}):
            self.assertFalse(s.is_configured())
            with self.assertRaises(SummaryConfigError):
                s.generate("测试公开报道材料")
        self.assertEqual(calls, [], "无 key 时绝不得发起网络请求")

    def test_default_use_env_key_true_keeps_legacy_fallback(self):
        """默认 use_env_key=True：直接实例化的旧用法保持环境变量回退。"""
        with mock.patch.dict(os.environ, {DEEPSEEK_API_KEY_ENV: DEEPSEEK_ENV_KEY,
                                          MODEL_API_KEY_ENV: ""}):
            s = DeepSeekFlashSummarizer(self.cache_path, api_key="")
            self.assertTrue(s.use_env_key)
            self.assertTrue(s.is_configured())
            self.assertEqual(s._effective_key(), DEEPSEEK_ENV_KEY)


class _UnifiedUiFixtureMixin:
    """SentinelApp.__new__ 最小依赖（真实 ModelClient/summarizer/Store）。"""

    def _build_app(self) -> SentinelApp:
        app = SentinelApp.__new__(SentinelApp)
        app.root = self.root
        app.settings = make_settings()
        app.settings_store = SettingsStore(self.tmp_path / "settings.json")
        app.card = None
        app.card_hide_job = None
        app.history_win = None
        app.submit_win = None
        app.wizard_win = None
        app.settings_win = None
        app.tray = None
        app.tab = None
        app._closing = False
        app._palette = None
        app._apply_saved_theme()
        app.store = Store(":memory:")
        self.addCleanup(app.store.close)
        app.registry = SimpleNamespace(all_sources=lambda: [])
        app.scorer = SimpleNamespace(cfg={"thresholds": {}})
        # 真实对象：key 只经 _rebuild_model_services 注入（use_env_key=False）。
        app.summarizer = DeepSeekFlashSummarizer(
            self.tmp_path / "summary_cache.json", use_env_key=False,
            opener=_sentinel_opener(self.summarizer_calls))
        app.model_client = ModelClient(ModelConfig())
        app.tag_registry = SimpleNamespace(
            refresh=lambda: None, displays=lambda ids: [],
            register=lambda raw, origin="user": raw.strip().lower() or "x",
            display=lambda cid: cid,
        )
        app.prefs = SimpleNamespace(profile=lambda: SimpleNamespace(
            seed_tags=[], manual_tags=[], submission_tags=[], expanded_tags=[]))
        # 配置指纹机制（E）的最小依赖。
        app._model_fingerprint = None
        app.tag_recovery_event = threading.Event()
        return app


class UnifiedConfigSaveTests(_UnifiedUiFixtureMixin, unittest.TestCase):
    """设置页保存一套自定义配置后，全模块读取同一 settings.model。"""

    def setUp(self):
        if tk is None:
            self.skipTest("tkinter 不可用")
        self.summarizer_calls: list = []
        self.saved = {"main": "#7B1112", "panel": "#5A0B0C", "foreground": "#F7EFE6",
                      "muted": "#EFC9BC", "badge": "#FFD9A0", "active": "#B04A45"}
        _set_palette_globals(self.saved)
        self.addCleanup(_set_palette_globals, self.saved)
        self.root = tk.Tk()
        self.root.withdraw()
        # 先销毁窗口与 root，再在主线程 gc.collect()：残留在循环里的 Tk 包装
        # 对象若留到后续用例的工作线程 GC，会在非主线程终结 Tcl 对象并触发
        # "Tcl_AsyncDelete: async handler deleted by the wrong thread" 进程崩溃。
        import gc
        self.addCleanup(gc.collect)
        self.addCleanup(self.root.destroy)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.app = self._build_app()

    def _open(self) -> SettingsWindow:
        win = SettingsWindow(self.app)
        self.app.settings_win = win
        self.addCleanup(lambda: self._destroy(win))
        return win

    @staticmethod
    def _destroy(win: SettingsWindow) -> None:
        try:
            win.win.destroy()
        except tk.TclError:
            pass

    def _save_button(self, win: SettingsWindow):
        return next(w for w in _all_widgets(win.win)
                    if isinstance(w, tk.Button)
                    and str(w.cget("text")) == SAVE_BUTTON_TEXT)

    def test_save_custom_config_unifies_all_services(self):
        # 旧 DeepSeek 环境密钥在场：不得影响 custom 统一配置。
        with mock.patch.dict(os.environ, {DEEPSEEK_API_KEY_ENV: DEEPSEEK_ENV_KEY,
                                          MODEL_API_KEY_ENV: ""}):
            win = self._open()
            win.model_provider_var.set(CUSTOM_LABEL)
            win.model_base_var.set(BASE_URL)
            win.model_name_var.set(MODEL_NAME)
            win.model_key_var.set(FAKE_KEY)
            with mock.patch("news_sentinel.ui.messagebox.showinfo") as info, \
                    mock.patch("news_sentinel.ui.messagebox.showerror") as err:
                self._save_button(win).invoke()
            err.assert_not_called()
            info.assert_called_once()

            saved = self.app.settings.model
            self.assertEqual((saved.get("provider"), saved.get("base_url"),
                              saved.get("model"), saved.get("api_key")),
                             ("custom", BASE_URL, MODEL_NAME, FAKE_KEY),
                             "设置文件应保存完整自定义配置")

            resolved = ModelConfig.from_dict(saved).resolved()
            # 1) model_client 收到同一配置
            client_cfg = self.app.model_client.config
            self.assertEqual(client_cfg.to_dict(), ModelConfig.from_dict(saved).to_dict())
            # 2) summarizer 的 chat URL/模型名/key 与 resolved 配置一致
            self.assertEqual(self.app.summarizer.api_url, resolved.chat_url())
            self.assertEqual(self.app.summarizer.model, resolved.model)
            self.assertEqual(self.app.summarizer.api_key, resolved.effective_key())
            self.assertEqual(self.app.summarizer.api_key, FAKE_KEY,
                             "custom 服务商必须使用本机保存 key，不得用 DeepSeek 环境密钥")
            self.assertFalse(self.app.summarizer.use_env_key,
                             "统一配置路径不得回退任何环境变量密钥")
            self.assertTrue(self.app.summarizer.is_configured())
            self.assertFalse(self.app.summarizer.deepseek_extras,
                             "非 DeepSeek 服务商不得发送服务商专用字段")
            # 3) _build_web_retriever 读取同一 settings.model
            retriever = self.app._build_web_retriever()
            self.assertEqual(retriever.config.to_dict(),
                             ModelConfig.from_dict(saved).to_dict())

            raw = (self.tmp_path / "settings.json").read_text(encoding="utf-8")
            self.assertNotIn(DEEPSEEK_ENV_KEY, raw,
                             "旧 DeepSeek 环境密钥不得写入设置文件")

    def test_custom_without_saved_key_not_poisoned_by_deepseek_env(self):
        """核心回归：custom 且无 key 时，旧 DeepSeek 环境密钥不得复活概括服务。"""
        self.app.settings.model = ModelConfig(provider="custom", base_url=BASE_URL,
                                              model=MODEL_NAME, api_key="").to_dict()
        with mock.patch.dict(os.environ, {DEEPSEEK_API_KEY_ENV: DEEPSEEK_ENV_KEY,
                                          MODEL_API_KEY_ENV: ""}):
            self.app._rebuild_model_services()
            self.assertEqual(self.app.summarizer.api_key, "",
                             "custom 无保存 key 时不得注入 DeepSeek 环境密钥")
            self.assertFalse(self.app.summarizer.is_configured(),
                             "旧 DeepSeek 环境密钥不得让 custom 服务商变为已配置")
            with self.assertRaises(SummaryConfigError):
                self.app.summarizer.generate("测试公开报道材料")
        self.assertEqual(self.summarizer_calls, [], "全程不得发起网络请求")


if __name__ == "__main__":
    unittest.main()
