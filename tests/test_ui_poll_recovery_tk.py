"""真实 Tk 隐藏窗口下的轮询异常恢复测试（无数据库、无网络、不执行 os._exit）。

回归场景（对应现场缺陷）：队列先放一条处理时抛异常的消息，再放正常
source_status；运行多个 after 周期后确认正常消息仍被处理、轮询继续。

约定：
- 依赖注入沿用项目现有方式（test_exit_watchdog）：SentinelApp.__new__ + fake
  store，只使用真实隐藏 tk.Tk 驱动事件循环；不连接数据库、不访问网络。
- 测试自带观察器与硬超时（约 5 秒）自动退出 mainloop；绝不调用 os._exit，
  也绝不触碰现有单实例 / 用户进程。
"""
from __future__ import annotations

import queue
import time
import tkinter as tk
import unittest
from unittest import mock

from news_sentinel import tray as tray_mod
from news_sentinel import ui as ui_mod
from news_sentinel.ui import SentinelApp


class _FakeStore:
    """store 替身：记录 set_source_status，不访问真实数据库。"""

    def __init__(self):
        self.statuses: list[tuple[str, bool, str, float]] = []
        self.closed = False

    def set_source_status(self, source_id, ok, detail, ts):
        self.statuses.append((source_id, ok, detail, ts))

    def close(self):
        self.closed = True


def _make_hidden_tk_app():
    """创建真实隐藏 tk.Tk + fake 依赖的最小 app（与生产 _poll 所需状态一致）。"""
    root = tk.Tk()
    root.withdraw()
    app = SentinelApp.__new__(SentinelApp)
    app._closing = False
    app.ui_queue = queue.Queue()
    app.source_states: dict[str, bool] = {}
    app.store = _FakeStore()
    app.settings_win = None
    app.tab = None  # _update_tab_text 早退，避免依赖真实入口窗口
    app.root = root
    # 与生产 __init__ 相同的 Tk 回调异常兜底接线
    root.report_callback_exception = app._report_tk_exception
    return root, app


def _run_mainloop_until(root, done, timeout: float = 5.0) -> None:
    """驱动真实 Tk 事件循环，直到 done() 为真或超时；保证测试必定自行退出。"""
    deadline = time.monotonic() + timeout

    def _observer():
        if done() or time.monotonic() > deadline:
            root.after(0, root.quit)
        else:
            root.after(25, _observer)

    root.after(25, _observer)
    root.mainloop()


@unittest.skipIf(tk is None, "tkinter 不可用")
class TestPollRecoveryWithRealTk(unittest.TestCase):
    """毒消息之后轮询必须继续：正常消息仍被处理，after 周期持续注册。"""

    def test_poison_message_then_source_status_still_processed(self):
        root, app = _make_hidden_tk_app()
        self.addCleanup(root.destroy)

        app.ui_queue.put(("tray", tray_mod.ACTION_OPEN_HISTORY))  # 处理时抛异常
        app.ui_queue.put(("source_status", "src_live", True, "OK"))

        cycles: list[float] = []
        real_drain = ui_mod.drain_queue

        def counting_drain(q, limit):
            cycles.append(time.monotonic())
            return real_drain(q, limit)

        poison_handler = mock.Mock(side_effect=RuntimeError("poison tray action"))

        with mock.patch.object(app, "_on_tray_action", poison_handler), \
                mock.patch.object(ui_mod, "drain_queue", counting_drain), \
                self.assertLogs("news_sentinel.ui", level="ERROR") as logs:
            root.after(10, app._poll)
            _run_mainloop_until(
                root,
                done=lambda: (len(cycles) >= 3
                              and app.source_states.get("src_live") is True))

        self.assertEqual(app.source_states.get("src_live"), True,
                         "毒消息之后的 source_status 必须仍被处理")
        self.assertEqual(poison_handler.call_count, 1,
                         "毒消息只处理一次且异常被捕获")
        self.assertEqual(app.store.statuses[0][:3], ("src_live", True, "OK"),
                         "source_status 必须照常落库（fake store 记录）")
        self.assertGreaterEqual(len(cycles), 3,
                                "毒消息后轮询必须跨多个 after 周期继续注册")
        self.assertTrue(
            any("界面消息处理失败" in rec.getMessage() and "kind=tray" in rec.getMessage()
                for rec in logs.records),
            msg=f"毒消息必须留痕，实际: {[r.getMessage() for r in logs.records]}")
        # 队列已排空：证明本轮后续消息（source_status）确实在毒消息之后被消费
        self.assertTrue(app.ui_queue.empty(), "两条消息都应被消费")

    def test_bare_tk_callback_exception_is_fully_logged(self):
        # 任意 Tk 回调抛异常 → report_callback_exception → 完整异常写入日志。
        root, app = _make_hidden_tk_app()
        self.addCleanup(root.destroy)

        def boom():
            raise RuntimeError("bare tk callback failure")

        with self.assertLogs("news_sentinel.ui", level="ERROR") as logs:
            root.after(10, boom)
            _run_mainloop_until(
                root,
                done=lambda: any("Tk 回调未捕获异常" in r.getMessage()
                                 for r in logs.records))

        recs = [r for r in logs.records if "Tk 回调未捕获异常" in r.getMessage()]
        self.assertTrue(recs, "Tk 回调异常必须经兜底报告写入日志")
        rec = recs[0]
        self.assertEqual(rec.levelname, "ERROR")
        self.assertIsNotNone(rec.exc_info)
        self.assertIs(rec.exc_info[0], RuntimeError)
        self.assertEqual(str(rec.exc_info[1]), "bare tk callback failure")
        self.assertIsNotNone(rec.exc_info[2], "必须包含 traceback")
        # 异常被兜底吞掉后主循环必须仍然存活（观察器正常退出即证据）
        self.assertTrue(root.winfo_exists())


if __name__ == "__main__":
    unittest.main()
