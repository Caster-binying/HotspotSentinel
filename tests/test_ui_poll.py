"""界面消息轮询容错测试（fake root/store，无真实 GUI、无数据库、无网络）。

背景缺陷：旧实现 _poll() 中任一条队列消息处理异常都会让下一轮 root.after
不再注册，导致后台仍在采集而界面状态（source_status 等）永久停止更新。
本文件验证：单条消息失败只记录日志、不影响后续消息；取队列异常与
root.after 失败也留痕；_closing 后不再重调度；Tk 回调兜底完整记录异常。

约定（与 test_exit_watchdog 相同）：
- SentinelApp.__new__ + fake 依赖做轻量测试；不开真实窗口、不碰数据库。
- 绝不结束本测试进程；watchdog 一律 mock，绝不真正布防。
"""
from __future__ import annotations

import queue
import sys
import unittest
from unittest import mock

from news_sentinel import tray as tray_mod
from news_sentinel.ui import SentinelApp


class _FakeRoot:
    """root.after 替身：只记录注册请求；可注入 after 失败。"""

    def __init__(self):
        self.after_calls: list[tuple[int, object]] = []
        self.after_fails = False

    def after(self, ms, func):
        if self.after_fails:
            raise RuntimeError("simulated root.after failure")
        self.after_calls.append((ms, func))
        return len(self.after_calls)

    def after_cancel(self, job):
        pass

    def destroy(self):
        pass


class _FakeStore:
    """store 替身：记录 set_source_status 调用，不访问真实数据库。"""

    def __init__(self):
        self.statuses: list[tuple[str, bool, str, float]] = []

    def set_source_status(self, source_id, ok, detail, ts):
        self.statuses.append((source_id, ok, detail, ts))

    def close(self):
        self.closed = True


def _make_poll_app(queue_items=None) -> SentinelApp:
    """构造仅覆盖 _poll 所需状态的最小 app（tab=None 让 _update_tab_text 早退）。"""
    app = SentinelApp.__new__(SentinelApp)
    app._closing = False
    app.ui_queue = queue.Queue()
    for item in (queue_items or []):
        app.ui_queue.put(item)
    app.source_states: dict[str, bool] = {}
    app.store = _FakeStore()
    app.settings_win = None
    app.tab = None
    app.root = _FakeRoot()
    return app


class TestPollContinuesAfterPoisonMessage(unittest.TestCase):
    """一条消息处理异常不得阻止后续消息，也不得停止轮询重调度。"""

    def test_tray_failure_then_source_status_still_processed_and_rescheduled(self):
        app = _make_poll_app([
            ("tray", tray_mod.ACTION_OPEN_HISTORY),   # 处理时抛异常
            ("source_status", "src_a", True, "OK"),   # 必须仍被处理
        ])
        with mock.patch.object(app, "_on_tray_action",
                               side_effect=RuntimeError("poison tray action")) as handler, \
                self.assertLogs("news_sentinel.ui", level="ERROR") as logs:
            app._poll()
        handler.assert_called_once_with(tray_mod.ACTION_OPEN_HISTORY)
        # 后续 source_status 消息照常处理：内存状态与落库都更新
        self.assertEqual(app.source_states, {"src_a": True})
        self.assertEqual(app.store.statuses,
                         [("src_a", True, "OK", app.store.statuses[0][3])])
        # 轮询必须重新注册下一轮
        self.assertEqual(app.root.after_calls, [(app.POLL_MS, app._poll)])
        # 失败消息必须留痕（含 kind），不可静默
        self.assertTrue(
            any("界面消息处理失败" in rec.getMessage() and "kind=tray" in rec.getMessage()
                for rec in logs.records),
            msg=f"应有 '界面消息处理失败 kind=tray' 日志，实际: "
                f"{[r.getMessage() for r in logs.records]}")
        self.assertTrue(any(r.exc_info for r in logs.records),
                        "失败日志必须带异常堆栈")

    def test_per_message_limit_still_applies(self):
        # 25 条消息一轮只消费 20 条，剩余留待下一轮（原有行为保持不变）。
        app = _make_poll_app([("source_status", f"s{i}", True, "") for i in range(25)])
        app._poll()
        self.assertEqual(len(app.store.statuses), app.POLL_MAX_MESSAGES)
        self.assertEqual(app.ui_queue.qsize(), 5)
        self.assertEqual(len(app.root.after_calls), 1)

    def test_malformed_message_does_not_stop_polling(self):
        # 结构损坏的消息（不可下标）走外层捕获：记录后仍重调度。
        app = _make_poll_app([42])  # 非 tuple，msg[0] 取 kind 时抛 TypeError
        with self.assertLogs("news_sentinel.ui", level="ERROR") as logs:
            app._poll()
        self.assertTrue(any("界面轮询异常" in rec.getMessage() for rec in logs.records),
                        msg=f"应记录界面轮询异常，实际: {[r.getMessage() for r in logs.records]}")
        self.assertEqual(len(app.root.after_calls), 1, "外层异常后仍必须重调度")


class TestPollReschedulesOnDrainAndAfterFailure(unittest.TestCase):
    """取队列自身异常与 root.after 失败都必须记录并（或）明确留痕。"""

    def test_drain_queue_failure_is_logged_and_rescheduled(self):
        app = _make_poll_app()
        with mock.patch("news_sentinel.ui.drain_queue",
                        side_effect=RuntimeError("drain exploded")), \
                self.assertLogs("news_sentinel.ui", level="ERROR") as logs:
            app._poll()
        self.assertTrue(any("界面轮询异常" in rec.getMessage() for rec in logs.records),
                        msg=f"应记录界面轮询异常，实际: {[r.getMessage() for r in logs.records]}")
        self.assertEqual(app.root.after_calls, [(app.POLL_MS, app._poll)],
                         "取队列异常后仍必须重调度下一轮")

    def test_root_after_failure_is_logged_not_silent(self):
        app = _make_poll_app()
        app.root.after_fails = True
        with self.assertLogs("news_sentinel.ui", level="ERROR") as logs:
            app._poll()
        self.assertTrue(any("注册下一轮界面轮询失败" in rec.getMessage()
                            for rec in logs.records),
                        msg=f"root.after 失败必须留痕，实际: "
                            f"{[r.getMessage() for r in logs.records]}")
        self.assertEqual(app.root.after_calls, [])


class TestPollStopsWhenClosing(unittest.TestCase):
    """_closing=True 时不得再注册下一轮。"""

    def test_closing_at_entry_does_not_schedule(self):
        app = _make_poll_app([("source_status", "src_a", True, "OK")])
        app._closing = True
        app._poll()
        self.assertEqual(app.root.after_calls, [], "关闭后不得重新调度")

    def test_shutdown_during_message_stops_rescheduling(self):
        # 消息处理中触发关闭（如托盘 quit → shutdown 置 _closing）：本轮 finally
        # 不得再注册下一轮。
        app = _make_poll_app([("source_status", "src_a", True, "OK")])

        def poison(_msg):
            app._closing = True
            raise RuntimeError("shutdown raced")

        with mock.patch.object(app, "_on_tray_action", side_effect=poison), \
                self.assertLogs("news_sentinel.ui", level="ERROR"):
            app.ui_queue.put(("tray", tray_mod.ACTION_QUIT))
            app._poll()
        self.assertEqual(app.root.after_calls, [],
                         "消息处理中进入关闭流程后不得再重调度")

    def test_tray_quit_via_real_shutdown_does_not_reschedule(self):
        # 真实路径：tray quit → _on_tray_action → shutdown()；watchdog 一律 mock，
        # 绝不真正布防，也不结束进程。
        app = _make_poll_app([("tray", tray_mod.ACTION_QUIT)])
        app._exit_watchdog = None
        app.stop_event = mock.Mock()
        app.tray = None
        app.card = None
        app.card_hide_job = None
        app.history_win = None
        app.settings_win = None
        app.wizard_win = None
        app.submit_win = None
        with mock.patch("news_sentinel.ui.tray_mod.arm_exit_watchdog",
                        return_value=object()):
            app._poll()
        self.assertTrue(app._closing)
        self.assertTrue(app.store.closed, "shutdown 应照常关闭 store")
        self.assertEqual(app.root.after_calls, [],
                         "quit 关闭后不得重新注册轮询")


class TestReportTkException(unittest.TestCase):
    """Tk 回调兜底必须把完整异常（类型/值/堆栈）写入现有日志接口。"""

    def test_report_tk_exception_logs_full_traceback(self):
        app = SentinelApp.__new__(SentinelApp)
        try:
            raise RuntimeError("tk callback boom")
        except RuntimeError:
            exc_type, exc_value, exc_tb = sys.exc_info()
        with self.assertLogs("news_sentinel.ui", level="ERROR") as logs:
            app._report_tk_exception(exc_type, exc_value, exc_tb)
        self.assertEqual(len(logs.records), 1)
        rec = logs.records[0]
        self.assertEqual(rec.levelname, "ERROR")
        self.assertIn("Tk 回调未捕获异常", rec.getMessage())
        self.assertIsNotNone(rec.exc_info, "必须携带 exc_info 完整异常")
        self.assertIs(rec.exc_info[0], RuntimeError)
        self.assertEqual(str(rec.exc_info[1]), "tk callback boom")
        self.assertIsNotNone(rec.exc_info[2], "必须包含 traceback")
        self.assertIn("tk callback boom", rec.exc_text or "",
                      "格式化输出中必须包含异常文本")

    def test_report_tk_exception_survives_none_traceback(self):
        app = SentinelApp.__new__(SentinelApp)
        with self.assertLogs("news_sentinel.ui", level="ERROR"):
            # exc_tb=None（无堆栈上下文）也不得让兜底自身抛错
            app._report_tk_exception(ValueError, ValueError("x"), None)


if __name__ == "__main__":
    unittest.main()
