"""真实 Tk 下联网补缺提交窗口回归（离线；fake retriever / mock 推送与发现）：

- 窗口说明文案更新为“本地未命中时会尝试联网找回；找回后立即推送最佳匹配，
  并在后台尝试发现媒体订阅源”，分析中文案说明本地→联网（DeepSeek）流程；
- _done 区分四类结果：本地未采集（含联网不可用/无可靠匹配）、联网找回
  （待核验 + 真实媒体名 + 立即推送 + 后台发现）、重复恢复成功、重复仍未找回；
- 联网找回后调用 app.push_submission_match（复用现有检索推送）并启动
  app.start_source_discovery（后台发现，传 resolved_url/site_name/source_id）；
- 端到端：真实后台线程 + 临时文件库 + fake retriever → recovered_online、
  审计字段落库（前 10 列语义不变）、pending 事件、未分级动态来源持久化、
  检索推送与发现接线全部触发；SQLite 不跨线程（worker 私有 Store）；
- 后台发现完成回调 on_discovery_done：窗口存在时追加状态，窗口关闭后
  SentinelApp._on_source_discovery 不报错；
- 提交 worker 完成/失败回调统一经安全辅助 _after_ui 投递：窗口存活时仍
  实际调度 after(0, callback) 且只一次；窗口销毁（TclError）/主循环退出
  （RuntimeError）时安静丢弃回调，worker 线程不抛未捕获异常。

绝不访问网络、绝不弹真实对话框。
"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import tkinter as tk
except ImportError:  # pragma: no cover
    tk = None

from news_sentinel import ui as ui_mod
from news_sentinel.missed import STAGE_NOT_COLLECTED, STAGE_RECOVERED_ONLINE
from news_sentinel.preferences import PreferenceService, ProfileStore
from news_sentinel.sources import (DynamicSourceStore, SourceRegistry,
                                   default_registry_dict,
                                   web_source_id_for_url)
from news_sentinel.storage import SettingsStore, Store
from news_sentinel.ui import SentinelApp, _set_palette_globals
from tests.helpers import make_settings

RECOVER_URL = "https://news.example.com/a/1"
RECOVER_TITLE = "Exotic quantum radar field test completed"
RECOVER_SITE = "news.example.com"


def _current_palette():
    return {"main": ui_mod.BG_MAIN, "panel": ui_mod.BG_DEEP,
            "foreground": ui_mod.FG_MAIN, "muted": ui_mod.FG_MUTED,
            "badge": ui_mod.FG_BADGE, "active": ui_mod.BTN_ACTIVE}


def _all_widgets(w):
    for child in w.winfo_children():
        yield child
        yield from _all_widgets(child)


def _pump_until(root, predicate, timeout=15.0):
    """驱动 Tk 事件循环直至 predicate 成立或超时；返回是否成立。"""
    deadline = time.time() + timeout

    def check():
        if predicate() or time.time() > deadline:
            root.quit()
        else:
            root.after(50, check)

    root.after(50, check)
    root.mainloop()
    return bool(predicate())


def _watch_thread_errors(testcase, *thread_names):
    """记录指定名字的后台线程未捕获异常（经 threading.excepthook）。"""
    seen = []
    original_hook = threading.excepthook

    def hook(args):
        if args.thread is not None and args.thread.name in thread_names:
            seen.append(args)

    threading.excepthook = hook
    testcase.addCleanup(setattr, threading, "excepthook", original_hook)
    return seen


class _FakeRetriever:
    def __init__(self, available=True, fetch_result=None, search_results=None):
        self._available = available
        self._fetch_result = fetch_result
        self._search_results = search_results or []
        self.fetch_calls = []
        self.search_calls = []

    def unavailable_reason(self):
        return "" if self._available else "未配置模型 API key"

    def fetch(self, url):
        self.fetch_calls.append(url)
        return self._fetch_result

    def search(self, query):
        self.search_calls.append(query)
        return self._search_results


class _FakeTagger:
    def tag_texts(self, title, texts):
        return ["量子计算"]


class SubmitWindowOnlineTkTests(unittest.TestCase):
    """不等待真实后台线程，直接驱动 _done 分支与发现回调（确定性断言）。"""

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
        self.app.history_win = None
        self.app.submit_win = None
        self.app.wizard_win = None
        self.app.settings_win = None
        self.app.tray = None
        self.app.tab = None
        self.app._closing = False
        self.app._palette = None
        self.app._apply_saved_theme()
        # _push_match 在推送成功后读取事件标题；空列表 → 通用推送文案。
        self.app.store = SimpleNamespace(load_events=lambda: [])
        self.app.tag_registry = SimpleNamespace(displays=lambda ids: list(ids))
        self.app.profile_store = ProfileStore(self.tmp_path / "preferences.json")
        self.app.tagger = _FakeTagger()
        self.push_mock = mock.Mock(return_value=True)
        self.app.push_submission_match = self.push_mock
        self.discovery_mock = mock.Mock(return_value=(True, ""))
        self.app.start_source_discovery = self.discovery_mock

    def _open(self):
        self.app.open_submit_news()
        self.root.update_idletasks()
        self.root.update()
        return self.app.submit_win

    def _destroy(self, win):
        if win is not None:
            try:
                win.win.destroy()
            except tk.TclError:
                pass

    def _labels_text(self, win):
        return "\n".join(str(w.cget("text")) for w in _all_widgets(win.win)
                         if isinstance(w, (tk.Label, tk.Button)))

    def test_description_mentions_online_recovery_and_discovery(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        text = self._labels_text(win)
        self.assertIn("联网找回", text)
        self.assertIn("后台", text)
        self.assertIn("发现媒体订阅源", text)
        self.assertIn("推送最佳匹配", text)
        self.assertIn("较强正反馈", text)

    def test_submitting_hint_mentions_local_then_online_and_completes(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        win.title_var.set("完全不同的全新标题甲乙丙丁")
        win._submit()
        hint = win.result_var.get()
        self.assertTrue(win.submitting)
        self.assertIn("本地", hint)
        self.assertIn("联网", hint)
        self.assertIn("DeepSeek", hint)
        self.assertIn("绝不虚构", hint)
        # 等 worker 完成（无 URL/标题本地未命中、retriever 为 None 纯本地），
        # 避免悬空线程在窗口销毁后回调。
        self.assertTrue(
            _pump_until(self.root, lambda: not win.submitting),
            "本地纯提交应很快完成")
        self.assertNotIn("提交失败", win.result_var.get())
        self.assertNotIn("SQLite objects created in a thread",
                         win.result_var.get())

    def test_done_recovered_shows_pending_and_media_and_starts_discovery(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        result = {"submission_id": 1, "collected": True,
                  "stage": STAGE_RECOVERED_ONLINE,
                  "stage_label": "联网找回（待核验）",
                  "detail": "联网找回：原文来自「示例新闻网」",
                  "matched_event_id": "ev-new", "match_score": 1.0,
                  "tags": ["量子计算"], "boosted_tags": 1, "duplicate": False,
                  "match_kind": "online", "web_status": "recovered",
                  "resolved_url": RECOVER_URL, "resolved_title": RECOVER_TITLE,
                  "site_name": "示例新闻网", "source_id": "web_news.example.com",
                  "match_method": "direct_fetch"}
        win._done(True, "", result)
        text = win.result_var.get()
        self.push_mock.assert_called_once_with("ev-new", 1.0)
        self.discovery_mock.assert_called_once_with(
            RECOVER_URL, "示例新闻网", "web_news.example.com")
        self.assertIn("联网找回（待核验）", text)
        self.assertIn("示例新闻网", text, "必须显示真实媒体名称")
        self.assertIn("来源未分级", text)
        self.assertIn("标签正反馈：量子计算", text)
        self.assertIn("已推送最相似新闻", text)
        self.assertIn("媒体源发现已在后台进行", text)

    def test_done_no_reliable_match_states_clearly_and_keeps_submission(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        result = {"submission_id": 1, "collected": False,
                  "stage": STAGE_NOT_COLLECTED,
                  "stage_label": "未采集（可能在来源与 feed 范围之外）",
                  "detail": "联网补缺已执行，但未找到可靠匹配的真实网页；已保留本次提交。",
                  "matched_event_id": "", "match_score": 0.0, "tags": [],
                  "boosted_tags": 0, "duplicate": False, "match_kind": "local",
                  "web_status": "no_reliable_match", "web_reason": "候选均不可靠"}
        win._done(True, "", result)
        text = win.result_var.get()
        self.push_mock.assert_not_called()
        self.discovery_mock.assert_not_called()
        self.assertIn("联网", text)
        self.assertIn("已记录（环节", text)
        self.assertIn("未找到可靠匹配", text)
        self.assertIn("已保留本次提交", text)

    def test_done_unavailable_explains_local_only(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        result = {"submission_id": 1, "collected": False,
                  "stage": STAGE_NOT_COLLECTED,
                  "stage_label": "未采集（可能在来源与 feed 范围之外）",
                  "detail": "联网补缺不可用（未配置模型 API key）；已保留本次提交。",
                  "matched_event_id": "", "match_score": 0.0, "tags": [],
                  "boosted_tags": 0, "duplicate": False, "match_kind": "local",
                  "web_status": "unavailable", "web_reason": "未配置模型 API key"}
        win._done(True, "", result)
        text = win.result_var.get()
        self.assertIn("联网补缺不可用", text)
        self.assertIn("未配置模型 API key", text)

    def test_done_duplicate_recovery_shows_online_result(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        result = {"submission_id": 7, "collected": True,
                  "stage": STAGE_RECOVERED_ONLINE,
                  "stage_label": "联网找回（待核验）", "detail": "联网找回",
                  "matched_event_id": "ev-new", "match_score": None,
                  "tags": [], "boosted_tags": 0, "duplicate": True,
                  "match_kind": "online", "web_status": "recovered",
                  "resolved_url": RECOVER_URL, "resolved_title": RECOVER_TITLE,
                  "site_name": "示例新闻网", "source_id": "web_news.example.com",
                  "match_method": "direct_fetch"}
        win._done(True, "", result)
        text = win.result_var.get()
        self.push_mock.assert_called_once_with("ev-new", None)
        self.assertIn("联网找回（待核验）", text)
        self.assertIn("已推送最相似新闻", text)
        self.assertNotIn("未重复加权", text, "恢复成功按找回结果展示")

    def test_done_duplicate_still_failed_reports_retry_state(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        result = {"submission_id": 7, "collected": False,
                  "stage": STAGE_NOT_COLLECTED,
                  "stage_label": "未采集（可能在来源与 feed 范围之外）",
                  "detail": "旧明细", "matched_event_id": "", "match_score": None,
                  "tags": [], "boosted_tags": 0, "duplicate": True,
                  "match_kind": "duplicate", "web_status": "failed",
                  "web_reason": "联网搜索失败：超时"}
        win._done(True, "", result)
        text = win.result_var.get()
        self.push_mock.assert_not_called()
        self.assertIn("重复提交，未重复加权", text)
        self.assertIn("仍未找回", text)
        self.assertIn("联网搜索失败：超时", text)

    def test_discovery_unstarted_reason_shown(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        self.app.start_source_discovery = mock.Mock(
            return_value=(False, "同源发现任务已在进行中"))
        result = {"submission_id": 1, "collected": True,
                  "stage": STAGE_RECOVERED_ONLINE,
                  "stage_label": "联网找回（待核验）", "detail": "",
                  "matched_event_id": "ev-new", "match_score": None,
                  "tags": [], "boosted_tags": 0, "duplicate": False,
                  "match_kind": "online", "web_status": "recovered",
                  "resolved_url": RECOVER_URL, "site_name": "示例新闻网",
                  "source_id": "web_news.example.com", "match_method": "direct_fetch"}
        win._done(True, "", result)
        text = win.result_var.get()
        self.assertIn("媒体源发现未启动", text)
        self.assertIn("同源发现任务已在进行中", text)

    def test_on_discovery_done_appends_status(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        win.result_var.set("已有结果")
        ok_result = SimpleNamespace(ok=True,
                                    feed_url="https://example.com/rss", reason="")
        win.on_discovery_done(ok_result)
        self.assertIn("订阅源已接入", win.result_var.get())
        self.assertIn("https://example.com/rss", win.result_var.get())
        self.assertIn("已有结果", win.result_var.get(), "追加而非覆盖")
        fail_result = SimpleNamespace(ok=False, feed_url="", reason="站点无公开 feed")
        win.on_discovery_done(fail_result)
        self.assertIn("暂未找到可用订阅源", win.result_var.get())
        self.assertIn("站点无公开 feed", win.result_var.get())

    def test_discovery_callback_safe_after_window_closed(self):
        win = self._open()
        win._close()  # app.submit_win 复位且窗口销毁
        result = SimpleNamespace(ok=False, feed_url="", reason="x")
        try:
            self.app._on_source_discovery(result)
        except Exception as exc:  # noqa: BLE001
            self.fail(f"窗口关闭后回调不得报错: {exc!r}")

    # ---- 安全 UI 调度（_after_ui 生命周期回归，离线） ----
    def test_after_ui_swallows_lifecycle_errors_without_raising(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        executed = []
        for broken in (tk.TclError("invalid command name .!toplevel"),
                       RuntimeError("main thread is not in main loop")):
            with mock.patch.object(win.win, "after",
                                   side_effect=broken) as after_mock:
                win._after_ui(lambda: executed.append(1))  # 不得向外抛异常
            after_mock.assert_called_once()
        self.assertEqual(executed, [], "窗口失效时回调应被安静丢弃，不得执行")

    def test_after_ui_schedules_live_callback_exactly_once(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        executed = []
        callback = lambda: executed.append(1)
        with mock.patch.object(win.win, "after", wraps=win.win.after) as after_mock:
            win._after_ui(callback)
            self.assertEqual(after_mock.call_count, 1)
            self.assertEqual(after_mock.call_args[0], (0, callback),
                             "窗口存活时仍必须实际调度 after(0, callback)")
            self.assertTrue(_pump_until(self.root, lambda: bool(executed)),
                            "调度后的回调应在主循环中执行")
        self.assertEqual(executed, [1], "回调应恰好执行一次")


class SubmitWindowOnlineThreadedTkTests(unittest.TestCase):
    """真实后台线程端到端：fake retriever + 文件库，验证找回、推送与发现接线。"""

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
        self.data_dir = Path(tmp.name)
        self.app = SentinelApp.__new__(SentinelApp)
        self.app.root = self.root
        self.app.data_dir = self.data_dir
        self.app.settings = make_settings()
        self.app.settings_store = SettingsStore(self.data_dir / "settings.json")
        self.app.history_win = None
        self.app.submit_win = None
        self.app.wizard_win = None
        self.app.settings_win = None
        self.app.tray = None
        self.app.tab = None
        self.app._closing = False
        self.app._palette = None
        self.app._apply_saved_theme()
        # 主线程私有连接（预置与断言都在主线程内完成）；worker 另建私有 Store。
        self.app.store = Store(self.data_dir / "sentinel.db")
        self.addCleanup(self.app.store.close)
        self.app.registry = SourceRegistry(default_registry_dict())
        self.app.dynamic_sources = DynamicSourceStore(
            self.data_dir / "discovered_sources.json")
        self.app.profile_store = ProfileStore(self.data_dir / "preferences.json")
        self.app.prefs = PreferenceService(
            self.app.profile_store,
            feedback_source=self.app.store.feedback_rows,
            submissions_source=self.app.store.submission_rows)
        self.app.tagger = _FakeTagger()
        self.app.tag_registry = SimpleNamespace(displays=lambda ids: list(ids))
        self.app.model_client = None
        self.push_mock = mock.Mock(return_value=True)
        self.app.push_submission_match = self.push_mock
        self.discovery_mock = mock.Mock(return_value=(True, ""))
        self.app.start_source_discovery = self.discovery_mock
        self.retriever = _FakeRetriever(fetch_result=SimpleNamespace(
            ok=True, url=RECOVER_URL, title=RECOVER_TITLE, content="正文内容"))

    def _open(self):
        self.app.open_submit_news()
        self.root.update_idletasks()
        self.root.update()
        return self.app.submit_win

    def _destroy(self, win):
        if win is not None:
            try:
                win.win.destroy()
            except tk.TclError:
                pass

    def test_online_recovery_end_to_end(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        # 注入 fake retriever：worker 线程内经 _build_retriever 使用
        win._build_retriever = lambda: self.retriever
        win.url_var.set(RECOVER_URL)
        win.title_var.set(RECOVER_TITLE)
        win._submit()
        self.assertTrue(win.submitting)
        self.assertTrue(_pump_until(self.root, lambda: not win.submitting),
                        "提交后台线程未在时限内完成（win.after 回调未到达）")

        text = win.result_var.get()
        self.assertNotIn("提交失败", text, f"不应失败：{text}")
        self.assertNotIn("SQLite objects created in a thread", text)
        self.assertIn("联网找回（待核验）", text)
        self.assertIn(RECOVER_SITE, text)
        self.assertIn("来源未分级", text)
        self.assertIn("已推送最相似新闻", text)
        self.assertIn("媒体源发现已在后台进行", text)
        self.push_mock.assert_called_once()
        event_id = self.push_mock.call_args[0][0]
        self.assertTrue(event_id.startswith("ev-"), f"事件 ID 形态异常：{event_id}")
        self.discovery_mock.assert_called_once_with(
            RECOVER_URL, RECOVER_SITE, web_source_id_for_url(RECOVER_URL))

        # 主线程连接读取提交审计字段与找回事件（列序前 10 列语义不变）
        rows = self.app.store.submission_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][6], STAGE_RECOVERED_ONLINE)
        self.assertEqual(rows[0][10], RECOVER_URL)
        self.assertEqual(rows[0][13], RECOVER_SITE)
        self.assertEqual(rows[0][14], "direct_fetch")
        events = {e.event_id: e for e in self.app.store.load_events()}
        event = events[rows[0][9]]
        self.assertEqual(event.status, "pending")
        self.assertEqual(event.scores_h, 0.0)
        src = self.app.registry.get(web_source_id_for_url(RECOVER_URL))
        self.assertIsNotNone(src)
        self.assertIsNone(src.grade)
        # 动态来源已独立持久化（discovered_sources.json，重启可合并）
        persisted = DynamicSourceStore(
            self.data_dir / "discovered_sources.json").load()
        self.assertEqual([s.source_id for s in persisted],
                         [web_source_id_for_url(RECOVER_URL)])
        self.assertFalse((self.data_dir / "sources.json").exists(),
                         "动态来源不得写入静态来源文件")

    def test_worker_retriever_failure_degrades_to_local_only(self):
        win = self._open()
        self.addCleanup(self._destroy, win)

        def broken_builder():
            raise RuntimeError("构建失败")

        # 真实 _build_retriever 会捕获构建异常并回退 None（纯本地），
        # 提交本身不得失败。
        self.app._build_web_retriever = broken_builder
        win.title_var.set("完全不同的全新标题甲乙丙丁")
        win._submit()
        self.assertTrue(_pump_until(self.root, lambda: not win.submitting))
        text = win.result_var.get()
        self.assertNotIn("提交失败", text)
        self.assertIn("联网补缺不可用", text, "retriever 构建失败应明确降级说明")
        self.assertIn("已保留本次提交", text)

    def test_submit_worker_schedules_result_via_after_ui(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        win._build_retriever = lambda: None  # 纯本地提交，不触网
        scheduled = []
        original_after_ui = ui_mod.SubmitWindow._after_ui

        def spying_after_ui(submit_win, callback):
            scheduled.append(callback)
            return original_after_ui(submit_win, callback)

        with mock.patch.object(ui_mod.SubmitWindow, "_after_ui", spying_after_ui), \
                mock.patch.object(win.win, "after",
                                  wraps=win.win.after) as after_mock:
            win.title_var.set("完全不同的全新标题甲乙丙丁")
            win._submit()
            self.assertTrue(
                _pump_until(self.root, lambda: bool(scheduled)),
                "提交 worker 完成回调未经安全辅助 _after_ui 调度")
            self.assertEqual(len(scheduled), 1)
            self.assertEqual(after_mock.call_count, 1,
                             "worker 完成路径不得再直接调用 win.after")
            self.assertEqual(after_mock.call_args[0], (0, scheduled[0]),
                             "安全辅助内部应以 after(0, callback) 实际调度")
        self.assertTrue(_pump_until(self.root, lambda: not win.submitting))
        self.assertNotIn("提交失败", win.result_var.get())

    def test_submit_worker_after_window_destroyed_does_not_raise(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        release = threading.Event()
        entered = threading.Event()

        class _BlockingSubmitService:
            def __init__(self, *args, **kwargs):
                pass

            def submit(self, url, title, summary):
                entered.set()
                release.wait(timeout=10)
                return {"submission_id": 1, "collected": False}

        thread_errors = _watch_thread_errors(self, "submit-news")
        with mock.patch.object(ui_mod, "MissedSubmissionService",
                               _BlockingSubmitService):
            win.title_var.set("完全不同的全新标题甲乙丙丁")
            win._submit()
            self.assertTrue(entered.wait(timeout=10), "提交 worker 未启动")
            worker = next(t for t in threading.enumerate()
                          if t.name == "submit-news")
            win.win.destroy()  # 模拟用户在提交完成前关闭窗口
            release.set()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive(), "worker 应在安全调度后退出")
        self.assertEqual(thread_errors, [],
                         "窗口销毁后 worker 回调调度不得抛未捕获异常")
        self.assertTrue(win.submitting,
                        "窗口已销毁，完成回调应被安静丢弃（submitting 不复位）")


if __name__ == "__main__":
    unittest.main()
