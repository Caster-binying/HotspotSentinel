"""零预置兴趣回归测试：

- Settings().interests 默认 {}；default_settings_dict() 对新安装输出
  interests={} 且 personalization_initialized=False（首次启动走向导）；
- 旧 settings.json 中已有的 interests 字典仍逐项读取、原样保留
  （老用户既有选择不得被清空）；
- 设置窗口不再显示“兼容冷启动：AI/雷达/军事/政治”复选框，保存不再写回
  固定领域；interests 字段仅为旧数据兼容保留；
- 全新向导第二步没有种子时输入框文本为空，不自动出现任何预置爱好。

约定（与 test_settings_model_tk 相同）：SentinelApp.__new__ + fake 依赖 +
真实隐藏 tk.Tk；全程不联网、不弹真实对话框。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import tkinter as tk
except ImportError:  # pragma: no cover
    tk = None

from news_sentinel.storage import (Settings, SettingsStore,
                                   default_settings_dict)
from news_sentinel.ui import SetupWizard, SettingsWindow, SentinelApp, _set_palette_globals
from tests.helpers import make_settings

LEGACY_DOMAINS = ("ai", "radar", "military", "politics")


def _all_widgets(w):
    for child in w.winfo_children():
        yield child
        yield from _all_widgets(child)


def _widget_texts(w) -> str:
    """收集子树全部控件 text 选项文本；无该选项的控件安全跳过。"""
    parts = []
    for widget in _all_widgets(w):
        try:
            parts.append(str(widget.cget("text")))
        except tk.TclError:
            continue
    return "\n".join(p for p in parts if p)


class _UiFixture:
    """SentinelApp.__new__ 最小依赖 + 真实隐藏 tk.Tk（供 SettingsWindow/SetupWizard）。

    清理顺序：先销毁全部 Toplevel，再销毁 root，并在主线程强制 gc.collect()
    ——残留在循环里的 Tk 包装对象若留到后续用例的工作线程 GC，会在非主线程
    终结 Tcl 对象并触发 "Tcl_AsyncDelete: async handler deleted by the wrong
    thread" 进程崩溃；统一在主线程回收杜绝该问题。
    """

    def _prepare(self):
        if tk is None:
            self.skipTest("tkinter 不可用")
        saved = {"main": "#7B1112", "panel": "#5A0B0C", "foreground": "#F7EFE6",
                 "muted": "#EFC9BC", "badge": "#FFD9A0", "active": "#B04A45"}
        _set_palette_globals(saved)
        self.addCleanup(_set_palette_globals, saved)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self._teardown_root)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)

    def _teardown_root(self):
        import gc
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        gc.collect()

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
        app.store = SimpleNamespace(
            source_statuses=lambda: {},
            reset_tag_attempts=mock.Mock(return_value=0),
        )
        app.registry = SimpleNamespace(all_sources=lambda: [])
        app.scorer = SimpleNamespace(cfg={"thresholds": {}})
        app.summarizer = SimpleNamespace(is_configured=lambda: True, api_key="")
        app.model_client = SimpleNamespace(update_config=lambda cfg: None)
        app.tag_registry = SimpleNamespace(
            refresh=lambda: None, displays=lambda ids: [],
            register=lambda raw, origin="user": raw.strip().lower() or "x",
            display=lambda cid: cid,
        )
        app.prefs = SimpleNamespace(profile=lambda: SimpleNamespace(
            seed_tags=[], manual_tags=[], submission_tags=[], expanded_tags=[]))
        return app


class DefaultInterestsTests(unittest.TestCase):
    def test_settings_default_interests_empty(self):
        self.assertEqual(Settings().interests, {},
                         "新用户不得预置 AI/雷达/军事/政治任何兴趣")

    def test_default_settings_dict_has_no_seed_interests(self):
        data = default_settings_dict()
        self.assertEqual(data["interests"], {})
        self.assertFalse(data["personalization_initialized"],
                         "全新安装必须进入首次向导由用户自填兴趣")

    def test_default_model_config_untouched(self):
        data = default_settings_dict()
        self.assertIn("model", data, "统一模型配置默认值保持不变")

    def test_old_file_interests_preserved_as_is(self):
        old = {"interests": {"ai": True, "radar": False,
                             "military": True, "politics": False}}
        st = Settings.from_dict(old)
        self.assertEqual(st.interests, old["interests"],
                         "旧文件已有 interests 必须逐项原样保留")

    def test_old_file_partial_interests_preserved(self):
        st = Settings.from_dict({"interests": {"ai": False}})
        self.assertEqual(st.interests, {"ai": False},
                         "旧文件只写的领域不得被其他预置领域填充")

    def test_roundtrip_preserves_old_interests(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            st = Settings()
            st.interests = {"ai": True, "radar": False}
            SettingsStore(path).save(st)
            loaded = SettingsStore(path).load()
            self.assertEqual(loaded.interests, {"ai": True, "radar": False})

    def test_make_settings_fixture_isolates_legacy_domains(self):
        """测试工厂显式提供旧四领域；生产默认 Settings() 仍为空。"""
        fixture = make_settings()
        self.assertEqual(fixture.interests,
                         {"ai": True, "radar": True, "military": True, "politics": True})
        self.assertEqual(Settings().interests, {})
        override = make_settings(interests={"ai": False})
        self.assertEqual(override.interests, {"ai": False}, "overrides 仍可覆盖")


class SettingsWindowNoLegacyCheckboxTests(_UiFixture, unittest.TestCase):
    def setUp(self):
        self._prepare()

    def test_no_compat_cold_start_labels_or_vars(self):
        app = self._build_app()
        win = SettingsWindow(app)
        app.settings_win = win
        self.addCleanup(lambda: self._destroy(win))
        joined = _widget_texts(win.win)
        self.assertNotIn("兼容冷启动", joined, "设置页不得再显示旧固定领域复选框")
        for domain in ("雷达", "军事", "政治"):
            self.assertNotIn(domain, joined, f"设置页不得再显示预置爱好：{domain}")
        interest_vars = [k for k in win.vars if k.startswith("interest_")]
        self.assertEqual(interest_vars, [], "不得存在 interest_* 控件变量")

    def test_save_does_not_write_back_legacy_domains(self):
        app = self._build_app()
        # 模拟旧文件带来的 interests：保存流程不得改写这些旧值。
        app.settings.interests = {"ai": True, "radar": False}
        win = SettingsWindow(app)
        app.settings_win = win
        self.addCleanup(lambda: self._destroy(win))
        with mock.patch("news_sentinel.ui.messagebox.showinfo"), \
                mock.patch("news_sentinel.ui.messagebox.showerror"):
            win._save()
        loaded = SettingsStore(self.tmp_path / "settings.json").load()
        self.assertEqual(loaded.interests, {"ai": True, "radar": False},
                         "保存设置不得写回/篡改旧固定领域字段")

    @staticmethod
    def _destroy(win) -> None:
        try:
            win.win.destroy()
        except tk.TclError:
            pass


class FreshWizardNoSeedTests(_UiFixture, unittest.TestCase):
    def setUp(self):
        self._prepare()

    def test_fresh_wizard_step2_has_empty_seed_text(self):
        app = self._build_app()
        wizard = SetupWizard(app)
        app.wizard_win = wizard
        self.addCleanup(lambda: self._destroy(wizard))
        wizard._build_step2()
        seed_text = wizard.seed_text.get("1.0", "end")
        self.assertEqual(seed_text.strip(), "",
                         "全新向导第二步没有种子时输入框必须为空")
        texts = _widget_texts(wizard.frame)
        for domain in ("雷达", "军事", "政治", "兼容冷启动"):
            self.assertNotIn(domain, texts,
                             f"全新向导不得自动出现预置爱好：{domain}")

    @staticmethod
    def _destroy(wizard) -> None:
        try:
            wizard.win.destroy()
        except tk.TclError:
            pass


if __name__ == "__main__":
    unittest.main()
