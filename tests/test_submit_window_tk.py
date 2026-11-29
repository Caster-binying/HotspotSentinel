"""真实 Tk 下提交漏推新闻窗口回归测试（root 隐藏，模拟托盘常驻）：

- root.withdraw 后经 SentinelApp.open_submit_news 打开 SubmitWindow：
  state=normal、winfo_viewable=1、初始 540x440、URL/标题/摘要/提交控件存在
  （修复：原 transient(app.root) 使窗口随隐藏 root 一并 withdrawn）；
- 顶部说明更新：不再出现“不会立即补弹提醒”，明确“立即推送最佳匹配”；
- _done 在成功/重复提交且有 matched_event_id 时调用
  app.push_submission_match（mock，不触网），结果显示“已推送最相似新闻”；
- 无匹配时不调用推送，结果保留“未找到足够相似的已收录新闻，未推送”明细；
- 空标题提交在界面被拦截（mock messagebox），不发起后台分析。

约定（与 test_ui_theme_tk 相同）：SentinelApp.__new__ + fake 依赖 + 真实隐藏
tk.Tk；不弹真实对话框、不访问网络；测试结束销毁全部窗口。
"""
from __future__ import annotations

import sqlite3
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
from news_sentinel.models import EventState
from news_sentinel.preferences import PreferenceService, ProfileStore
from news_sentinel.storage import SettingsStore, Store
from news_sentinel.ui import SentinelApp, _set_palette_globals
from tests.helpers import make_settings


def _all_widgets(w):
    for child in w.winfo_children():
        yield child
        yield from _all_widgets(child)


def _current_palette():
    return {"main": ui_mod.BG_MAIN, "panel": ui_mod.BG_DEEP,
            "foreground": ui_mod.FG_MAIN, "muted": ui_mod.FG_MUTED,
            "badge": ui_mod.FG_BADGE, "active": ui_mod.BTN_ACTIVE}


class SubmitWindowTkTests(unittest.TestCase):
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
        self.app.tag_registry = SimpleNamespace(displays=lambda ids: [])
        self.app.data_dir = Path(tmp.name)
        self.app.profile_store = ProfileStore(Path(tmp.name) / "preferences.json")
        self.app.tagger = SimpleNamespace(tag_texts=lambda title, texts: [])
        self.push_mock = mock.Mock(return_value=True)
        self.app.push_submission_match = self.push_mock
        self.app.store = SimpleNamespace(
            load_events=lambda: [SimpleNamespace(event_id="ev-m",
                                                 title="匹配事件标题长的部分略")])

    def _open(self):
        self.app.open_submit_news()
        self.root.update_idletasks()
        self.root.update()
        return self.app.submit_win

    def _destroy(self, *wins):
        # SubmitWindow 无 destroy 包装（仅转发 winfo_exists/lift），销毁内部 Toplevel
        for win in wins:
            if win is not None:
                try:
                    win.win.destroy()
                except tk.TclError:
                    pass

    # ---- 任务一：窗口可见性回归 ----
    def test_submit_window_visible_with_hidden_root(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        self.assertIsNotNone(win)
        self.assertTrue(win.winfo_exists())
        self.assertEqual(win.win.state(), "normal",
                         "root 隐藏时提交窗口不得进入 withdrawn")
        self.assertEqual(win.win.winfo_viewable(), 1)
        self.assertTrue(win.win.geometry().startswith("540x440"),
                        f"初始尺寸应为 540x440，实际 {win.win.geometry()}")
        self.assertEqual(win.win.title(), "热点哨兵｜提交漏推新闻")
        # URL/标题输入框、摘要 Text、提交按钮都存在且可交互
        entries = [w for w in _all_widgets(win.win) if isinstance(w, tk.Entry)]
        textboxes = [w for w in _all_widgets(win.win) if isinstance(w, tk.Text)]
        buttons = [str(w.cget("text")) for w in _all_widgets(win.win)
                   if isinstance(w, tk.Button)]
        self.assertGreaterEqual(len(entries), 2, "应有链接与标题两个输入框")
        self.assertTrue(textboxes, "应有摘要输入区")
        self.assertIn("提交", buttons)
        self.assertIn("关闭", buttons)

    def test_second_open_lifts_existing_window(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        self.app.open_submit_news()
        self.assertIs(self.app.submit_win, win, "重复打开应置前既有窗口而非新建")

    # ---- 任务二：说明文案与推送接线 ----
    def test_description_promises_immediate_push(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        texts = [str(w.cget("text")) for w in _all_widgets(win.win)
                 if isinstance(w, (tk.Label, tk.Button))]
        joined = "\n".join(texts)
        self.assertNotIn("不会立即补弹提醒", joined, "旧文案必须删除")
        self.assertIn("立即", joined)
        self.assertIn("推送最佳匹配", joined)

    def test_done_with_match_pushes_and_shows_title(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        result = {"submission_id": 1, "collected": True, "stage": "collected_alerted",
                  "stage_label": "已采集且已推送过提醒", "detail": "细节",
                  "matched_event_id": "ev-m", "match_score": 0.9,
                  "tags": [], "boosted_tags": 0, "duplicate": False}
        win._done(True, "", result)
        self.push_mock.assert_called_once_with("ev-m", 0.9)
        self.assertIn("已推送最相似新闻", win.result_var.get())
        self.assertIn("匹配事件标题", win.result_var.get())

    def test_done_duplicate_with_match_still_pushes(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        result = {"submission_id": 1, "collected": True, "stage": "collected_alerted",
                  "stage_label": "已采集且已推送过提醒", "detail": "细节",
                  "matched_event_id": "ev-m", "match_score": None,
                  "tags": [], "boosted_tags": 0, "duplicate": True}
        win._done(True, "", result)
        self.push_mock.assert_called_once_with("ev-m", None)
        text = win.result_var.get()
        self.assertIn("重复提交，未重复加权", text)
        self.assertIn("已推送最相似新闻", text)

    def test_done_without_match_does_not_push_and_keeps_explicit_detail(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        detail = "未找到足够相似的已收录新闻，未推送。该新闻可能来自未接入来源。"
        result = {"submission_id": 1, "collected": False, "stage": "not_collected",
                  "stage_label": "未采集（可能在来源与 feed 范围之外）", "detail": detail,
                  "matched_event_id": "", "match_score": 0.0,
                  "tags": [], "boosted_tags": 0, "duplicate": False}
        win._done(True, "", result)
        self.push_mock.assert_not_called()
        self.assertIn("未找到足够相似的已收录新闻，未推送", win.result_var.get())

    # ---- 修复 4：无标签时区分具体原因（tag_error）与笼统提示 ----
    def test_done_no_tags_with_tag_error_shows_specific_reason(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        result = {"submission_id": 1, "collected": False, "stage": "not_collected",
                  "stage_label": "未采集", "detail": "明细",
                  "matched_event_id": "", "match_score": 0.0,
                  "tags": [], "boosted_tags": 0, "duplicate": False,
                  "tag_error": "打标器未配置（模型未启用），仅记录样本"}
        win._done(True, "", result)
        text = win.result_var.get()
        self.assertIn("标签未生成：", text)
        self.assertIn("打标器未配置", text)
        self.assertNotIn("未配置模型或打标失败", text,
                         "有具体 tag_error 时不得退回笼统提示")

    def test_done_no_tags_without_tag_error_keeps_generic_hint(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        result = {"submission_id": 1, "collected": False, "stage": "not_collected",
                  "stage_label": "未采集", "detail": "明细",
                  "matched_event_id": "", "match_score": 0.0,
                  "tags": [], "boosted_tags": 0, "duplicate": False}
        win._done(True, "", result)
        self.assertIn("（未配置模型或打标失败：仅记录样本，无标签反馈）",
                      win.result_var.get(),
                      "没有更具体信息时保留原有笼统提示")

    def test_done_push_failure_reports_clearly(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        self.push_mock.return_value = False
        result = {"submission_id": 1, "collected": True, "stage": "collected_alerted",
                  "stage_label": "已采集且已推送过提醒", "detail": "",
                  "matched_event_id": "ev-m", "match_score": 0.5,
                  "tags": [], "boosted_tags": 0, "duplicate": False}
        win._done(True, "", result)
        self.assertIn("推送未完成", win.result_var.get())

    def test_empty_title_blocked_in_ui_without_background_work(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        with mock.patch("news_sentinel.ui.messagebox.showinfo") as info:
            win._submit()
        info.assert_called_once()
        self.assertFalse(win.submitting, "拦截后不得进入提交状态")


class SubmitWindowThreadedDbTkTests(unittest.TestCase):
    """真实后台线程 + 临时目录文件数据库的端到端离线回归（跨线程修复）。

    修复前：SubmitWindow._submit 的 worker 把 Tk 主线程创建的 app.store 直接
    交给 MissedSubmissionService；Store 的 sqlite3 连接 check_same_thread=True，
    worker 首次访问 submission_rows 即抛 “SQLite objects created in a thread
    can only be used in that same thread”，提交失败且不检索/不推送。
    修复后：worker 内部创建私有 Store（文件库——独立连接必须共享同一文件才
    能看到彼此写入，:memory: 无法替代），偏好服务绑定 worker 连接，兴趣档案
    复用带锁的 app.profile_store。本测试不 mock threading.Thread，让 _submit
    真正启动后台线程，结果经 win.after 跨线程派发回处于 mainloop 的 Tk 主线程
    （worker 侧 after 依赖主线程 dispatching，与生产环境 mainloop 常驻一致）。
    """

    SEEDED_TITLE = "量子雷达原型完成外场测试"
    SUBMITTED_TITLE = "快讯：量子雷达原型完成外场测试"
    SUBMITTED_URL = "https://example.com/news/quantum-radar"
    FAKE_TAGS = ["radar", "quantum"]
    PUMP_TIMEOUT_SECONDS = 15.0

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
        # 主线程私有连接：预置事件与提交后的结果断言都只经此连接（主线程内）。
        self.app.store = Store(self.data_dir / "sentinel.db")
        self.addCleanup(self.app.store.close)
        self.app.store.upsert_event(EventState(event_id="ev-seed",
                                               title=self.SEEDED_TITLE))
        self.app.profile_store = ProfileStore(self.data_dir / "preferences.json")
        self.app.prefs = PreferenceService(
            self.app.profile_store,
            feedback_source=self.app.store.feedback_rows,
            submissions_source=self.app.store.submission_rows)
        self.app.tagger = SimpleNamespace(
            tag_texts=lambda title, texts: list(self.FAKE_TAGS))
        self.app.tag_registry = SimpleNamespace(displays=lambda ids: list(ids))
        self.push_mock = mock.Mock(return_value=True)
        self.app.push_submission_match = self.push_mock

    def _open(self):
        self.app.open_submit_news()
        self.root.update_idletasks()
        self.root.update()
        return self.app.submit_win

    def _destroy(self, *wins):
        for win in wins:
            if win is not None:
                try:
                    win.win.destroy()
                except tk.TclError:
                    pass

    def _run_until_done(self, win):
        """进入真实 mainloop 事件分发，等待 worker 的 win.after 回调，直到 submitting=False。

        worker 线程调用 win.after 依赖 _tkinter 的跨线程派发：只有 Tk 主线程
        处于 mainloop（dispatching）时才能完成 marshal——手动 update() 轮询
        不行（worker 侧会抛 “main thread is not in main loop”，这正是生产环境
        mainloop 常驻才可靠的原因）。用 after 轮询 + 独立超时看门狗双保险退出，
        绝不死等：超时即让测试失败。
        """
        state = {"done": False, "timed_out": False}

        def check():
            if state["done"] or state["timed_out"]:
                return
            if not win.submitting:
                state["done"] = True
                self.root.after(0, self.root.quit)
            else:
                self.root.after(50, check)

        def on_timeout():
            state["timed_out"] = True
            self.root.quit()

        timeout_job = self.root.after(
            int(self.PUMP_TIMEOUT_SECONDS * 1000), on_timeout)
        check()
        self.root.mainloop()
        try:
            self.root.after_cancel(timeout_job)
        except tk.TclError:
            pass
        if state["timed_out"]:
            self.fail(f"提交后台线程未在 {self.PUMP_TIMEOUT_SECONDS}s 内完成"
                      "（win.after 回调未到达，worker 可能仍抛跨线程异常）")

    def test_submit_real_thread_with_file_store_end_to_end(self):
        win = self._open()
        self.addCleanup(self._destroy, win)
        win.url_var.set(self.SUBMITTED_URL)
        win.title_var.set(self.SUBMITTED_TITLE)
        win.summary_text.insert("1.0", "量子雷达原型在外场完成成像测试。")
        win._submit()
        self.assertTrue(win.submitting, "_submit 应立即进入提交状态并启动后台线程")
        self._run_until_done(win)

        text = win.result_var.get()
        self.assertNotIn("提交失败", text, f"提交不应失败，实际结果：{text}")
        self.assertNotIn("SQLite objects created in a thread", text,
                         "不得再出现 SQLite 跨线程错误")
        self.assertIn("已记录（环节", text)
        self.assertIn("标签正反馈", text)
        self.assertIn("已推送最相似新闻", text)

        # 主线程原 Store 能读到恰好一条新提交，分析结果完整持久化。
        rows = self.app.store.submission_rows()
        self.assertEqual(len(rows), 1, "应恰好新增一条提交记录")
        row = rows[0]
        self.assertEqual(row[1], self.SUBMITTED_URL)
        self.assertEqual(row[2], self.SUBMITTED_TITLE)
        self.assertTrue(row[5], "应判定为已收录（命中预置事件）")
        self.assertEqual(row[8], self.FAKE_TAGS, "打标标签应随提交记录落库")
        self.assertEqual(row[9], "ev-seed", "matched_event_id 应命中预置事件")

        self.push_mock.assert_called_once_with("ev-seed", mock.ANY)
        self.assertEqual(self.push_mock.call_args[0][0], "ev-seed")

        # 标签偏好经 worker_prefs 持久化到临时 ProfileStore；主线程随后经
        # 自己的连接读偏好权重（feedback/submission 记录），不发生跨线程异常。
        profile = self.app.profile_store.load()
        for tag in self.FAKE_TAGS:
            self.assertIn(tag, profile.submission_tags,
                          "提交标签应以 submission 角色进入兴趣档案")
        weights = self.app.prefs.weights()
        for tag in self.FAKE_TAGS:
            self.assertGreater(weights.get(tag, 0.0), 0.0,
                               f"标签 {tag} 应有正权重（较强正反馈）")

    def test_worker_store_closed_also_on_failure_path(self):
        class FailingProfileStore(ProfileStore):
            def save(self, profile):
                raise RuntimeError("模拟档案写入失败")

        self.app.profile_store = FailingProfileStore(
            self.data_dir / "preferences.json")
        created = []

        class RecordingStore(Store):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        win = self._open()
        self.addCleanup(self._destroy, win)
        win.title_var.set(self.SUBMITTED_TITLE)
        with mock.patch.object(ui_mod, "Store", RecordingStore):
            win._submit()
            self._run_until_done(win)
        self.assertEqual(len(created), 1, "worker 应恰好创建一个私有 Store")
        text = win.result_var.get()
        self.assertIn("提交失败", text, f"失败应经 _done 明确提示，实际：{text}")
        self.assertIn("模拟档案写入失败", text)
        # with 成功/失败都要 close：关闭后的连接不可再执行任何操作。
        with self.assertRaises(sqlite3.Error) as ctx:
            created[0].conn.execute("SELECT 1")
        message = str(ctx.exception)
        self.assertTrue("closed" in message or "thread" in message,
                        f"应报连接已关闭（或跨线程），实际：{message}")


if __name__ == "__main__":
    unittest.main()
