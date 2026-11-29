"""真实 Tk 下历史主窗口回归测试（root 隐藏，模拟托盘常驻）：

- HistoryWindow 自身可见（state=normal、viewable=1、680x480）；
- “提交漏推新闻”按钮 invoke() 走真实回调（app.open_submit_news）打开
  SubmitWindow，且该窗口在隐藏 root 下可见、控件齐全；
- “兴趣设置”按钮存在并指向可用向导（SetupWizard 可见、进入第二步可用）；
- 已移除固定“领域”筛选：无“领域”控件与 domain_var，不同 domain 的事件
  全部显示；状态筛选仍然有效。
- 视图筛选：顶部“视图”与“状态”两个下拉框均绑定 <<ComboboxSelected>> 到
  refresh；默认“全部事件”保持原有行为（三种 domain 全部显示）；“已推送”
  严格按 alerted=True 过滤且按 last_alert_at 倒序（空时间戳排最后），
  “未推送候选”按 alerted=False 过滤；两种筛选可叠加。
- “查看详情”（v1.0.0 起统一文案）：选中事件后按钮按 Pipeline._pick_detail_url +
  is_openable_news_url 启用；点击按钮或双击列表行都只调用
  news_sentinel.ui.webbrowser.open 一次且 URL 与 _pick_detail_url 返回值
  一致，不经过编号弹窗（_ask_number）；无选中/无有效链接时按钮禁用，
  双击无链接行提示“暂无可用报道链接”且不打开浏览器；刷新清空失效选择。
- 双击列表行：先选中并加载该事件，再走与按钮同一个 _open_detail_url；
  已推送 / 全部事件 / 未推送候选三种视图下均可使用。
- 窗口标题带版本号：热点哨兵 v1.0.3｜历史事件；“查看详情”按钮旁有
  操作提示文案。
- 详情字段：推送状态、最近推送时间（无则“时间未知”）、最近推送通道
  （models.STREAM_LABELS 转换，无则“未记录”）；状态时间线（含 alert 记录）
  仍完整显示。

约定（与 test_ui_theme_tk 相同）：SentinelApp.__new__ + fake 依赖 + 真实
隐藏 tk.Tk + 真实 :memory: SQLite；不弹真实对话框、不访问网络、不打开
真实浏览器；测试结束销毁全部窗口。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import tkinter as tk
    from tkinter import ttk
except ImportError:  # pragma: no cover
    tk = None

from news_sentinel import models as m
from news_sentinel import ui as ui_mod
from news_sentinel.models import Article, EventState
from news_sentinel.pipeline import Pipeline
from news_sentinel.storage import SettingsStore, Store
from news_sentinel.ui import SentinelApp, _set_palette_globals
from news_sentinel.version import __version__ as APP_VERSION
from tests.helpers import make_settings


def _all_widgets(w):
    for child in w.winfo_children():
        yield child
        yield from _all_widgets(child)


def _current_palette():
    return {"main": ui_mod.BG_MAIN, "panel": ui_mod.BG_DEEP,
            "foreground": ui_mod.FG_MAIN, "muted": ui_mod.FG_MUTED,
            "badge": ui_mod.FG_BADGE, "active": ui_mod.BTN_ACTIVE}


class HistoryWindowTkTests(unittest.TestCase):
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
        self.app = SentinelApp.__new__(SentinelApp)
        self.app.root = self.root
        self.app.settings = make_settings()
        self.app.settings_store = SettingsStore(Path(tmp.name) / "settings.json")
        self.app.history_win = None
        self.app.submit_win = None
        self.app.wizard_win = None
        self.app.settings_win = None
        self.app.tray = None
        self.app.tab = None
        self.app._closing = False
        self.app._palette = None
        self.app._apply_saved_theme()
        # 真实事件库：不同 domain 与 status 的事件各一条（验证仅状态筛选生效）。
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        for event_id, domain, status in (("ev-ai", "ai", "verified"),
                                         ("ev-gen", "general", "pending"),
                                         ("ev-mil", "military", "disputed")):
            self.store.upsert_event(EventState(event_id=event_id, title=f"事件{event_id}",
                                               domain=domain, status=status))
        self.app.store = self.store
        self.app.registry = SimpleNamespace(feed_sources=lambda: [],
                                            get=lambda source_id: None,
                                            all_sources=lambda: [])
        self.app.pipeline = SimpleNamespace(compute_origins=lambda articles: [])
        self.app.tag_registry = SimpleNamespace(refresh=lambda: None,
                                                displays=lambda ids: [],
                                                register=lambda raw, origin="user": raw,
                                                display=lambda cid: cid)
        self.app.prefs = SimpleNamespace(profile=lambda: SimpleNamespace(seed_tags=[]))
        self.app.model_client = SimpleNamespace(update_config=lambda cfg: None)
        self.app.summarizer = SimpleNamespace(is_configured=lambda: True, api_key="")
        self.win = ui_mod.HistoryWindow(self.app)
        self.app.history_win = self.win
        self.addCleanup(self._cleanup_windows)

    def _cleanup_windows(self):
        # 各窗口包装类仅部分转发 destroy（SubmitWindow 无该包装），统一销毁内部 Toplevel
        for attr in ("submit_win", "wizard_win", "history_win"):
            wrapper = getattr(self.app, attr, None)
            if wrapper is None:
                continue
            inner = getattr(wrapper, "win", wrapper)
            try:
                inner.destroy()
            except tk.TclError:
                pass

    def _buttons(self):
        return {str(w.cget("text")): w for w in _all_widgets(self.win.win)
                if isinstance(w, tk.Button)}

    def _labels_text(self, win=None):
        target = win.win if win is not None else self.win.win
        return [str(w.cget("text")) for w in _all_widgets(target)
                if isinstance(w, (tk.Label, tk.Button))]

    def _comboboxes(self):
        return [w for w in _all_widgets(self.win.win) if isinstance(w, ttk.Combobox)]

    def _detail_text(self):
        return self.win.detail.get("1.0", "end")

    def _select_row(self, index: int):
        """模拟用户在列表中选中一行：真实 selection + 真实回调路径。"""
        self.win.listbox.selection_clear(0, "end")
        self.win.listbox.selection_set(index)
        self.win._on_select()

    def _select_event(self, event_id: str):
        index = self.win._event_ids.index(event_id)
        self._select_row(index)

    def _add_alerted_events(self):
        """补充已推送（alerted=True）与不同 last_alert_at 的测试事件。"""
        self.store.upsert_event(EventState(
            event_id="ev-old", title="事件ev-old", domain="ai", status="verified",
            alerted=True, last_alert_at=1700.0, last_alert_reason="threshold_met",
            last_streams=["general"]))
        self.store.upsert_event(EventState(
            event_id="ev-new", title="事件ev-new", domain="general", status="pending",
            alerted=True, last_alert_at=1800.0, last_alert_reason="threshold_met",
            last_streams=["major", "interest"]))
        # 已推送但时间戳缺失（防御排序与展示的“时间未知/排最后”分支）。
        self.store.upsert_event(EventState(
            event_id="ev-nopush", title="事件ev-nopush", domain="military",
            status="verified", alerted=True, last_alert_at=None, last_streams=[]))

    def _attach_articles(self, event_id: str, articles):
        """真实 Article 持久化（insert + attach_event），事件经 load_events 带回文章。"""
        for a in articles:
            self.assertTrue(self.store.insert_article(a))
            self.store.attach_event(a.article_id, event_id)

    # ---- 窗口可见性（任务一） ----
    def test_history_window_visible_with_hidden_root(self):
        self.root.update_idletasks()
        self.root.update()
        self.assertEqual(self.win.win.state(), "normal")
        self.assertEqual(self.win.win.winfo_viewable(), 1)
        self.assertTrue(self.win.win.geometry().startswith("680x480"))

    def test_submit_button_real_callback_opens_visible_submit_window(self):
        button = self._buttons()["提交漏推新闻"]
        button.invoke()  # 真实回调路径：app.open_submit_news
        self.root.update_idletasks()
        self.root.update()
        submit = self.app.submit_win
        self.assertIsNotNone(submit)
        self.assertTrue(submit.winfo_exists())
        self.assertEqual(submit.win.state(), "normal",
                         "从历史窗口提交按钮打开的窗口不得随隐藏 root 隐藏")
        self.assertEqual(submit.win.winfo_viewable(), 1)
        self.assertTrue(submit.win.geometry().startswith("540x440"))
        entries = [w for w in _all_widgets(submit.win) if isinstance(w, tk.Entry)]
        buttons = [str(w.cget("text")) for w in _all_widgets(submit.win)
                   if isinstance(w, tk.Button)]
        self.assertGreaterEqual(len(entries), 2)
        self.assertIn("提交", buttons)
        submit.win.destroy()

    def test_interest_settings_button_opens_usable_wizard(self):
        button = self._buttons()["兴趣设置"]
        self.assertIsNotNone(button, "历史窗口应有“兴趣设置”按钮")
        button.invoke()  # app.open_setup_wizard
        self.root.update_idletasks()
        self.root.update()
        wizard = self.app.wizard_win
        self.assertIsNotNone(wizard)
        self.assertTrue(wizard.winfo_exists())
        self.assertEqual(wizard.win.state(), "normal")
        self.assertEqual(wizard.win.winfo_viewable(), 1)
        self.assertTrue(wizard.win.geometry().startswith("560x540"))
        self.assertIn("第一步：配置并选择可用模型", self._labels_text(wizard))
        # 第二步可用（种子标签输入 + AI 扩充按钮），确认向导功能未被破坏
        self.app._rebuild_model_services = mock.Mock()
        wizard._to_step2()
        self.root.update_idletasks()
        texts = self._labels_text(wizard)
        self.assertIn("第二步：填写明确兴趣标签，并确认 AI 扩充兴趣域", texts)
        wizard.win.destroy()

    # ---- 任务四：固定“领域”筛选已移除；视图/状态下拉框并存 ----
    def test_domain_filter_removed_but_status_filter_kept(self):
        texts = self._labels_text()
        self.assertNotIn("领域", texts, "主界面不得再有“领域”筛选控件")
        self.assertFalse(hasattr(self.win, "domain_var"))
        self.assertFalse(hasattr(self.win, "domain_values"))
        combos = self._comboboxes()
        self.assertEqual(len(combos), 2, "顶部应为视图 + 状态两个下拉框")
        by_values = {tuple(str(v) for v in c["values"]): c for c in combos}
        self.assertIn(tuple(ui_mod.VIEW_VALUES), by_values,
                      "应有“视图”下拉框（全部事件/已推送/未推送候选）")
        self.assertIn(("全部", "待核验", "已核验", "存在争议", "已更正"), by_values,
                      "状态下拉框的取值不得改变")
        view_box = by_values[tuple(ui_mod.VIEW_VALUES)]
        self.assertEqual(str(view_box.cget("state")), "readonly")
        self.assertEqual(self.win.view_var.get(), ui_mod.VIEW_ALL,
                         "默认视图必须仍是“全部事件”")
        status_box = by_values[("全部", "待核验", "已核验", "存在争议", "已更正")]
        self.assertEqual(str(status_box.cget("state")), "readonly")
        self.assertEqual(self.win.status_var.get(), "全部")
        buttons = self._buttons()
        for expected in ("刷新", "设置", "兴趣设置", "提交漏推新闻", "清除历史",
                         "查看详情", "打开选中来源链接"):
            self.assertIn(expected, buttons)
        self.assertNotIn("查看新闻详情", buttons, "按钮文案已统一为“查看详情”")

    def test_events_of_all_domains_listed_without_domain_filter(self):
        self.root.update_idletasks()
        self.root.update()
        items = self.win.listbox.get(0, "end")
        self.assertEqual(len(items), 3, "不同 domain 的事件必须全部显示")
        joined = "\n".join(items)
        for event_id in ("ev-ai", "ev-gen", "ev-mil"):
            self.assertIn(f"事件{event_id}", joined)

    def test_status_filter_still_effective(self):
        self.root.update_idletasks()
        self.win.status_var.set("已核验")
        self.win.refresh()
        items = self.win.listbox.get(0, "end")
        self.assertEqual(len(items), 1)
        self.assertIn("事件ev-ai", items[0])
        self.win.status_var.set("存在争议")
        self.win.refresh()
        items = self.win.listbox.get(0, "end")
        self.assertEqual(len(items), 1)
        self.assertIn("事件ev-mil", items[0])
        self.win.status_var.set("全部")
        self.win.refresh()
        self.assertEqual(len(self.win.listbox.get(0, "end")), 3)

    # ---- 视图筛选：三种视图、倒序、与状态叠加 ----
    def test_both_comboboxes_bound_to_refresh(self):
        self._add_alerted_events()
        combos = self._comboboxes()
        by_values = {tuple(str(v) for v in c["values"]): c for c in combos}
        view_box = by_values[tuple(ui_mod.VIEW_VALUES)]
        status_box = by_values[("全部", "待核验", "已核验", "存在争议", "已更正")]
        # 视图下拉框：真实 <<ComboboxSelected>> 虚拟事件触发 refresh。
        self.win.view_var.set(ui_mod.VIEW_ALERTED)
        view_box.event_generate("<<ComboboxSelected>>")
        self.root.update_idletasks()
        self.root.update()
        items = self.win.listbox.get(0, "end")
        self.assertEqual(len(items), 3, "视图切换必须立即刷新列表")
        self.assertIn("事件ev-new", "\n".join(items))
        # 状态下拉框：同样的真实绑定路径。
        self.win.status_var.set("待核验")
        status_box.event_generate("<<ComboboxSelected>>")
        self.root.update_idletasks()
        self.root.update()
        items = self.win.listbox.get(0, "end")
        self.assertEqual(len(items), 1)
        self.assertIn("事件ev-new", items[0])
        self.assertNotIn("事件ev-old", items[0])

    def test_alerted_view_filters_and_sorts_by_last_alert_at(self):
        self._add_alerted_events()
        self.win.view_var.set(ui_mod.VIEW_ALERTED)
        self.win.refresh()
        items = self.win.listbox.get(0, "end")
        self.assertEqual(len(items), 3, "已推送视图只显示 alerted=True 的事件")
        titles = "\n".join(items)
        for event_id in ("ev-new", "ev-old", "ev-nopush"):
            self.assertIn(f"事件{event_id}", titles)
        for event_id in ("ev-ai", "ev-gen", "ev-mil"):
            self.assertNotIn(f"事件{event_id}", titles)
        # 倒序：最近推送在前，无时间戳的排最后。
        self.assertIn("事件ev-new", items[0])
        self.assertIn("事件ev-old", items[1])
        self.assertIn("事件ev-nopush", items[2])
        # 列表项带可读的最近推送时间（无时间戳的显示未知）。
        self.assertIn(m.format_local_time(1800.0), items[0])
        self.assertIn(m.format_local_time(1700.0), items[1])
        self.assertIn("推送时间未知", items[2])

    def test_candidate_view_filters_unalerted_events(self):
        self._add_alerted_events()
        self.win.view_var.set(ui_mod.VIEW_CANDIDATE)
        self.win.refresh()
        items = self.win.listbox.get(0, "end")
        self.assertEqual(len(items), 3, "未推送候选视图只显示 alerted=False 的事件")
        titles = "\n".join(items)
        for event_id in ("ev-ai", "ev-gen", "ev-mil"):
            self.assertIn(f"事件{event_id}", titles)
        for event_id in ("ev-new", "ev-old", "ev-nopush"):
            self.assertNotIn(f"事件{event_id}", titles)

    # ---- v1.0.2：排队事件（alert_pending）只留在全部事件 ----
    def _add_pending_event(self):
        """补充一条通过评审、等待弹窗展示的排队事件，及一条已展示过但有更新排队的事件。"""
        self.store.upsert_event(EventState(
            event_id="ev-queued", title="事件ev-queued", domain="ai", status="verified",
            alert_pending=True))
        self.store.upsert_event(EventState(
            event_id="ev-updated", title="事件ev-updated", domain="general", status="pending",
            alerted=True, last_alert_at=1900.0, last_alert_reason="first",
            last_streams=["general"], alert_pending=True))

    def test_pending_event_only_in_all_view_with_mark(self):
        self._add_alerted_events()
        self._add_pending_event()
        self.win.view_var.set(ui_mod.VIEW_ALL)
        self.win.refresh()
        items = self.win.listbox.get(0, "end")
        self.assertEqual(len(items), 8, "全部事件视图必须包含排队事件")
        joined = "\n".join(items)
        self.assertIn("事件ev-queued", joined)
        # 排队事件在全部事件列表带“待弹出”标识（不影响选择/详情功能）。
        queued_row = next(item for item in items if "事件ev-queued" in item)
        self.assertIn("待弹出", queued_row)
        self.win.view_var.set(ui_mod.VIEW_ALERTED)
        self.win.refresh()
        alerted_items = self.win.listbox.get(0, "end")
        self.assertNotIn("事件ev-queued", "\n".join(alerted_items),
                         "排队（从未展示）事件不得进入已推送视图")
        self.assertIn("事件ev-updated", "\n".join(alerted_items),
                      "已展示过且有更新排队的事件仍属已推送")
        updated_row = next(item for item in alerted_items if "事件ev-updated" in item)
        self.assertIn(m.format_local_time(1900.0), updated_row,
                      "更新排队期间保留旧的 last_alert_at")
        self.win.view_var.set(ui_mod.VIEW_CANDIDATE)
        self.win.refresh()
        candidate_titles = "\n".join(self.win.listbox.get(0, "end"))
        self.assertNotIn("事件ev-queued", candidate_titles,
                         "排队事件不得进入未推送候选视图")
        self.assertNotIn("事件ev-updated", candidate_titles,
                         "已展示过的事件（即使更新排队）不得进入候选视图")

    def test_detail_shows_waiting_for_popup_for_pending_event(self):
        self._add_alerted_events()
        self._add_pending_event()
        self.win.refresh()
        self._select_event("ev-queued")
        text = self._detail_text()
        self.assertIn("推送状态：等待弹窗展示", text,
                      "排队且从未展示的事件必须显示“等待弹窗展示”")
        self.assertNotIn("推送状态：未推送（候选）", text)
        self.assertNotIn("推送状态：已推送", text)
        self._select_event("ev-updated")
        self.assertIn("推送状态：已推送", self._detail_text(),
                      "已展示过且有更新排队的事件详情仍显示已推送")

    def test_default_view_keeps_all_events(self):
        self._add_alerted_events()
        self.assertEqual(self.win.view_var.get(), ui_mod.VIEW_ALL)
        self.win.refresh()
        self.assertEqual(len(self.win.listbox.get(0, "end")), 6,
                         "全部事件视图不得因 alerted 状态过滤任何事件")

    def test_view_and_status_filters_combine(self):
        self._add_alerted_events()
        self.win.view_var.set(ui_mod.VIEW_ALERTED)
        self.win.status_var.set("已核验")
        self.win.refresh()
        items = self.win.listbox.get(0, "end")
        self.assertEqual(len(items), 2)
        self.assertIn("事件ev-old", items[0])
        self.assertIn("事件ev-nopush", items[1])
        self.win.view_var.set(ui_mod.VIEW_CANDIDATE)
        self.win.refresh()
        items = self.win.listbox.get(0, "end")
        self.assertEqual(len(items), 1, "候选视图 × 已核验状态应为空组合")
        self.win.status_var.set("待核验")
        self.win.refresh()
        items = self.win.listbox.get(0, "end")
        self.assertEqual(len(items), 1)
        self.assertIn("事件ev-gen", items[0])

    # ---- 详情字段：推送状态 / 最近推送时间 / 最近推送通道 / 时间线 ----
    def test_detail_shows_push_fields_for_alerted_event(self):
        self._add_alerted_events()
        self.store.add_timeline("ev-new", 1800.0, "alert",
                                "提醒：达到推送门槛｜通道：重大(I)、兴趣(R)")
        self.win.refresh()
        self._select_event("ev-new")
        text = self._detail_text()
        self.assertIn("推送状态：已推送", text)
        self.assertIn(f"最近推送时间：{m.format_local_time(1800.0)}", text)
        self.assertIn("最近推送通道：重大(I)、兴趣(R)", text)
        # 状态时间线仍保留，可回看每次 alert 记录。
        self.assertIn("状态时间线：", text)
        self.assertIn("提醒：达到推送门槛｜通道：重大(I)、兴趣(R)", text)

    def test_detail_push_fields_for_unalerted_and_missing_timestamp(self):
        self._add_alerted_events()
        self.win.refresh()
        self._select_event("ev-gen")
        text = self._detail_text()
        self.assertIn("推送状态：未推送（候选）", text)
        self.assertIn("最近推送时间：时间未知", text)
        self.assertIn("最近推送通道：未记录", text)
        # alerted=True 但时间戳缺失：仍算已推送，时间/通道按缺失降级显示。
        self._select_event("ev-nopush")
        text = self._detail_text()
        self.assertIn("推送状态：已推送", text)
        self.assertIn("最近推送时间：时间未知", text)
        self.assertIn("最近推送通道：未记录", text)

    # ---- “查看详情”：真实链接、真实回调、离线 mock 浏览器 ----
    def test_open_news_detail_uses_pick_detail_url_without_number_dialog(self):
        older = Article(article_id="ar-ai-old", source_id="s_wire",
                        url="http://example.com/news-old", title="Old report",
                        summary="old summary", published_at=1_700_000.0,
                        fetched_at=1_700_000.0, origin_id="org-wire",
                        origin_name="Test Wire Agency（S）", origin_grade="S",
                        origin_local=False)
        newer = Article(article_id="ar-ai-new", source_id="media_one",
                        url="https://example.com/news-new", title="New report",
                        summary="new summary", published_at=1_700_100.0,
                        fetched_at=1_700_100.0, origin_id="org-media-one",
                        origin_name="Test Media One（A）", origin_grade="A",
                        origin_local=False)
        self._attach_articles("ev-ai", [older, newer])
        self.win.refresh()
        self._select_event("ev-ai")
        expected_url = Pipeline._pick_detail_url(self.win._selected_event)
        self.assertEqual(expected_url, "https://example.com/news-new",
                         "必须取可靠来源中较新一篇（真实 Article 经 insert+attach 持久化）")
        button = self._buttons()["查看详情"]
        self.assertEqual(str(button.cget("state")), "normal")
        with mock.patch("news_sentinel.ui.webbrowser.open") as open_mock, \
                mock.patch("news_sentinel.ui._ask_number") as ask_mock:
            button.invoke()  # 真实 Tk 回调路径
            self.root.update_idletasks()
            self.root.update()
        self.assertEqual(ask_mock.call_count, 0, "不得弹出来源编号选择框")
        self.assertEqual(open_mock.call_count, 1)
        self.assertEqual(open_mock.call_args, mock.call(expected_url))

    def test_detail_button_disabled_without_selection_or_valid_link(self):
        button = self._buttons()["查看详情"]
        self.assertEqual(str(button.cget("state")), "disabled", "无选中时必须禁用")
        # 无选中直接调用回调：不打开浏览器、给出“暂无可用报道链接”提示、不崩溃。
        with mock.patch("news_sentinel.ui.webbrowser.open") as open_mock, \
                mock.patch("news_sentinel.ui.messagebox.showinfo") as info_mock:
            self.win._open_detail_url()
        self.assertEqual(open_mock.call_count, 0)
        info_mock.assert_called_once()
        self.assertIn("暂无可用报道链接", str(info_mock.call_args[0]))
        # 选中无文章事件：仍禁用。
        self._select_event("ev-gen")
        self.assertEqual(str(button.cget("state")), "disabled")
        # 只有非 http/https 链接：_pick_detail_url 拒绝，按钮禁用。
        bogus = Article(article_id="ar-file", source_id="s_wire",
                        url="file:///etc/passwd", title="Not a web report",
                        published_at=1_700_000.0, fetched_at=1_700_000.0,
                        origin_id="org-wire", origin_name="Test Wire（S）",
                        origin_grade="S", origin_local=False)
        self._attach_articles("ev-mil", [bogus])
        self.win.refresh()
        self._select_event("ev-mil")
        self.assertEqual(Pipeline._pick_detail_url(self.win._selected_event), "")
        self.assertEqual(str(button.cget("state")), "disabled")
        # 无有效链接时打开逻辑兜底：只提示，不打开浏览器、不伪造 URL。
        with mock.patch("news_sentinel.ui.webbrowser.open") as open_mock, \
                mock.patch("news_sentinel.ui.messagebox.showinfo") as info_mock:
            self.win._open_detail_url()
        self.assertEqual(open_mock.call_count, 0)
        info_mock.assert_called_once()
        self.assertIn("暂无可用报道链接", str(info_mock.call_args[0]))

    def test_refresh_clears_stale_selection_links_and_detail(self):
        older = Article(article_id="ar-ai-old", source_id="s_wire",
                        url="http://example.com/news-old", title="Old report",
                        published_at=1_700_000.0, fetched_at=1_700_000.0,
                        origin_id="org-wire", origin_name="Test Wire（S）",
                        origin_grade="S", origin_local=False)
        self._attach_articles("ev-ai", [older])
        self.win.refresh()
        self._select_event("ev-ai")
        self.assertEqual(str(self._buttons()["查看详情"].cget("state")), "normal")
        self.assertTrue(self.win._links)
        # 状态筛选仍包含 ev-ai，但刷新必须清空旧选择/链接/详情，
        # 避免按钮作用到看不见的事件上。
        self.win.status_var.set("已核验")
        self.win.refresh()
        self.assertEqual(self.win.listbox.curselection(), ())
        self.assertIsNone(self.win._selected_event)
        self.assertEqual(self.win._links, [])
        self.assertEqual(self._detail_text().strip(), "")
        self.assertEqual(str(self._buttons()["查看详情"].cget("state")), "disabled")
        with mock.patch("news_sentinel.ui.webbrowser.open") as open_mock, \
                mock.patch("news_sentinel.ui.messagebox.showinfo"):
            self.win._open_detail_url()
        self.assertEqual(open_mock.call_count, 0)

    def test_original_open_selected_link_flow_kept(self):
        button = self._buttons()["打开选中来源链接"]
        self.assertEqual(str(button.cget("state")), "normal",
                         "原“打开选中来源链接”按钮保留且始终可点击")
        older = Article(article_id="ar-ai-old", source_id="s_wire",
                        url="http://example.com/news-old", title="Old report",
                        published_at=1_700_000.0, fetched_at=1_700_000.0,
                        origin_id="org-wire", origin_name="Test Wire（S）",
                        origin_grade="S", origin_local=False)
        newer = Article(article_id="ar-ai-new", source_id="media_one",
                        url="https://example.com/news-new", title="New report",
                        published_at=1_700_100.0, fetched_at=1_700_100.0,
                        origin_id="org-media-one", origin_name="Test Media One（A）",
                        origin_grade="A", origin_local=False)
        self._attach_articles("ev-ai", [older, newer])
        self.win.refresh()
        self._select_event("ev-ai")
        # 多来源编号选择仍由 _ask_number 承担；确认点击该按钮走原路径。
        with mock.patch("news_sentinel.ui._ask_number", return_value=2) as ask_mock, \
                mock.patch("news_sentinel.ui.webbrowser.open") as open_mock:
            button.invoke()
        ask_mock.assert_called_once()
        open_mock.assert_called_once_with("https://example.com/news-new")

    # ---- v1.0.0：版本化标题、操作提示、列表双击直达详情 ----
    def test_title_shows_version_and_hint_label_near_button(self):
        self.assertEqual(self.win.win.title(),
                         f"热点哨兵 v{APP_VERSION}｜历史事件")
        self.assertIn("v1.0.3", self.win.win.title())
        texts = self._labels_text()
        self.assertIn("选中新闻后查看详情；双击列表可直接打开", texts,
                      "详情按钮旁必须有可发现入口的操作提示")
        self.assertIn("查看详情", self._buttons())

    def _double_click_row(self, index: int):
        """对列表第 index 行触发双击（真实行几何坐标）。

        Tk 的 event_generate 不允许合成 <Double-Button-1>（TclError: Double,
        Triple, or Quadruple modifier not allowed），因此按本文件既有约定
        （_on_select 同样直接调用）调用真实绑定的回调 _on_row_double_click，
        y 坐标取该行 bbox 的垂直中心。
        """
        self.root.update_idletasks()
        self.root.update()
        bbox = self.win.listbox.bbox(index)
        self.assertTrue(bbox, "目标行应可见")
        y = bbox[1] + bbox[3] // 2
        self.win._on_row_double_click(SimpleNamespace(y=y))
        self.root.update_idletasks()
        self.root.update()

    def _attach_two_articles(self, event_id: str):
        older = Article(article_id=f"ar-{event_id}-old", source_id="s_wire",
                        url=f"http://example.com/{event_id}-old", title="Old report",
                        published_at=1_700_000.0, fetched_at=1_700_000.0,
                        origin_id="org-wire", origin_name="Test Wire（S）",
                        origin_grade="S", origin_local=False)
        newer = Article(article_id=f"ar-{event_id}-new", source_id="media_one",
                        url=f"https://example.com/{event_id}-new", title="New report",
                        published_at=1_700_100.0, fetched_at=1_700_100.0,
                        origin_id="org-media-one", origin_name="Test Media One（A）",
                        origin_grade="A", origin_local=False)
        self._attach_articles(event_id, [older, newer])

    def test_double_click_opens_same_detail_url_as_button(self):
        self._attach_two_articles("ev-ai")
        self.win.refresh()
        index = self.win._event_ids.index("ev-ai")
        with mock.patch("news_sentinel.ui.webbrowser.open") as open_mock, \
                mock.patch("news_sentinel.ui._ask_number") as ask_mock:
            self._double_click_row(index)
        expected_url = Pipeline._pick_detail_url(self.win._selected_event)
        self.assertEqual(self.win._selected_event.event_id, "ev-ai",
                         "双击必须先选中并加载该事件")
        self.assertEqual(self.win.listbox.curselection(), (index,))
        self.assertEqual(str(self.win.detail_open_button.cget("state")), "normal")
        self.assertEqual(expected_url, "https://example.com/ev-ai-new")
        self.assertEqual(ask_mock.call_count, 0)
        self.assertEqual(open_mock.call_count, 1, "双击只调用一次 webbrowser.open")
        self.assertEqual(open_mock.call_args, mock.call(expected_url),
                         "双击与按钮必须走同一 _open_detail_url 选链逻辑")

    def test_double_click_reselects_when_another_row_selected(self):
        self._attach_two_articles("ev-ai")
        self.win.refresh()
        target = self.win._event_ids.index("ev-ai")
        self._select_event("ev-gen")  # 先选中另一行
        self.assertEqual(self.win._selected_event.event_id, "ev-gen")
        with mock.patch("news_sentinel.ui.webbrowser.open") as open_mock:
            self._double_click_row(target)
        self.assertEqual(self.win._selected_event.event_id, "ev-ai",
                         "双击目标行必须重新选中并加载该事件")
        self.assertEqual(open_mock.call_count, 1)
        self.assertEqual(open_mock.call_args,
                         mock.call("https://example.com/ev-ai-new"))

    def test_double_click_without_valid_link_prompts_and_never_opens_browser(self):
        # ev-gen 无任何文章：无有效链接；不得伪造 URL、不得无提示崩溃。
        self.win.refresh()
        index = self.win._event_ids.index("ev-gen")
        with mock.patch("news_sentinel.ui.webbrowser.open") as open_mock, \
                mock.patch("news_sentinel.ui.messagebox.showinfo") as info_mock:
            self._double_click_row(index)
        open_mock.assert_not_called()
        info_mock.assert_called_once()
        self.assertIn("暂无可用报道链接", str(info_mock.call_args[0]))
        self.assertEqual(str(self.win.detail_open_button.cget("state")), "disabled",
                         "按钮无链接时仍必须保持禁用")

    def test_detail_button_works_in_alerted_view(self):
        self._add_alerted_events()
        self._attach_two_articles("ev-old")
        self.win.view_var.set(ui_mod.VIEW_ALERTED)
        self.win.refresh()
        index = self.win._event_ids.index("ev-old")
        self.assertEqual(self.win.listbox.curselection(), ())
        self._select_row(index)
        self.assertEqual(self.win._selected_event.event_id, "ev-old")
        button = self._buttons()["查看详情"]
        self.assertEqual(str(button.cget("state")), "normal")
        expected_url = Pipeline._pick_detail_url(self.win._selected_event)
        self.assertEqual(expected_url, "https://example.com/ev-old-new")
        with mock.patch("news_sentinel.ui.webbrowser.open") as open_mock:
            button.invoke()
        self.assertEqual(open_mock.call_count, 1)
        self.assertEqual(open_mock.call_args, mock.call(expected_url))


if __name__ == "__main__":
    unittest.main()
