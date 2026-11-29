"""真实 Tk 下设置页“应用/取消”动作回归（离线）：

- 固定底部操作栏：窗口底部始终可见“应用”“取消”，按钮在滚动 Canvas 外，
  文案精确；旧滚动内容保存按钮（“保存设置（…）”）已删除；应用不关闭窗口；
  重复 reload 后按钮不累积；
- 三个阈值设置成非默认值 → 点击“应用”：临时 settings.json 三项值与
  app.settings.thresholds 三项值一致；销毁并新建 SettingsWindow 后 StringVar
  回显一致（app.scorer.cfg thresholds 显式设为默认值，输入与其不同）；
- 修改阈值后点击“取消”，以及另一测试走 _close/WM 关闭同一路径：文件与
  app.settings 均未变化，重开仍为原（默认）值；
- 主题预览后取消恢复“最近已应用主题色”；成功应用新主题后再取消，已应用
  颜色与设置保留（预览经 theme_color_var + app.apply_theme 模拟，不打开
  系统色盘）；
- 预览后外部操作触发 reload：reload 保留“最近已应用主题色”、不把内存中
  未保存预览色误当作已应用色——默认主题下预览 BLUE → reload → 取消恢复
  默认色且不写文件；已应用 GREEN → 预览 BLUE → reload → 取消保留 GREEN；
- 非法阈值：不落盘、显示错误且不显示成功，窗口保持打开可修正；
- settings_store.save 抛 OSError：报错且无成功提示，app.settings 对象及
  阈值保持保存前状态（无半保存），窗口保持打开。

约定（与 test_settings_model_tk 相同）：SentinelApp.__new__ + fake 依赖 +
真实隐藏 tk.Tk；messagebox 全程 mock，不触网、不弹真实对话框、不读取真实
用户的 data/settings.json（全部写入临时目录）。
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

from news_sentinel import ui as ui_mod
from news_sentinel.preferences import InterestProfile
from news_sentinel.storage import SettingsStore
from news_sentinel.theme import DEFAULT_THEME_COLOR, derive_palette
from news_sentinel.ui import SettingsWindow, SentinelApp, _set_palette_globals
from tests.helpers import make_settings

APPLY_BUTTON_TEXT = "应用"
CANCEL_BUTTON_TEXT = "取消"
OLD_SAVE_BUTTON_TEXT = "保存设置（评分立即生效，采集下一轮生效）"

# 显式默认阈值（与生产 scoring.json 默认一致），测试输入与其不同。
DEFAULT_THRESHOLDS = {"H_push": 75.0, "I_push": 80.0, "R_push": 70.0}
NEW_THRESHOLDS = {"H_push": 88.5, "I_push": 77.25, "R_push": 66.75}
BLUE_UPPER = "#0000FF"
GREEN_UPPER = "#00AA00"


def _current_palette():
    return {"main": ui_mod.BG_MAIN, "panel": ui_mod.BG_DEEP,
            "foreground": ui_mod.FG_MAIN, "muted": ui_mod.FG_MUTED,
            "badge": ui_mod.FG_BADGE, "active": ui_mod.BTN_ACTIVE}


def _all_widgets(w):
    for child in w.winfo_children():
        yield child
        yield from _all_widgets(child)


def _is_descendant(widget, ancestor) -> bool:
    while widget is not None:
        if widget is ancestor:
            return True
        widget = widget.master
    return False


class SettingsActionsTkTests(unittest.TestCase):
    def setUp(self):
        if tk is None:
            self.skipTest("tkinter 不可用")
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
        self.app.data_dir = self.tmp_path
        self.app.settings = make_settings()
        self.app.settings_store = SettingsStore(self.tmp_path / "settings.json")
        self.app.card = None
        self.app.card_hide_job = None
        self.app.history_win = None
        self.app.submit_win = None
        self.app.wizard_win = None
        self.app.settings_win = None
        self.app.tray = None
        self.app.tab = None
        self.app._closing = False
        self.app._palette = None
        self.app._apply_saved_theme()
        self.app.store = SimpleNamespace(
            source_statuses=lambda: {},
            reset_tag_attempts=mock.Mock(return_value=0),
        )
        self.app.registry = SimpleNamespace(all_sources=lambda: [])
        # 评分器阈值显式设为默认值：用户输入与其不同才能证明“用户覆盖”生效。
        self.app.scorer = SimpleNamespace(cfg={"thresholds": dict(DEFAULT_THRESHOLDS)})
        self.app.summarizer = SimpleNamespace(is_configured=lambda: True, api_key="")
        self.app.model_client = SimpleNamespace(update_config=lambda cfg: None)
        self.app.tag_registry = SimpleNamespace(
            refresh=lambda: None, displays=lambda ids: [],
            register=lambda raw, origin="user": raw.strip().lower() or "x",
            display=lambda cid: cid,
        )
        self.app.prefs = SimpleNamespace(profile=lambda: InterestProfile())
        self.wins: list[SettingsWindow] = []
        self.addCleanup(self._close_all)

    def _close_all(self):
        for win in self.wins:
            try:
                win.win.destroy()
            except tk.TclError:
                pass

    def _open(self) -> SettingsWindow:
        win = SettingsWindow(self.app)
        self.app.settings_win = win
        self.wins.append(win)
        return win

    def _settings_file(self) -> Path:
        return self.tmp_path / "settings.json"

    def _buttons_with_text(self, win, text: str) -> list:
        return [w for w in _all_widgets(win.win)
                if isinstance(w, tk.Button) and str(w.cget("text")) == text]

    def _set_thresholds(self, win, values):
        for key, value in values.items():
            win.threshold_vars[key].set(value)

    # ---- 固定操作栏：存在、文案精确、旧按钮消失、应用不关窗、reload 不累积 ----
    def test_fixed_action_bar_buttons_exist_old_save_button_gone(self):
        win = self._open()
        self.assertIsNotNone(getattr(win, "apply_button", None), "应有 self.apply_button")
        self.assertIsNotNone(getattr(win, "cancel_button", None), "应有 self.cancel_button")
        self.assertEqual(len(self._buttons_with_text(win, APPLY_BUTTON_TEXT)), 1)
        self.assertEqual(len(self._buttons_with_text(win, CANCEL_BUTTON_TEXT)), 1)
        self.assertEqual(len(self._buttons_with_text(win, OLD_SAVE_BUTTON_TEXT)), 0,
                         "旧滚动内容保存按钮应已删除")
        self.assertFalse(_is_descendant(win.apply_button, win._scroll_canvas),
                         "应用按钮应位于滚动 Canvas 外")
        self.assertFalse(_is_descendant(win.cancel_button, win._scroll_canvas),
                         "取消按钮应位于滚动 Canvas 外")
        win.reload()
        self.assertEqual(len(self._buttons_with_text(win, APPLY_BUTTON_TEXT)), 1,
                         "重复 reload 后应用按钮不得累积")
        self.assertEqual(len(self._buttons_with_text(win, CANCEL_BUTTON_TEXT)), 1,
                         "重复 reload 后取消按钮不得累积")
        self.assertEqual(len(self._buttons_with_text(win, OLD_SAVE_BUTTON_TEXT)), 0)

    def test_apply_does_not_close_window(self):
        win = self._open()
        self._set_thresholds(win, {k: str(v) for k, v in NEW_THRESHOLDS.items()})
        apply_button = self._buttons_with_text(win, APPLY_BUTTON_TEXT)[0]
        with mock.patch("news_sentinel.ui.messagebox.showinfo"), \
                mock.patch("news_sentinel.ui.messagebox.showerror"):
            apply_button.invoke()
        self.assertTrue(win.win.winfo_exists(), "点击“应用”后窗口应保持打开")
        self.assertIs(self.app.settings_win, win)

    # ---- 复现回归：应用 → 落盘 → 重开回显（原旧链路复现用例的正式版） ----
    def test_thresholds_apply_then_persist_and_reopen_echo(self):
        win = self._open()
        self._set_thresholds(win, {k: str(v) for k, v in NEW_THRESHOLDS.items()})
        apply_button = self._buttons_with_text(win, APPLY_BUTTON_TEXT)[0]
        with mock.patch("news_sentinel.ui.messagebox.showinfo") as info, \
                mock.patch("news_sentinel.ui.messagebox.showerror") as err:
            apply_button.invoke()
        err.assert_not_called()
        info.assert_called_once()
        self.assertIn("设置已应用并保存", str(info.call_args))
        # 临时 settings.json 三项值
        loaded = SettingsStore(self._settings_file()).load()
        for key, expected in NEW_THRESHOLDS.items():
            self.assertEqual(loaded.thresholds.get(key), expected,
                             f"settings.json 中 {key} 应为用户覆盖值")
            self.assertIsInstance(loaded.thresholds.get(key), float,
                                  f"settings.json 中 {key} 应保存为 float")
        # 运行内存对象
        for key, expected in NEW_THRESHOLDS.items():
            self.assertEqual(self.app.settings.thresholds.get(key), expected,
                             f"app.settings.thresholds[{key}] 应同步")
        # 销毁并新建 SettingsWindow：StringVar 回显一致
        win.win.destroy()
        self.wins.clear()
        win2 = self._open()
        for key, expected in NEW_THRESHOLDS.items():
            self.assertEqual(win2.threshold_vars[key].get(), str(expected),
                             f"重开后 {key} StringVar 应回显已保存值")

    # ---- 取消：丢弃未应用修改 ----
    def test_cancel_discards_threshold_changes(self):
        win = self._open()
        self._set_thresholds(win, {k: str(v) for k, v in NEW_THRESHOLDS.items()})
        cancel_button = self._buttons_with_text(win, CANCEL_BUTTON_TEXT)[0]
        with mock.patch("news_sentinel.ui.messagebox.showinfo") as info, \
                mock.patch("news_sentinel.ui.messagebox.showerror") as err:
            cancel_button.invoke()
        info.assert_not_called()
        err.assert_not_called()
        self.assertFalse(self._settings_file().exists(), "取消不得写设置文件")
        self.assertEqual(self.app.settings.thresholds, {}, "取消不得改动运行内存阈值")
        self.assertIsNone(self.app.settings_win, "取消后 settings_win 应清空")
        # 重开：StringVar 回显原（默认）值
        win2 = self._open()
        for key, default in DEFAULT_THRESHOLDS.items():
            self.assertEqual(win2.threshold_vars[key].get(), str(default),
                             f"取消后重开 {key} 应回显原值")

    def test_wm_close_same_path_discards_threshold_changes(self):
        win = self._open()
        self._set_thresholds(win, {k: str(v) for k, v in NEW_THRESHOLDS.items()})
        # 走 WM 关闭同一路径：调用窗口注册的 WM_DELETE_WINDOW 处理器
        handler = win.win.protocol("WM_DELETE_WINDOW")
        self.root.tk.call(handler)
        self.assertFalse(self._settings_file().exists(), "WM 关闭不得写设置文件")
        self.assertEqual(self.app.settings.thresholds, {}, "WM 关闭不得改动运行内存阈值")
        self.assertIsNone(self.app.settings_win)
        win2 = self._open()
        for key, default in DEFAULT_THRESHOLDS.items():
            self.assertEqual(win2.threshold_vars[key].get(), str(default),
                             f"WM 关闭后重开 {key} 应回显原值")

    # ---- 主题预览：取消恢复 / 应用后取消保留 ----
    def test_theme_preview_then_cancel_restores_applied_color(self):
        win = self._open()
        # 模拟色盘预览：直接设置 theme_color_var 并 apply_theme（不打开系统色盘）
        win.theme_color_var.set(BLUE_UPPER)
        self.app.apply_theme(BLUE_UPPER)
        self.assertEqual(self.app.settings.theme_color, BLUE_UPPER,
                         "预览应即时写入内存主题色")
        self.assertEqual(ui_mod.BG_MAIN, derive_palette(BLUE_UPPER)["main"])
        win._close()
        self.assertEqual(self.app.settings.theme_color, DEFAULT_THEME_COLOR,
                         "取消应恢复最近已应用主题色")
        self.assertEqual(ui_mod.BG_MAIN, derive_palette(DEFAULT_THEME_COLOR)["main"])
        self.assertFalse(self._settings_file().exists(), "仅预览未应用：不得写文件")

    def test_theme_applied_then_cancel_keeps_applied_color(self):
        win = self._open()
        win.theme_color_var.set(GREEN_UPPER)
        with mock.patch("news_sentinel.ui.messagebox.showinfo"), \
                mock.patch("news_sentinel.ui.messagebox.showerror") as err:
            self._buttons_with_text(win, APPLY_BUTTON_TEXT)[0].invoke()
        err.assert_not_called()
        self.assertEqual(self.app.settings.theme_color, GREEN_UPPER)
        self.assertEqual(win._applied_theme_color, GREEN_UPPER,
                         "成功应用后应更新最近已应用主题色")
        loaded = SettingsStore(self._settings_file()).load()
        self.assertEqual(loaded.theme_color, GREEN_UPPER)
        # 再次预览另一颜色后取消：保留刚应用的主题与设置
        win.theme_color_var.set(BLUE_UPPER)
        self.app.apply_theme(BLUE_UPPER)
        win._close()
        self.assertEqual(self.app.settings.theme_color, GREEN_UPPER,
                         "成功应用后再取消应保留已应用主题色")
        self.assertEqual(ui_mod.BG_MAIN, derive_palette(GREEN_UPPER)["main"])
        loaded2 = SettingsStore(self._settings_file()).load()
        self.assertEqual(loaded2.theme_color, GREEN_UPPER, "文件中的已应用主题不变")

    # ---- 复现回归：预览 → 外部操作触发 reload → 取消仍恢复最近已应用色 ----
    def test_preview_reload_then_cancel_restores_default_color(self):
        win = self._open()
        # 模拟色盘预览（theme_color_var + apply_theme），随后外部操作触发 reload
        win.theme_color_var.set(BLUE_UPPER)
        self.app.apply_theme(BLUE_UPPER)
        self.assertEqual(self.app.settings.theme_color, BLUE_UPPER)
        win.reload()
        # reload 不得把内存中的未保存预览色误当作“最近已应用主题色”
        self.assertEqual(win._applied_theme_color, DEFAULT_THEME_COLOR,
                         "reload 应保留最近已应用主题色，而非未保存预览色")
        win._close()
        self.assertEqual(self.app.settings.theme_color, DEFAULT_THEME_COLOR,
                         "预览 → reload → 取消应恢复最近已应用主题色")
        self.assertEqual(ui_mod.BG_MAIN,
                         derive_palette(DEFAULT_THEME_COLOR)["main"])
        self.assertFalse(self._settings_file().exists(),
                         "仅预览未应用：取消不得写设置文件")

    def test_applied_green_preview_blue_reload_cancel_keeps_green(self):
        win = self._open()
        with mock.patch("news_sentinel.ui.messagebox.showinfo"), \
                mock.patch("news_sentinel.ui.messagebox.showerror") as err:
            win.theme_color_var.set(GREEN_UPPER)
            self._buttons_with_text(win, APPLY_BUTTON_TEXT)[0].invoke()
        err.assert_not_called()
        self.assertEqual(win._applied_theme_color, GREEN_UPPER)
        # 预览另一颜色 → reload → 取消：保留刚应用的 GREEN
        win.theme_color_var.set(BLUE_UPPER)
        self.app.apply_theme(BLUE_UPPER)
        win.reload()
        self.assertEqual(win._applied_theme_color, GREEN_UPPER,
                         "reload 应保留已应用的 GREEN，而非预览的 BLUE")
        win._close()
        self.assertEqual(self.app.settings.theme_color, GREEN_UPPER,
                         "已应用 GREEN → 预览 BLUE → reload → 取消应保留 GREEN")
        self.assertEqual(ui_mod.BG_MAIN, derive_palette(GREEN_UPPER)["main"])
        loaded = SettingsStore(self._settings_file()).load()
        self.assertEqual(loaded.theme_color, GREEN_UPPER,
                         "文件中的已应用主题不受预览/reload/取消影响")

    # ---- 非法输入：报错、不落盘、无成功提示 ----
    def test_invalid_threshold_not_saved_error_shown(self):
        win = self._open()
        win.threshold_vars["I_push"].set("abc")
        with mock.patch("news_sentinel.ui.messagebox.showinfo") as info, \
                mock.patch("news_sentinel.ui.messagebox.showerror") as err:
            self._buttons_with_text(win, APPLY_BUTTON_TEXT)[0].invoke()
        info.assert_not_called()
        err.assert_called_once()
        message = str(err.call_args)
        self.assertIn("设置无效", message)
        self.assertIn("不是数字", message)
        self.assertIn("尚未保存", message)
        self.assertFalse(self._settings_file().exists(), "校验失败不得写文件")
        self.assertEqual(self.app.settings.thresholds, {})
        self.assertTrue(win.win.winfo_exists(), "校验失败后窗口应保持打开以便修正")

    # ---- 落盘异常：明确报错、无成功提示、无半保存 ----
    def test_save_oserror_no_half_save_state(self):
        win = self._open()
        self._set_thresholds(win, {"H_push": "91.5"})
        win.auto_hide_var.set("30")
        win.theme_color_var.set(GREEN_UPPER)
        with mock.patch.object(self.app.settings_store, "save",
                               side_effect=OSError("disk full")), \
                mock.patch("news_sentinel.ui.messagebox.showinfo") as info, \
                mock.patch("news_sentinel.ui.messagebox.showerror") as err:
            self._buttons_with_text(win, APPLY_BUTTON_TEXT)[0].invoke()
        info.assert_not_called()
        err.assert_called_once()
        self.assertIn("设置保存失败", str(err.call_args))
        # app.settings 对象保持保存前状态：阈值、隐藏秒数、主题均未被候选值污染
        self.assertEqual(self.app.settings.thresholds, {})
        self.assertEqual(self.app.settings.auto_hide_seconds, 12)
        self.assertEqual(self.app.settings.theme_color, DEFAULT_THEME_COLOR)
        self.assertFalse(self._settings_file().exists(), "落盘失败不得写文件")
        self.assertTrue(win.win.winfo_exists(), "落盘失败后窗口应保持打开以便重试")


if __name__ == "__main__":
    unittest.main()
