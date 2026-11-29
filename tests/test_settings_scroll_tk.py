"""真实 Tk 隐藏窗口下的设置页滚动回归测试：Canvas/Scrollbar 唯一且双向互联、
内容高于缩小后的可视区、Windows 滚轮方向与 "break"、内嵌内容宽度跟随 Canvas、
重复 reload 不累积容器、绑定只存在于设置控件（无 bind_all 全局残留）、
主题换色覆盖新滚动容器、初始 geometry 保持 520x660；底部固定操作栏
（“应用”“取消”）位于滚动 Canvas 外、缩窗滚到底部仍完整可见、不随内容
滚动、不绑定滚轮，旧滚动内容保存按钮已删除且重复 reload 不累积。

约定（与 test_ui_theme_tk 相同）：
- SentinelApp.__new__ + fake 依赖 + 真实隐藏 tk.Tk；不连真实数据库、不访问
  网络、不弹真实对话框/色盘。
- 每个测试通过 addCleanup 恢复默认配色全局，避免测试顺序污染。
- 测试自行操作 widget（update_idletasks/update 真实处理布局），绝不结束本
  测试进程；window 尺寸变化用 geometry + update 驱动真实 <Configure> 事件。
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
BLUE = "#0000ff"
BLUE_UPPER = "#0000FF"


def _all_widgets(w):
    for child in w.winfo_children():
        yield child
        yield from _all_widgets(child)


def _current_palette():
    return {"main": ui_mod.BG_MAIN, "panel": ui_mod.BG_DEEP,
            "foreground": ui_mod.FG_MAIN, "muted": ui_mod.FG_MUTED,
            "badge": ui_mod.FG_BADGE, "active": ui_mod.BTN_ACTIVE}


class SettingsScrollTkTests(unittest.TestCase):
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
        # 设置页依赖 stub：来源状态读取、保存后的模型服务重建（均不触网）。
        self.app.store = SimpleNamespace(
            source_statuses=lambda: {},
            reset_tag_attempts=mock.Mock(return_value=0),
        )
        self.app.registry = SimpleNamespace(all_sources=lambda: [])
        self.app.scorer = SimpleNamespace(cfg={"thresholds": {}})
        self.app.summarizer = SimpleNamespace(is_configured=lambda: True, api_key="")
        self.app.model_client = SimpleNamespace(update_config=lambda cfg: None)
        self.app.tag_registry = SimpleNamespace(
            refresh=lambda: None, displays=lambda ids: [],
            register=lambda raw, origin="user": raw.strip().lower() or "x",
            display=lambda cid: cid,
        )
        self.app.prefs = SimpleNamespace(profile=lambda: InterestProfile())
        self.win = SettingsWindow(self.app)
        self.app.settings_win = self.win

    # ---- 工具 ----
    def _resize_and_update(self, geometry: str) -> None:
        """改变窗口尺寸并真实处理布局事件（驱动 <Configure>）。"""
        self.win.win.geometry(geometry)
        self.root.update_idletasks()
        self.root.update()

    def _canvases(self) -> list:
        return [w for w in _all_widgets(self.win.win) if isinstance(w, tk.Canvas)]

    def _scrollbars(self) -> list:
        return [w for w in _all_widgets(self.win.win) if isinstance(w, tk.Scrollbar)]

    def _wheel(self, delta: int) -> str:
        """直接调用滚轮处理函数（模拟 Windows <MouseWheel> 的 event.delta）。"""
        return self.win._on_settings_wheel(SimpleNamespace(delta=delta))

    def _buttons_with_text(self, text: str) -> list:
        return [w for w in _all_widgets(self.win.win)
                if isinstance(w, tk.Button) and str(w.cget("text")) == text]

    def _apply_button(self):
        return next(iter(self._buttons_with_text(APPLY_BUTTON_TEXT)), None)

    def _cancel_button(self):
        return next(iter(self._buttons_with_text(CANCEL_BUTTON_TEXT)), None)

    @staticmethod
    def _global_wheel_binding(root) -> str:
        try:
            return str(root.tk.call("bind", "all", "<MouseWheel>"))
        except tk.TclError:
            return ""

    # ---- 容器唯一性与互联 ----
    def test_single_canvas_and_scrollbar_linked_with_original_controls(self):
        canvases = self._canvases()
        scrollbars = self._scrollbars()
        self.assertEqual(len(canvases), 1, "reload 后应恰有一个 Canvas")
        self.assertEqual(len(scrollbars), 1, "reload 后应恰有一个垂直 Scrollbar")
        self.assertIs(canvases[0], self.win._scroll_canvas)
        self.assertTrue(self.win._settings_frame.winfo_exists())
        # 先让布局事件真实跑一轮（Canvas 初始为 1x1，滚动区域尚未成型）；
        # 缩至 520x320 使可滚动范围足够大，moveto(0.5) 不会被钳制到底部
        #（Canvas 的 yview_moveto 分数相对整个 scrollregion）。
        self._resize_and_update("520x320")
        # 双向关联：Canvas 视图变化反映到滚动条
        self.win._scroll_canvas.yview_moveto(0.5)
        self.root.update_idletasks()
        first, _last = scrollbars[0].get()
        self.assertAlmostEqual(first, 0.5, places=2, msg="Canvas yview 应驱动滚动条")
        # 滚动条的 command 应驱动 Canvas 视图（模拟拖动滚动条）
        command = str(scrollbars[0].cget("command"))
        self.root.tk.call(command, "moveto", "0.0")
        self.assertAlmostEqual(self.win._scroll_canvas.yview()[0], 0.0, places=3,
                               msg="滚动条 command 应驱动 Canvas yview")
        # 原设置控件仍在：底部“应用”“取消”按钮、来源状态、主题色值文本
        self.assertIsNotNone(self._apply_button(), "底部应用按钮应存在")
        self.assertIsNotNone(self._cancel_button(), "底部取消按钮应存在")
        old_save = [w for w in _all_widgets(self.win.win)
                    if isinstance(w, tk.Button) and "保存设置" in str(w.cget("text"))]
        self.assertEqual(old_save, [], "旧滚动内容保存按钮应已删除")
        self.assertTrue(self.win.sources_text.winfo_exists())
        texts = [str(w.cget("text")) for w in _all_widgets(self.win.win)
                 if isinstance(w, (tk.Label, tk.Button))]
        self.assertIn("界面主题颜色", texts)

    def test_initial_geometry_unchanged_520x660(self):
        self.root.update_idletasks()
        self.assertTrue(self.win.win.geometry().startswith("520x660"),
                        f"初始 geometry 应保持 520x660，实际 {self.win.win.geometry()}")

    # ---- 内容高于可视区 ----
    def test_content_taller_than_viewport_when_window_small(self):
        self._resize_and_update("520x320")
        canvas = self.win._scroll_canvas
        bbox = canvas.bbox("all")
        self.assertIsNotNone(bbox)
        content_height = bbox[3] - bbox[1]
        self.assertGreater(content_height, canvas.winfo_height(),
                           "520x320 下设置内容应高于可视区（需要滚动才能看到底部）")
        # scrollregion 已由内容 <Configure> 刷新为真实内容范围
        self.assertEqual(tuple(int(v) for v in str(canvas.cget("scrollregion")).split()),
                         (bbox[0], bbox[1], bbox[2], bbox[3]))

    # ---- 滚轮 ----
    def test_wheel_delta_minus_120_scrolls_down_from_top(self):
        self._resize_and_update("520x320")
        canvas = self.win._scroll_canvas
        self.assertAlmostEqual(canvas.yview()[0], 0.0, places=3)
        result = self._wheel(-120)
        self.assertEqual(result, "break", "滚轮处理函数应返回 break")
        self.assertGreater(canvas.yview()[0], 0.0, "delta=-120 应从顶部向下滚动")
        before = canvas.yview()[0]
        self._wheel(120)
        self.assertLess(canvas.yview()[0], before,
                        "delta=+120 应向反方向（上）移动")

    def test_wheel_reaches_bottom_then_moves_up(self):
        self._resize_and_update("520x320")
        canvas = self.win._scroll_canvas
        canvas.yview_moveto(1.0)
        self.root.update_idletasks()
        # Canvas 的 yview 分数相对整个 scrollregion：到底部时末尾分量为 1.0。
        self.assertGreaterEqual(canvas.yview()[1], 1.0 - 1e-6,
                                "yview_moveto(1.0) 后应到达底部")
        before = canvas.yview()[1]
        self._wheel(120)
        self.assertLess(canvas.yview()[1], before, "到底部后 delta=+120 应向上滚动")

    def test_wheel_fractional_delta_scrolls_at_least_one_unit(self):
        self._resize_and_update("520x320")
        canvas = self.win._scroll_canvas
        self._wheel(-60)  # 非 120 整数倍：按方向至少滚动 1 个单位
        self.assertGreater(canvas.yview()[0], 0.0, "delta=-60 也应向下至少滚动 1 个单位")

    # ---- 内嵌宽度跟随 Canvas ----
    def test_embedded_window_width_tracks_canvas_width_after_resize(self):
        self._resize_and_update("520x320")
        canvas = self.win._scroll_canvas
        self.assertGreater(canvas.winfo_width(), 1)
        width = int(canvas.itemcget(self.win._scroll_window_id, "width"))
        self.assertEqual(width, canvas.winfo_width(),
                         "内嵌窗口宽度应同步为 Canvas 当前宽度")
        self.assertGreater(width, 400, "内容不得被挤压成固定窄宽")
        self._resize_and_update("620x660")
        width = int(canvas.itemcget(self.win._scroll_window_id, "width"))
        self.assertEqual(width, canvas.winfo_width(), "窗口尺寸改变后宽度仍应同步")
        self.assertGreater(width, 500)

    # ---- reload 不累积 ----
    def test_reload_twice_keeps_single_container_no_accumulation(self):
        old_canvas = self.win._scroll_canvas
        old_frame = self.win._settings_frame
        self.win.reload()
        self.assertFalse(old_canvas.winfo_exists(), "旧 Canvas 应随 reload 销毁")
        self.assertFalse(old_frame.winfo_exists(), "旧内容 Frame 应随 reload 销毁")
        self.assertIsNot(self.win._scroll_canvas, old_canvas)
        self.win.reload()
        self.assertEqual(len(self._canvases()), 1)
        self.assertEqual(len(self._scrollbars()), 1)
        # 操作栏按钮同样不累积：重复 reload 后仍只有一个“应用”和一个“取消”
        self.assertEqual(len(self._buttons_with_text(APPLY_BUTTON_TEXT)), 1)
        self.assertEqual(len(self._buttons_with_text(CANCEL_BUTTON_TEXT)), 1)
        self.assertTrue(self.win._scroll_canvas.winfo_exists())
        self.assertTrue(self.win._settings_frame.winfo_exists())
        self.assertIsNotNone(self._apply_button(), "重复 reload 后原设置控件仍在")
        self.assertTrue(self.win.sources_text.winfo_exists())

    # ---- 绑定：存在于容器与后代，无 bind_all ----
    def test_wheel_bindings_on_canvas_frame_and_descendants_no_bind_all(self):
        canvas = self.win._scroll_canvas
        frame = self.win._settings_frame
        self.assertIn("<MouseWheel>", canvas.bind(), "Canvas 应有滚轮绑定")
        self.assertIn("<MouseWheel>", frame.bind(), "内容 Frame 应有滚轮绑定")
        theme_btn = self.win.theme_swatch
        self.assertIn("<MouseWheel>", theme_btn.bind(),
                      "代表性后代控件（主题色按钮）应有滚轮绑定")
        self.assertIn("<MouseWheel>", self.win.sources_text.bind(),
                      "代表性后代控件（来源状态 Text）应有滚轮绑定")
        # 底部固定操作栏按钮在滚动 Canvas 外：不需要也不应有滚轮绑定
        self.assertNotIn("<MouseWheel>", self.win.apply_button.bind(),
                         "应用按钮不得绑定滚轮（位于滚动 Canvas 外）")
        self.assertNotIn("<MouseWheel>", self.win.cancel_button.bind(),
                         "取消按钮不得绑定滚轮（位于滚动 Canvas 外）")
        # 打开 + 重复 reload 后全局 bind_all 绑定不得新增或残留
        baseline = self._global_wheel_binding(self.root)
        self.win.reload()
        self.assertEqual(self._global_wheel_binding(self.root), baseline,
                         "不得使用 bind_all（全局 <MouseWheel> 绑定不得变化）")

    # ---- 固定操作栏：位于 Canvas 外、缩窗滚到底部仍可见 ----
    def test_action_bar_outside_canvas_visible_when_shrunk_and_scrolled(self):
        self._resize_and_update("520x320")
        canvas = self.win._scroll_canvas
        canvas.yview_moveto(1.0)
        self.root.update_idletasks()
        self.root.update()

        def _is_descendant(widget, ancestor) -> bool:
            while widget is not None:
                if widget is ancestor:
                    return True
                widget = widget.master
            return False

        for name, btn in (("应用", self.win.apply_button),
                          ("取消", self.win.cancel_button)):
            self.assertIsNotNone(btn)
            self.assertFalse(_is_descendant(btn, canvas),
                             f"{name}按钮不得位于滚动 Canvas 内（应固定在底部）")
            self.assertTrue(btn.winfo_ismapped(), f"{name}按钮缩窗后应仍可见")
            self.assertGreater(btn.winfo_width(), 1, f"{name}按钮应有真实尺寸")
        # 靠右排列：应用在最右，取消在其左侧
        self.assertGreater(self.win.apply_button.winfo_rootx(),
                           self.win.cancel_button.winfo_rootx())
        # 操作栏整体位于滚动区域之下、窗口底边之内（不被裁剪）
        canvas_bottom = canvas.winfo_rooty() + canvas.winfo_height()
        bar_top = min(self.win.apply_button.winfo_rooty(),
                      self.win.cancel_button.winfo_rooty())
        bar_bottom = max(self.win.apply_button.winfo_rooty() + self.win.apply_button.winfo_height(),
                         self.win.cancel_button.winfo_rooty() + self.win.cancel_button.winfo_height())
        self.assertLessEqual(canvas_bottom, bar_top + 2,
                             "滚动 Canvas 区域应结束于操作栏之上")
        self.assertLessEqual(bar_bottom,
                             self.win.win.winfo_rooty() + self.win.win.winfo_height(),
                             "操作栏不得超出窗口底边")

    # ---- 主题递归换色覆盖新容器 ----
    def test_theme_recolor_reaches_scroll_containers(self):
        self.app.apply_theme(BLUE)
        palette = derive_palette(BLUE_UPPER)
        self.assertEqual(str(self.win._scroll_canvas.cget("bg")), palette["main"],
                         "主题预览应递归覆盖 Canvas")
        self.assertEqual(str(self.win._settings_frame.cget("bg")), palette["main"],
                         "主题预览应递归覆盖内容 Frame")
        self.assertEqual(str(self.win.win.cget("bg")), palette["main"])


if __name__ == "__main__":
    unittest.main()
