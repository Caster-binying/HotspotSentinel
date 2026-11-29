"""真实 Tk 隐藏窗口下的推送卡片测试：440x220 布局、“查看详情”按钮、AI 标识。

约定（与 test_ui_poll_recovery_tk 相同）：
- SentinelApp.__new__ + fake 依赖 + 真实隐藏 tk.Tk；不连数据库、不访问网络、
  不打开真实浏览器（webbrowser / messagebox 一律 mock）。
- 测试自行退出 mainloop / 直接操作 widget，绝不结束本测试进程。
"""
from __future__ import annotations

import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest import mock

from news_sentinel.models import Alert
from news_sentinel.summarization import (SUMMARY_BADGE_GENERATED,
                                         SUMMARY_BADGE_NO_KEY,
                                         SUMMARY_BADGE_UNAVAILABLE,
                                         SUMMARY_STATUS_FALLBACK,
                                         SUMMARY_STATUS_GENERATED)
from news_sentinel.ui import SentinelApp
from tests.helpers import make_settings

DETAIL_URL = "https://news.test/report"


def make_alert(**kw) -> Alert:
    base = dict(event_id="ev-card", title="6.5级地震袭击测试城 救援已展开",
                summary="测试城发生6.5级地震，多家独立来源报道建筑受损，救援队伍已抵达现场。",
                domain="general", status="verified", origin_count=3,
                origin_names=["Wire"], reason_key="first", reason_text="首次达到推送条件",
                streams=["general"], latest_at=1768500000.0, demo=True,
                detail_url=DETAIL_URL)
    base.update(kw)
    return Alert(**base)


def _all_widgets(w):
    for child in w.winfo_children():
        yield child
        yield from _all_widgets(child)


class CardTkTests(unittest.TestCase):
    def setUp(self):
        if tk is None:
            self.skipTest("tkinter 不可用")
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.app = SentinelApp.__new__(SentinelApp)
        self.app.root = self.root
        self.app.settings = make_settings()
        self.app.card = None
        self.app.card_hide_job = None
        self.app.history_win = None
        self.app.settings_win = None
        self.app.wizard_win = None
        self.app.submit_win = None
        self.app.tray = None
        # 个性化依赖 stub：卡片展示只读反馈状态与标签展示名。
        self.app.store = SimpleNamespace(
            get_feedback=lambda event_id: None,
            set_feedback=lambda *a, **k: None,
            set_event_muted=lambda *a, **k: None,
            add_timeline=lambda *a, **k: None,
        )
        self.app.tag_registry = SimpleNamespace(displays=lambda ids: [])

    # ---- 工具 ----
    def _show(self, alert: Alert, configured: bool = True):
        self.app.summarizer = SimpleNamespace(is_configured=lambda: configured)
        self.app.show_card(alert)
        self.assertIsNotNone(self.app.card)
        return self.app.card

    def _buttons(self, win):
        return [w for w in _all_widgets(win) if isinstance(w, tk.Button)]

    def _button_by_text(self, win, text):
        for w in self._buttons(win):
            if w.cget("text") == text:
                return w
        return None

    def _label_texts(self, win):
        return [str(w.cget("text")) for w in _all_widgets(win)
                if isinstance(w, tk.Label)]

    # ---- 布局与按钮 ----
    def test_card_layout_440x220_with_all_buttons(self):
        win = self._show(make_alert())
        self.root.update()  # 隐藏窗口需处理一次布局事件后 geometry 才生效
        self.assertTrue(win.geometry().startswith("440x220"),
                        f"卡片应为约 440x220，实际 {win.geometry()}")
        texts = [b.cget("text") for b in self._buttons(win)]
        for expected in ("♡ 喜欢", "不感兴趣", "查看详情", "历史", "暂停", "关闭"):
            self.assertIn(expected, texts, f"按钮区应包含 {expected}")
        detail = self._button_by_text(win, "查看详情")
        self.assertEqual(str(detail.cget("state")), "normal")
        # 标题/概述/来源信息文本均在卡片上
        joined = "\n".join(self._label_texts(win))
        self.assertIn("6.5级地震袭击测试城", joined)
        self.assertIn("测试城发生6.5级地震", joined)
        self.assertIn("独立来源 3", joined)

    def test_title_and_summary_truncated_to_card_limits(self):
        long_title = "标" * 60
        long_summary = "述" * 200
        win = self._show(make_alert(title=long_title, summary=long_summary))
        self.root.update()
        texts = self._label_texts(win)
        self.assertIn("标" * 42, texts, "标题最多显示 42 字符")
        self.assertIn("述" * 130, texts, "概述最多显示 130 字符")
        self.assertFalse(any(len(t) > 130 for t in texts))

    # ---- 查看详情 ----
    def test_detail_button_opens_browser_with_https_url(self):
        win = self._show(make_alert())
        detail = self._button_by_text(win, "查看详情")
        with mock.patch("news_sentinel.ui.webbrowser.open") as wb:
            detail.invoke()
        wb.assert_called_once_with(DETAIL_URL)
        # 点击查看详情不得隐式关闭卡片
        self.assertIsNotNone(self.app.card, "点击查看详情后卡片必须仍然存在")
        self.assertTrue(self.app.card.winfo_exists())

    def test_detail_button_disabled_without_link(self):
        win = self._show(make_alert(detail_url=""))
        detail = self._button_by_text(win, "查看详情")
        self.assertEqual(str(detail.cget("state")), "disabled",
                         "无链接时按钮必须禁用，不能静默无反应")
        with mock.patch("news_sentinel.ui.webbrowser.open") as wb:
            detail.invoke()  # Tk 对禁用按钮不执行命令
        wb.assert_not_called()

    def test_open_alert_details_rejects_non_http_and_hints(self):
        self.app.card = None
        alert = make_alert(detail_url="javascript:alert(1)")
        with mock.patch("news_sentinel.ui.webbrowser.open") as wb, \
                mock.patch("news_sentinel.ui.messagebox.showinfo") as info:
            self.app.open_alert_details(alert)
        wb.assert_not_called()
        info.assert_called_once()
        self.assertIn("暂无可用报道链接", str(info.call_args))
        self.assertIn("暂无可用报道链接", info.call_args[0][1])

    def test_open_alert_details_file_scheme_rejected(self):
        self.app.card = None
        alert = make_alert(detail_url="file:///C:/evil.html")
        with mock.patch("news_sentinel.ui.webbrowser.open") as wb, \
                mock.patch("news_sentinel.ui.messagebox.showinfo"):
            self.app.open_alert_details(alert)
        wb.assert_not_called()

    def test_open_alert_details_browser_failure_gives_hint(self):
        self.app.card = None
        alert = make_alert()
        with mock.patch("news_sentinel.ui.webbrowser.open",
                        side_effect=RuntimeError("no browser")), \
                mock.patch("news_sentinel.ui.messagebox.showinfo") as info:
            self.app.open_alert_details(alert)
        info.assert_called_once()
        self.assertIn("无法打开", info.call_args[0][1])

    def test_open_alert_details_whitespace_url_still_works(self):
        self.app.card = None
        alert = make_alert(detail_url="  https://news.test/report  ")
        with mock.patch("news_sentinel.ui.webbrowser.open") as wb, \
                mock.patch("news_sentinel.ui.messagebox.showinfo") as info:
            self.app.open_alert_details(alert)
        wb.assert_called_once_with("https://news.test/report")
        info.assert_not_called()

    # ---- AI 标识 ----
    def test_generated_badge_shown(self):
        win = self._show(make_alert(summary_status=SUMMARY_STATUS_GENERATED))
        self.assertIn(SUMMARY_BADGE_GENERATED, self._label_texts(win))

    def test_fallback_badge_reflects_key_configuration(self):
        win = self._show(make_alert(summary_status=SUMMARY_STATUS_FALLBACK),
                         configured=False)
        self.assertIn(SUMMARY_BADGE_NO_KEY, self._label_texts(win))
        win2 = self._show(make_alert(summary_status=SUMMARY_STATUS_FALLBACK),
                          configured=True)
        self.assertIn(SUMMARY_BADGE_UNAVAILABLE, self._label_texts(win2))

    def test_fallback_card_shows_original_summary_content(self):
        win = self._show(make_alert(summary_status=SUMMARY_STATUS_FALLBACK,
                                    translation_status="translated"))
        joined = "\n".join(self._label_texts(win))
        self.assertIn("测试城发生6.5级地震", joined, "降级卡片仍显示展示摘要，不丢提醒")


if __name__ == "__main__":
    unittest.main()
