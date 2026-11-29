"""退出兜底看门狗测试：退出不再完全依赖可能阻塞的 Tk 主线程。

约定：
- 所有测试绝不真的结束本测试进程：os._exit 一律 patch 为 fake；threading.Timer
  patch 为 fake（真实 watchdog 只在子进程回归测试中运行）。
- 子进程回归测试只实例化 TrayIcon（不 start、不创建真实托盘）、不访问网络、
  不连接数据库；等待上限 8 秒，超时由父进程 kill 子进程（子进程是本测试自己
  启动的，不属于任何用户进程）。
"""
from __future__ import annotations

import queue
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from news_sentinel import tray as tray_mod
from news_sentinel.ui import SentinelApp

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 子进程脚本：实例化 TrayIcon（不 start）→ _emit(quit) → 主线程睡 30 秒且永不
# 消费队列。没有看门狗时进程在 8 秒内不会退出；有看门狗则约 3 秒后以 0 退出。
CHILD_CODE = r"""
import queue
import time

from news_sentinel import tray as tray_mod

icon = tray_mod.TrayIcon(queue.Queue())
icon._emit(tray_mod.ACTION_QUIT)
time.sleep(30)
"""


class FakeTimer:
    """threading.Timer 替身：记录 interval/daemon/start 次数，绝不真正计时。"""

    def __init__(self, interval, function, args=None, kwargs=None):
        self.interval = interval
        self.function = function
        self.args = args
        self.kwargs = kwargs
        self.daemon = False
        self.start_count = 0

    def start(self):
        self.start_count += 1

    def cancel(self):
        pass


def _recording_timer_factory(order: list):
    """FakeTimer 子类：start 时把 (interval, daemon) 记入 order，用于验证布防时机。"""

    class RecordingTimer(FakeTimer):
        def start(self):
            super().start()
            order.append(("timer_start", self.interval, self.daemon))

    return RecordingTimer


class RecordingQueue:
    """记录 put 调用顺序的队列替身（put 后消息仍可取出检查）。"""

    def __init__(self, order: list):
        self.order = order
        self.messages: list = []

    def put(self, item) -> None:
        self.order.append(("queue_put", item))
        self.messages.append(item)


class TestArmExitWatchdog(unittest.TestCase):
    """watchdog target 必须动态调用 os._exit(0)，且调用前记录 warning 日志。"""

    def test_target_calls_os_exit_zero_and_logs_warning(self):
        with mock.patch("os._exit") as fake_exit, \
                mock.patch("threading.Timer", FakeTimer), \
                self.assertLogs("news_sentinel.tray", level="WARNING") as logs:
            timer = tray_mod.arm_exit_watchdog()
            self.assertIsInstance(timer, FakeTimer)
            target = timer.function  # 提取 target，人工调用（绝不真触发）
            target()
        fake_exit.assert_called_once_with(0)
        self.assertTrue(any("强制退出" in msg for msg in logs.output),
                        msg=f"应有强制退出的 warning 日志，实际: {logs.output}")


class TestTrayQuitWatchdog(unittest.TestCase):
    """TrayIcon._emit(quit) 必须在投递队列前布防 daemon watchdog（3 秒）。"""

    def test_quit_arms_daemon_watchdog_before_enqueue(self):
        order: list = []
        icon = tray_mod.TrayIcon(RecordingQueue(order))
        self.assertIsNone(icon._exit_watchdog)
        with mock.patch("threading.Timer", _recording_timer_factory(order)):
            icon._emit(tray_mod.ACTION_QUIT)
        timer = icon._exit_watchdog
        self.assertIsInstance(timer, FakeTimer)
        self.assertEqual(timer.interval, tray_mod.EXIT_WATCHDOG_SECONDS)
        self.assertEqual(timer.interval, 3.0)
        self.assertTrue(timer.daemon, "watchdog 必须是 daemon 线程")
        self.assertEqual(timer.start_count, 1, "布防后应立即 start")
        self.assertEqual(
            order,
            [("timer_start", 3.0, True), ("queue_put", ("tray", "quit"))],
            msg="必须先布防（timer.start）再把 quit 投递到队列")
        self.assertEqual(icon.actions_queue.messages, [("tray", "quit")])

    def test_repeated_quit_does_not_create_new_timer(self):
        icon = tray_mod.TrayIcon(RecordingQueue([]))
        with mock.patch("threading.Timer", FakeTimer):
            icon._emit(tray_mod.ACTION_QUIT)
            first = icon._exit_watchdog
            icon._emit(tray_mod.ACTION_QUIT)
        self.assertIs(icon._exit_watchdog, first, "重复 quit 不应替换已有 watchdog")
        self.assertEqual(first.start_count, 1, "重复 quit 不应再次启动 timer")
        self.assertEqual(len(icon.actions_queue.messages), 2,
                         "两次 quit 都应照常投递队列消息")

    def test_non_quit_does_not_arm(self):
        icon = tray_mod.TrayIcon(RecordingQueue([]))
        with mock.patch("threading.Timer", FakeTimer):
            for action in (tray_mod.ACTION_OPEN_HISTORY,
                           tray_mod.ACTION_OPEN_SETTINGS,
                           tray_mod.ACTION_TOGGLE_PAUSE):
                icon._emit(action)
        self.assertIsNone(icon._exit_watchdog, "非 quit 动作绝不应布防 watchdog")


class _FakeWin:
    def __init__(self, order: list, name: str):
        self._order = order
        self._name = name
        self.destroyed = False

    def destroy(self):
        self.destroyed = True
        self._order.append(self._name)


class _FakeRoot:
    def __init__(self, order: list):
        self._order = order
        self.destroyed = False

    def after_cancel(self, job):
        pass

    def destroy(self):
        self.destroyed = True
        self._order.append("root.destroy")


class _FakeTray:
    def __init__(self, order: list):
        self._order = order
        self.stopped = False

    def stop(self, timeout: float = 5.0) -> bool:
        self.stopped = True
        self._order.append("tray.stop")
        return True


class _FakeStore:
    def __init__(self, order: list):
        self._order = order
        self.closed = False

    def close(self):
        self.closed = True
        self._order.append("store.close")


class _OrderEvent:
    """记录 set 调用顺序的 Event 替身。"""

    def __init__(self, order: list):
        self._event = threading.Event()
        self._order = order

    def set(self):
        self._event.set()
        self._order.append("stop_event.set")

    def is_set(self):
        return self._event.is_set()

    def wait(self, timeout=None):
        return self._event.wait(timeout)


class TestSentinelAppShutdownWatchdog(unittest.TestCase):
    """shutdown 必须在任何清理动作之前布防 watchdog；原清理仍执行且幂等。

    用 SentinelApp.__new__ + fake 依赖做轻量测试：不开真实 GUI、不碰数据库。
    """

    def _make_app(self, order: list) -> SentinelApp:
        app = SentinelApp.__new__(SentinelApp)
        app._closing = False
        app._exit_watchdog = None
        app.stop_event = _OrderEvent(order)
        app.tray = _FakeTray(order)
        app.card = None
        app.card_hide_job = None
        app.history_win = _FakeWin(order, "history.destroy")
        app.settings_win = _FakeWin(order, "settings.destroy")
        app.wizard_win = None
        app.submit_win = None
        app.tab = _FakeWin(order, "tab.destroy")
        app.root = _FakeRoot(order)
        app.store = _FakeStore(order)
        return app

    def test_shutdown_arms_watchdog_before_cleanup_and_still_cleans_up(self):
        order: list = []
        app = self._make_app(order)
        fake_tray = app.tray
        sentinel = object()

        def fake_arm():
            order.append("arm")
            return sentinel

        with mock.patch("news_sentinel.ui.tray_mod.arm_exit_watchdog",
                        side_effect=fake_arm) as mock_arm:
            app.shutdown()
        mock_arm.assert_called_once()
        self.assertIs(app._exit_watchdog, sentinel)
        self.assertTrue(app._closing)
        self.assertTrue(order.index("stop_event.set") < order.index("tray.stop"))
        self.assertLess(order.index("arm"), order.index("tray.stop"),
                        "watchdog 必须在 tray.stop 之前布防")
        self.assertLess(order.index("arm"), order.index("root.destroy"),
                        "watchdog 必须在 root.destroy 之前布防")
        self.assertLess(order.index("arm"), order.index("store.close"),
                        "watchdog 必须在 store.close 之前布防")
        # 原有清理逻辑保持不变
        self.assertTrue(app.stop_event.is_set())
        self.assertTrue(fake_tray.stopped)
        self.assertIsNone(app.tray, "shutdown 应在 stop 后将 tray 置 None")
        self.assertTrue(app.history_win.destroyed)
        self.assertTrue(app.settings_win.destroyed)
        self.assertTrue(app.tab.destroyed)
        self.assertTrue(app.root.destroyed)
        self.assertTrue(app.store.closed)

    def test_repeated_shutdown_does_not_rearm(self):
        order: list = []
        app = self._make_app(order)
        sentinel = object()

        def fake_arm():
            order.append("arm")
            return sentinel

        with mock.patch("news_sentinel.ui.tray_mod.arm_exit_watchdog",
                        side_effect=fake_arm) as fake_arm_mock:
            app.shutdown()
            app.shutdown()  # 重复调用应直接返回
        self.assertEqual(fake_arm_mock.call_count, 1, "重复 shutdown 不得重复布防")
        self.assertEqual(order.count("tray.stop"), 1, "重复 shutdown 不应再次清理")


class TestQuitWatchdogSubprocess(unittest.TestCase):
    """核心回归证据：队列永远无人消费时，托盘 quit 仍能在约 3 秒后退出进程。"""

    def test_child_exits_even_when_queue_never_consumed(self):
        started = time.monotonic()
        proc = subprocess.Popen(
            [sys.executable, "-c", CHILD_CODE],
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = proc.communicate(timeout=8.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            self.fail("子进程 8 秒内未退出（看门狗未生效）；stderr="
                      + err.decode(errors="replace"))
        elapsed = time.monotonic() - started
        err_text = err.decode(errors="replace")
        self.assertEqual(proc.returncode, 0,
                         msg=f"子进程应由看门狗以返回码 0 退出；stderr={err_text}")
        self.assertGreaterEqual(elapsed, 2.0,
                                msg=f"子进程 {elapsed:.2f}s 过早退出，不像看门狗超时行为")
        self.assertLess(elapsed, 8.0)


if __name__ == "__main__":
    unittest.main()
