"""真实 Tk 隐藏窗口下的主题换色测试：apply_theme 递归换色、Entry 白底不动、
色盘流程（mock colorchooser，绝不弹真实对话框）、保存持久化与 key 保留。

约定（与 test_ui_card_tk 相同）：
- SentinelApp.__new__ + fake 依赖 + 真实隐藏 tk.Tk；不连真实数据库、不访问网络、
  不打开真实色盘/浏览器/消息框（colorchooser / messagebox 一律 mock）。
- 每个测试通过 addCleanup 恢复默认配色全局，避免测试顺序污染。
- 测试自行操作 widget，绝不结束本测试进程。
"""
from __future__ import annotations

import queue
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import tkinter as tk
except ImportError:  # pragma: no cover
    tk = None

from news_sentinel import ui as ui_mod
from news_sentinel.models import Alert
from news_sentinel.preferences import InterestProfile
from news_sentinel.storage import SettingsStore
from news_sentinel.theme import DEFAULT_THEME_COLOR, derive_palette
from news_sentinel.ui import SettingsWindow, SentinelApp, _set_palette_globals
from tests.helpers import make_settings

SAVE_BUTTON_TEXT = "应用"
BLUE = "#0000ff"          # mock 色盘返回值（小写，验证规范化）
BLUE_UPPER = "#0000FF"


def make_alert(**kw) -> Alert:
    base = dict(event_id="ev-theme", title="6.5级地震袭击测试城 救援已展开",
                summary="测试城发生6.5级地震，多家独立来源报道建筑受损。",
                domain="general", status="verified", origin_count=3,
                origin_names=["Wire"], reason_key="first", reason_text="首次达到推送条件",
                streams=["general"], latest_at=1768500000.0, demo=True,
                detail_url="https://news.test/report")
    base.update(kw)
    return Alert(**base)


def _all_widgets(w):
    for child in w.winfo_children():
        yield child
        yield from _all_widgets(child)


def _buttons_of(win):
    return [w for w in _all_widgets(win) if isinstance(w, tk.Button)]


def _button_by_text(win, text):
    for w in _buttons_of(win):
        if str(w.cget("text")) == text:
            return w
    return None


def _current_palette():
    return {"main": ui_mod.BG_MAIN, "panel": ui_mod.BG_DEEP,
            "foreground": ui_mod.FG_MAIN, "muted": ui_mod.FG_MUTED,
            "badge": ui_mod.FG_BADGE, "active": ui_mod.BTN_ACTIVE}


class ThemeTkTests(unittest.TestCase):
    def setUp(self):
        if tk is None:
            self.skipTest("tkinter 不可用")
        # 快照当前全局配色，测试结束后恢复，避免污染其他测试。
        self.saved = _current_palette()
        self.addCleanup(_set_palette_globals, self.saved)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.app = SentinelApp.__new__(SentinelApp)
        self.app.root = self.root
        self.app.settings = make_settings()
        self.app.settings_store = SettingsStore(self.tmp_path / "settings.json")
        self.app.card = None
        self.app.card_hide_job = None
        self.app.history_win = None
        self.app.settings_win = None
        self.app.tray = None
        self.app.tab = None
        self.app._closing = False
        self.app._palette = None
        self.app._apply_saved_theme()
        # 个性化依赖 stub：卡片展示只读反馈状态与标签展示名。
        self.app.store = SimpleNamespace(
            get_feedback=lambda event_id: None,
            source_statuses=lambda: {},
        )
        self.app.tag_registry = SimpleNamespace(
            refresh=lambda: None, displays=lambda ids: [],
            register=lambda raw, origin="user": raw.strip().lower() or "x",
            display=lambda cid: cid,
        )
        self.app.prefs = SimpleNamespace(profile=lambda: InterestProfile())

    # ---- 工具 ----
    def _fake_summarizer(self):
        self.app.summarizer = SimpleNamespace(is_configured=lambda: True, api_key="")
        # 个性化模型接入 stub：保存设置时重建服务不触网。
        self.app.model_client = SimpleNamespace(update_config=lambda cfg: None)

    def _show_card(self):
        self._fake_summarizer()
        self.app.show_card(make_alert())
        self.assertIsNotNone(self.app.card)
        return self.app.card

    def _open_settings(self):
        """用 fake 依赖打开真实 SettingsWindow（真实 Tk，隐藏窗口）。"""
        self.app.store = SimpleNamespace(
            source_statuses=lambda: {},
            # 生产 Store 契约：保存设置会重建模型服务，配置指纹首次建立时重置
            # 历史事件打标计数；此前 fake 缺该方法导致 AttributeError 走进
            # log.exception（测试虽绿但掩盖异常）。
            reset_tag_attempts=mock.Mock(return_value=0),
        )
        self.app.registry = SimpleNamespace(all_sources=lambda: [])
        self.app.scorer = SimpleNamespace(cfg={"thresholds": {}})
        self._fake_summarizer()
        win = SettingsWindow(self.app)
        self.app.settings_win = win
        return win

    # ---- apply_theme 递归换色 ----
    def test_apply_theme_recolors_card_labels_and_buttons(self):
        card = self._show_card()
        old_main = self.saved["main"]
        labels = [w for w in _all_widgets(card) if isinstance(w, tk.Label)]
        buttons = [w for w in _all_widgets(card) if isinstance(w, tk.Button)]
        self.assertTrue(labels and buttons)
        for w in labels:
            self.assertEqual(str(w.cget("bg")).upper(), old_main.upper())
        returned = self.app.apply_theme(BLUE)
        self.assertEqual(returned, BLUE_UPPER)
        self.assertEqual(self.app.settings.theme_color, BLUE_UPPER)
        palette = derive_palette(BLUE_UPPER)
        for w in labels:
            self.assertEqual(str(w.cget("bg")), palette["main"])
        for b in buttons:
            self.assertEqual(str(b.cget("bg")), palette["panel"])
            self.assertEqual(str(b.cget("fg")), palette["foreground"])
            self.assertEqual(str(b.cget("activebackground")), palette["active"])
            self.assertEqual(str(b.cget("disabledforeground")), palette["muted"])

    def test_entry_system_white_background_not_touched(self):
        frame = tk.Frame(self.root, bg=self.saved["main"])
        entry = tk.Entry(frame, bg="#FFFFFF", fg="#000000")
        entry_invalid = tk.Entry(frame)  # 未显式设置颜色的 Entry 同样保持默认
        label = tk.Label(frame, text="x", bg=self.saved["main"],
                         fg=self.saved["foreground"])
        frame.pack()
        self.app.apply_theme(BLUE)
        self.assertEqual(str(entry.cget("bg")).upper(), "#FFFFFF")
        self.assertEqual(str(entry.cget("fg")).upper(), "#000000")
        self.assertNotIn(str(entry_invalid.cget("bg")).upper(),
                         {v.upper() for v in derive_palette(BLUE_UPPER).values()})
        self.assertEqual(str(label.cget("bg")), derive_palette(BLUE_UPPER)["main"])

    def test_future_card_uses_new_globals(self):
        self.app.apply_theme(BLUE)
        card = self._show_card()
        palette = derive_palette(BLUE_UPPER)
        labels = [w for w in _all_widgets(card) if isinstance(w, tk.Label)]
        for w in labels:
            self.assertEqual(str(w.cget("bg")), palette["main"])

    def test_history_window_text_and_listbox_recolored(self):
        win = tk.Toplevel(self.root)
        win.withdraw()
        old = self.saved
        text = tk.Text(win, bg=old["panel"], fg=old["foreground"],
                       insertbackground=old["foreground"])
        listbox = tk.Listbox(win, bg=old["panel"], fg=old["foreground"],
                             selectbackground=old["active"])
        text.pack()
        listbox.pack()
        self.app.history_win = SimpleNamespace(win=win)
        self.app.apply_theme(BLUE)
        palette = derive_palette(BLUE_UPPER)
        self.assertEqual(str(text.cget("bg")), palette["panel"])
        self.assertEqual(str(text.cget("fg")), palette["foreground"])
        self.assertEqual(str(text.cget("insertbackground")), palette["foreground"])
        self.assertEqual(str(listbox.cget("selectbackground")), palette["active"])

    def test_apply_theme_tolerates_destroyed_widgets_and_card(self):
        card = self._show_card()
        # 销毁全部一级子控件（destroy 级联其子树）后再换色，不得抛异常。
        for child in list(card.winfo_children()):
            child.destroy()
        self.app.apply_theme(BLUE)
        # 整张卡片已销毁后再次换色同样安全（不让轮询死亡）。
        self.app.card.destroy()
        self.app.apply_theme(DEFAULT_THEME_COLOR)
        self.assertEqual(ui_mod.BG_MAIN, derive_palette(DEFAULT_THEME_COLOR)["main"])

    def test_poll_loop_survives_theme_changes(self):
        self._show_card()
        self.app.ui_queue = queue.Queue()
        self.app.source_states = {}
        self.app.store = SimpleNamespace(
            set_source_status=lambda *a: None)
        self.app.alert_gate = ui_mod.AlertSerialGate()
        self.app.last_alert = None
        self.app.apply_theme(BLUE)
        self.app._poll()  # 不得抛异常；轮询照常重调度（root.after 已注册）
        self.app._closing = True  # 阻止 _poll 继续注册下一轮

    def test_apply_theme_invalid_value_falls_back_to_default(self):
        returned = self.app.apply_theme("不是颜色")
        self.assertEqual(returned, DEFAULT_THEME_COLOR)
        self.assertEqual(self.app.settings.theme_color, DEFAULT_THEME_COLOR)
        self.assertEqual(ui_mod.BG_MAIN,
                         derive_palette(DEFAULT_THEME_COLOR)["main"])

    # ---- 设置窗口：色盘流程（mock） ----
    def test_settings_window_has_theme_section(self):
        win = self._open_settings()
        texts = [str(w.cget("text")) for w in _all_widgets(win.win)
                 if isinstance(w, (tk.Label, tk.Button))]
        self.assertIn("界面主题颜色", texts)
        self.assertIn("选择颜色", texts)
        self.assertIn("恢复默认", texts)
        self.assertIn(DEFAULT_THEME_COLOR, texts)  # 当前色值 #RRGGBB 文本
        swatch = _button_by_text(win.win, "选择颜色")
        self.assertEqual(str(swatch.cget("bg")), DEFAULT_THEME_COLOR)

    def test_colorchooser_initial_color_and_apply_preview(self):
        win = self._open_settings()
        swatch = _button_by_text(win.win, "选择颜色")
        with mock.patch("news_sentinel.ui.colorchooser.askcolor",
                        return_value=((0, 0, 255), BLUE)) as ask, \
                mock.patch.object(self.app.settings_store, "save") as save_mock:
            swatch.invoke()
        ask.assert_called_once()
        kwargs = ask.call_args.kwargs
        self.assertEqual(kwargs.get("color"), DEFAULT_THEME_COLOR, "色盘初始色应为当前主题色")
        self.assertEqual(kwargs.get("title"), "选择界面主题颜色")
        self.assertIs(kwargs.get("parent"), win.win)
        # 选蓝立即改变 app.settings 与现有控件
        self.assertEqual(self.app.settings.theme_color, BLUE_UPPER)
        self.assertEqual(win.theme_color_var.get(), BLUE_UPPER)
        self.assertEqual(str(win.theme_value_label.cget("text")), BLUE_UPPER)
        palette = derive_palette(BLUE_UPPER)
        self.assertEqual(str(swatch.cget("bg")), palette["main"])
        self.assertEqual(ui_mod.BG_MAIN, palette["main"])
        save_mock.assert_not_called()  # 预览不写文件

    def test_colorchooser_cancel_changes_nothing(self):
        win = self._open_settings()
        swatch = _button_by_text(win.win, "选择颜色")
        for cancel_result in ((None, None), None):
            with mock.patch("news_sentinel.ui.colorchooser.askcolor",
                            return_value=cancel_result):
                swatch.invoke()
        self.assertEqual(self.app.settings.theme_color, DEFAULT_THEME_COLOR)
        self.assertEqual(win.theme_color_var.get(), DEFAULT_THEME_COLOR)
        self.assertEqual(ui_mod.BG_MAIN, self.saved["main"])

    def test_restore_default_button_previews_brick_red(self):
        win = self._open_settings()
        swatch = _button_by_text(win.win, "选择颜色")
        with mock.patch("news_sentinel.ui.colorchooser.askcolor",
                        return_value=((0, 0, 255), BLUE)):
            swatch.invoke()
        self.assertEqual(ui_mod.BG_MAIN, derive_palette(BLUE_UPPER)["main"])
        reset = _button_by_text(win.win, "恢复默认")
        reset.invoke()
        self.assertEqual(self.app.settings.theme_color, DEFAULT_THEME_COLOR)
        self.assertEqual(str(win.theme_value_label.cget("text")),
                         DEFAULT_THEME_COLOR)
        self.assertEqual(ui_mod.BG_MAIN, derive_palette(DEFAULT_THEME_COLOR)["main"])
        self.assertFalse((self.tmp_path / "settings.json").exists(), "恢复默认只预览，不写文件")

    def test_save_persists_theme_and_keeps_model_key(self):
        self.app.settings.model = dict(self.app.settings.model, api_key="sk-fake-theme-key")
        win = self._open_settings()
        swatch = _button_by_text(win.win, "选择颜色")
        with mock.patch("news_sentinel.ui.colorchooser.askcolor",
                        return_value=((0, 0, 255), BLUE)):
            swatch.invoke()
        save_btn = _button_by_text(win.win, SAVE_BUTTON_TEXT)
        self.assertIsNotNone(save_btn)
        with mock.patch("news_sentinel.ui.messagebox.showinfo") as info, \
                mock.patch("news_sentinel.ui.messagebox.showerror") as err, \
                mock.patch("news_sentinel.ui.log.exception") as log_exception:
            save_btn.invoke()
        err.assert_not_called()
        info.assert_called_once()
        # 正常保存路径不得记录任何异常（此前 fake store 缺 reset_tag_attempts
        # 会在 _rebuild_model_services 里 AttributeError 并被 log.exception 掩盖）。
        log_exception.assert_not_called()
        self.app.store.reset_tag_attempts.assert_called_once_with()
        self.assertIn("主题颜色已保存", str(info.call_args))
        settings_path = self.tmp_path / "settings.json"
        loaded = SettingsStore(settings_path).load()
        self.assertEqual(loaded.theme_color, BLUE_UPPER)
        self.assertEqual(loaded.model.get("api_key"), "sk-fake-theme-key",
                         "保存主题色不得丢失模型 key")

    def test_settings_window_itself_recolored_on_preview(self):
        win = self._open_settings()
        top_label = next(w for w in _all_widgets(win.win)
                         if isinstance(w, tk.Label)
                         and str(w.cget("text")) == "界面主题颜色")
        self.assertEqual(str(top_label.cget("bg")), self.saved["main"])
        swatch = _button_by_text(win.win, "选择颜色")
        with mock.patch("news_sentinel.ui.colorchooser.askcolor",
                        return_value=((0, 0, 255), BLUE)):
            swatch.invoke()
        palette = derive_palette(BLUE_UPPER)
        self.assertEqual(str(top_label.cget("bg")), palette["main"])
        self.assertEqual(str(win.win.cget("bg")), palette["main"])


if __name__ == "__main__":
    unittest.main()
