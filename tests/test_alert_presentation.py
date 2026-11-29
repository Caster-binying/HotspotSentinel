"""提醒展示队列回归测试：严格 FIFO + 单 flight + 最短展示 5 秒（离线、确定性）。

背景（2026-11-25 现场确认）：v1.0.1 主界面“已推送”条目多于实际弹窗且难以
对应——Pipeline 在评审通过时提前写 alerted=True，UI._on_pipeline_result 只取
result.alerts[-1] 丢弃同批其余提醒，AlertSerialGate 又按“最新 serial”丢弃旧
提醒，唯一 _pending_alert 会被后续提醒覆盖。

本文件锁定 v1.0.2 修复口径（news_sentinel.ui 展示队列）：
- 同一 ProcessResult 的全部 Alert 按列表顺序入队（原始 Alert deque），
  逐条后台准备（单 flight：同一时刻最多一条翻译→AI 概述），绝不只取最后一条；
- 串行号只用于顺序标识/日志，展示路径不再用 should_show 丢弃旧 serial；
- 当前卡片展示不足 SentinelApp.MIN_CARD_DISPLAY_SECONDS（5 秒）时，已准备好
  的下一条进入唯一 pending；等待期间不得再启动下一条后台准备，其余提醒只能
  留在队列，绝不覆盖 pending、绝不丢弃；
- pending 到期依序展示并推进队列；自动隐藏 / 手动关闭只作用于当前卡片，
  不取消后续队列；
- 只有 show_card 正常返回后才提交“已推送”（Store.mark_alert_presented）；
  show_card 失败不提交、不伪造展示时间，队列后续仍可展示；
- shutdown 清空队列、取消 pending after，不把任何未展示项标为已推送。

约定（与 test_ui_poll 相同）：
- SentinelApp.__new__ + fake root/fake show_card/fake store + 可控 monotonic
  时钟 + _RecordingThread（不真正启动线程，目标函数手动同步执行）；不连
  数据库、不访问网络、不开真实窗口。展示一律经 _poll 的 alert_ready 分支
  触发（锁定展示入口收敛），到期回调直接手动触发，绝不真实等待 5 秒。
"""
from __future__ import annotations

import queue
import threading
import time as real_time
import types
import unittest
from collections import deque
from dataclasses import replace
from unittest import mock

from news_sentinel.models import Alert, ProcessResult
from news_sentinel.summarization import SUMMARY_STATUS_FALLBACK, SummaryError
from news_sentinel.translation import STATUS_FAILED, STATUS_TRANSLATED
from news_sentinel.ui import AlertSerialGate, SentinelApp
from tests.helpers import make_settings


class FakeClock:
    """可控 monotonic 时钟：手动推进，绝不真实等待。"""

    def __init__(self, start: float = 0.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class FakeRoot:
    """root 替身：记录 after 注册/取消并允许手动触发回调（无真实事件循环）。"""

    def __init__(self):
        self.after_calls: list[tuple[int, object]] = []
        self.jobs: dict[int, object] = {}
        self.cancelled: list[int] = []
        self.destroyed = False
        self._next_job = 0

    def after(self, ms, func):
        self._next_job += 1
        self.jobs[self._next_job] = func
        self.after_calls.append((ms, func))
        return self._next_job

    def after_cancel(self, job):
        self.cancelled.append(job)
        self.jobs.pop(job, None)

    def fire(self, job):
        """手动触发一个已注册回调（模拟 Tk after 到期）。"""
        func = self.jobs.pop(job)
        func()

    def destroy(self):
        self.destroyed = True


class FakeCard:
    """卡片替身：只需支持 destroy（_hide_card 调用）。"""

    def __init__(self):
        self.destroyed = False

    def destroy(self):
        self.destroyed = True


class FakeStore:
    """store 替身：记录 mark_alert_presented 提交（实际展示 = 进入已推送）。"""

    def __init__(self):
        self.presented: list[tuple[str, object, str, tuple, float]] = []

    def mark_alert_presented(self, event_id, reason_key, reason_text, streams, now):
        self.presented.append((event_id, reason_key, reason_text, tuple(streams or []), now))
        return True

    def set_source_status(self, *a, **k):
        pass

    def close(self):
        pass


class FakeTranslator:
    """假翻译器：可配置成功/失败（替代在线翻译）。"""

    def __init__(self, error: Exception | None = None):
        self.error = error

    def translate_alert(self, alert: Alert) -> Alert:
        if self.error is not None:
            raise self.error
        return replace(alert, title=f"中文标题 {alert.event_id}",
                       translation_status=STATUS_TRANSLATED)


class FakeSummarizer:
    """假概括器：可配置成功/失败（替代 AI 概述）。"""

    def __init__(self, error: Exception | None = None):
        self.error = error
        self.configured = True

    def is_configured(self) -> bool:
        return self.configured

    def summarize_alert(self, alert: Alert) -> Alert:
        if self.error is not None:
            raise self.error
        return replace(alert, title=f"AI 标题 {alert.event_id}", summary="AI 概述。",
                       summary_status="generated")


class _RecordingThread:
    """threading.Thread 替身：记录 (target, args)，start() 不真正启动线程。"""

    started: list = []

    def __init__(self, target=None, args=(), **kw):
        self.daemon = True
        self._target = target
        self._args = args

    def start(self):
        _RecordingThread.started.append((self._target, self._args))


def make_alert(event_id: str) -> Alert:
    return Alert(event_id=event_id, title=f"标题 {event_id}", summary="测试摘要。",
                 domain="general", status="verified", origin_count=2,
                 origin_names=["Wire"], reason_key="first",
                 reason_text="首次达到推送条件", streams=["general"],
                 latest_at=1000.0, demo=True,
                 detail_url="https://news.test/report")


def _make_app(clock: FakeClock, translator=None, summarizer=None):
    """构造覆盖提醒展示队列所需状态的最小 app（show_card / store 为替身）。"""
    app = SentinelApp.__new__(SentinelApp)
    app._closing = False
    app.alert_gate = AlertSerialGate()
    app.last_alert = None
    app.card = None
    app.card_hide_job = None
    app._alert_queue = deque()
    app._alert_preparing = False
    app._pending_alert = None
    app._pending_hide_job = None
    app._card_shown_at = None
    app.root = FakeRoot()
    app.settings = make_settings()
    app.tray = None
    app.tab = None
    app.history_win = None
    app.settings_win = None
    app.wizard_win = None
    app.submit_win = None
    app._exit_watchdog = None
    app.stop_event = threading.Event()
    app.ui_queue = queue.Queue()
    app.source_states: dict[str, bool] = {}
    app.translator = translator or FakeTranslator()
    app.summarizer = summarizer or FakeSummarizer()
    app.store = FakeStore()
    shown: list[Alert] = []

    def fake_show_card(alert: Alert) -> None:
        # 模拟真实 show_card 的状态职责：先销毁旧卡片，再登记新卡片与展示时刻
        # （monotonic），并注册 auto_hide 自动隐藏任务——便于验证互不误取消。
        app._hide_card()
        app.card = FakeCard()
        app._card_shown_at = clock()
        app.card_hide_job = app.root.after(
            max(3, int(app.settings.auto_hide_seconds)) * 1000, app._hide_card)
        shown.append(alert)

    app.show_card = fake_show_card
    return app, shown


class AlertPresentationTests(unittest.TestCase):
    """严格 FIFO：不丢弃、不覆盖、单 flight、弹出成功才进入已推送。"""

    def setUp(self):
        self.clock = FakeClock()
        self.app, self.shown = _make_app(self.clock)
        self.root = self.app.root
        self.gate = self.app.alert_gate
        # 新实现读 time.monotonic 判断最短展示时长；换为可控时钟（确定性）。
        fake_time = types.SimpleNamespace(monotonic=self.clock, time=real_time.time)
        mock.patch("news_sentinel.ui.time", fake_time).start()
        self.addCleanup(mock.patch.stopall)
        _RecordingThread.started = []
        patcher = mock.patch("news_sentinel.ui.threading.Thread", _RecordingThread)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ---- 工具 ----
    def _deliver_pipeline_result(self, alerts) -> int:
        """经 _on_pipeline_result 投递同批提醒，返回新启动的后台准备条数。"""
        before = len(_RecordingThread.started)
        self.app._on_pipeline_result(ProcessResult(alerts=list(alerts)))
        return len(_RecordingThread.started) - before

    def _deliver_ready(self, serial: int, alert: Alert) -> None:
        """手动投递一条 alert_ready 并经 _poll 处理（锁定展示入口）。"""
        self.app.ui_queue.put(("alert_ready", serial, alert))
        self.app._poll()

    def _run_next_flight(self):
        """同步执行最早启动的一条后台准备：worker 投递 alert_ready 后经 _poll 展示。"""
        target, args = _RecordingThread.started.pop(0)
        target(*args)
        self.app._poll()

    def _pending_registrations(self) -> list[tuple[int, object]]:
        return [entry for entry in self.root.after_calls
                if entry[1] == self.app._show_pending_alert]

    def _show_first(self) -> Alert:
        """经完整队列流程展示第一条（t=0），返回原始 Alert。"""
        alert1 = make_alert("ev-1")
        self.assertEqual(self._deliver_pipeline_result([alert1]), 1,
                         "同批只启动一条后台准备（单 flight）")
        self._run_next_flight()
        self.assertEqual([a.event_id for a in self.shown], ["ev-1"])
        return alert1

    # ---- 单 flight + 同批多条不丢弃 ----
    def test_same_batch_alerts_all_queued_single_flight(self):
        alerts = [make_alert("ev-1"), make_alert("ev-2"), make_alert("ev-3")]
        self.assertEqual(self._deliver_pipeline_result(alerts), 1,
                         "同一时刻最多一条执行翻译→AI 概述")
        # 队列按 FIFO 保留其余两条，serial 按列表顺序连续派发
        self.assertEqual([a.event_id for _s, a in self.app._alert_queue],
                         ["ev-2", "ev-3"], "同批其余提醒必须全部入队，不得只取最后一条")
        self.assertEqual(self.gate.latest, 3, "每条提醒按顺序各分配一个 serial")

    def test_batch_of_three_presented_in_strict_fifo_order(self):
        """同批 3 条提醒最终严格按 ev-1→ev-2→ev-3 全部展示并提交已推送。"""
        alerts = [make_alert("ev-1"), make_alert("ev-2"), make_alert("ev-3")]
        self._deliver_pipeline_result(alerts)
        # 第 1 条：准备 → 展示；展示成功后才启动第 2 条准备（翻译/概述不并发）。
        self._run_next_flight()
        self.assertEqual([a.event_id for a in self.shown], ["ev-1"])
        self.assertEqual(len(_RecordingThread.started), 1,
                         "第 2 条必须在第 1 条实际展示之后才开始准备")
        # 第 2 条：距第 1 条展示 0 秒 < 5 秒 → 唯一 pending；期间不得启动下一条准备。
        self._run_next_flight()
        self.assertEqual([a.event_id for a in self.shown], ["ev-1"])
        self.assertEqual(self.app._pending_alert[1].event_id, "ev-2")
        self.assertEqual(len(_RecordingThread.started), 0,
                         "等待 pending 展示期间不得启动下一条后台准备")
        # 第 3 条未准备（单 flight），只能留在队列等待，绝不覆盖 pending。
        self.assertEqual(self.app._pending_alert[1].event_id, "ev-2")
        self.assertEqual([a.event_id for _s, a in self.app._alert_queue], ["ev-3"])
        self.assertEqual(len(self._pending_registrations()), 1,
                         "等待期间不得新增计时器")
        self.assertEqual(len(_RecordingThread.started), 0)
        # pending 到期 → 展示 ev-2 → 队列推进 → ev-3 准备 → 展示。
        self.clock.advance(5.0)
        self.root.fire(self.app._pending_hide_job)
        self.assertEqual([a.event_id for a in self.shown], ["ev-1", "ev-2"])
        self.assertEqual(len(_RecordingThread.started), 1,
                         "第 3 条准备必须在 ev-2 实际展示之后")
        self._run_next_flight()
        self.clock.advance(5.0)
        self.root.fire(self.app._pending_hide_job)
        self.assertEqual([a.event_id for a in self.shown], ["ev-1", "ev-2", "ev-3"],
                         "三条提醒必须依序全部展示，第三条不得覆盖 pending")
        # 实际展示顺序与“已推送”提交顺序一致。
        self.assertEqual([row[0] for row in self.app.store.presented],
                         ["ev-1", "ev-2", "ev-3"])
        self.assertEqual([a.event_id for a in self.shown],
                         [row[0] for row in self.app.store.presented])
        self.assertEqual([row[1] for row in self.app.store.presented],
                         ["first", "first", "first"], "提交原因必须来自 Alert")
        self.assertEqual([row[3] for row in self.app.store.presented],
                         [("general",), ("general",), ("general",)],
                         "提交通道必须来自 Alert")

    def test_translation_and_summary_errors_still_present_and_commit(self):
        """翻译与概述同时异常：降级展示不丢提醒，最终仍提交已推送。"""
        self.app, self.shown = _make_app(
            self.clock,
            translator=FakeTranslator(error=RuntimeError("translation down")),
            summarizer=FakeSummarizer(error=SummaryError("model down")))
        self.root = self.app.root
        alert = make_alert("ev-1")
        self.app._on_pipeline_result(ProcessResult(alerts=[alert]))
        self._run_next_flight()
        self.assertEqual([a.event_id for a in self.shown], ["ev-1"],
                         "翻译/概述异常必须降级展示，提醒绝不消失")
        self.assertEqual(self.shown[0].translation_status, STATUS_FAILED)
        self.assertEqual(self.shown[0].summary_status, SUMMARY_STATUS_FALLBACK)
        self.assertEqual(len(self.app.store.presented), 1, "降级展示后仍提交已推送")
        self.assertEqual(self.app.store.presented[0][0], "ev-1")

    # ---- 串行号只作标识：不再有过期丢弃 ----
    def test_old_serial_still_shown_fifo_not_dropped(self):
        s1 = self.gate.dispatch()
        s2 = self.gate.dispatch()  # 更新 serial 已派发
        old = make_alert("ev-old")
        self._deliver_ready(s1, old)
        self.assertEqual([a.event_id for a in self.shown], ["ev-old"],
                         "旧 serial 必须照常展示，不得按过期丢弃")
        fresh = make_alert("ev-new")
        self._deliver_ready(s2, fresh)
        # 首条展示 0 秒 < 5 秒 → 第二条进入唯一 pending，到期依序展示。
        self.assertEqual(self.app._pending_alert, (s2, fresh),
                         "第二条不得覆盖或丢弃，应进入 pending 等待")
        self.clock.advance(5.0)
        self.root.fire(self.app._pending_hide_job)
        self.assertEqual([a.event_id for a in self.shown], ["ev-old", "ev-new"],
                         "两条都必须展示（FIFO 不丢弃）")

    # ---- 最短展示时长 + 唯一 pending + 队列留置 ----
    def test_second_alert_within_min_display_defers_to_single_pending(self):
        self._show_first()
        self.clock.advance(2.0)  # 展示 2 秒 < 5 秒
        alert2 = make_alert("ev-2")
        s2 = self.gate.dispatch()
        self._deliver_ready(s2, alert2)
        self.assertEqual([a.event_id for a in self.shown], ["ev-1"],
                         "5 秒内第二条不得立即替换当前卡片")
        self.assertEqual(self.app._pending_alert, (s2, alert2))
        self.assertIsNotNone(self.app._pending_hide_job)
        self.assertEqual(len(self._pending_registrations()), 1,
                         "必须恰好注册一个 pending 计时器")
        remaining_ms = next(ms for ms, f in self._pending_registrations())
        self.assertEqual(remaining_ms, 3000, "到期时间应为剩余最短展示时长（5s-2s）")

    def test_third_and_fourth_stay_in_queue_never_overwrite_pending(self):
        self._show_first()
        self.clock.advance(2.0)
        alert2 = make_alert("ev-2")
        s2 = self.gate.dispatch()
        self._deliver_ready(s2, alert2)
        job = self.app._pending_hide_job
        # 第三、四条：等待 pending 展示期间只能留在队列。
        self._deliver_ready(self.gate.dispatch(), make_alert("ev-3"))
        self._deliver_ready(self.gate.dispatch(), make_alert("ev-4"))
        self.assertEqual(self.app._pending_alert, (s2, alert2),
                         "pending 不得被后续提醒覆盖")
        self.assertEqual([a.event_id for _s, a in self.app._alert_queue],
                         ["ev-3", "ev-4"], "第三、四条必须留在队列按 FIFO 等待")
        self.assertEqual(self.app._pending_hide_job, job, "不得新增计时器")
        self.assertEqual(len(self._pending_registrations()), 1)
        self.assertEqual(len(_RecordingThread.started), 0,
                         "等待 pending 展示期间不得启动下一条后台准备")
        # pending 到期依序推进：ev-2 展示 → ev-3 准备 → 展示 → ev-4。
        self.clock.advance(3.0)
        self.root.fire(job)
        self.assertEqual([a.event_id for a in self.shown], ["ev-1", "ev-2"])
        self.assertEqual([a.event_id for _s, a in self.app._alert_queue], ["ev-4"],
                         "ev-2 展示后应立即启动 ev-3 准备（弹出即离队）")
        self.assertEqual(len(_RecordingThread.started), 1)
        self._run_next_flight()  # ev-3 就绪，距 ev-2 展示 0 秒 < 5 秒 → pending
        self.assertEqual(self.app._pending_alert[1].event_id, "ev-3")
        self.clock.advance(5.0)
        self.root.fire(self.app._pending_hide_job)  # ev-3 展示 → 启动 ev-4 准备
        self.clock.advance(5.0)  # ev-3 卡片已展示满 5 秒 → ev-4 可立即展示
        self._run_next_flight()
        self.assertEqual([a.event_id for a in self.shown],
                         ["ev-1", "ev-2", "ev-3", "ev-4"],
                         "队列依序推进，四条全部展示且不覆盖、不丢弃")
        self.assertEqual([row[0] for row in self.app.store.presented],
                         ["ev-1", "ev-2", "ev-3", "ev-4"],
                         "实际展示顺序与已推送提交顺序一致")

    def test_full_display_elapsed_with_pending_defers_and_never_drops(self):
        """已有 pending 时，即使当前卡片已满 5 秒，后续 ready 也必须等待且不丢弃。

        回归锁定：t=6（当前卡片已展示满最短时长）到达的 ev-3 不得取消/覆盖
        ev-2 的唯一 pending，也不得立即替换展示；只能按 serial 回队列等待，
        待 ev-2 实际展示后再依序准备并展示，全程无提醒丢失。
        """
        self._show_first()  # t=0：ev-1 实际展示
        self.clock.advance(2.0)
        alert2 = make_alert("ev-2")
        s2 = self.gate.dispatch()
        self._deliver_ready(s2, alert2)  # t=2：ev-2 进入唯一 pending（t=5 到期）
        self.assertEqual(self.app._pending_alert, (s2, alert2))
        stale_job = self.app._pending_hide_job
        self.clock.advance(4.0)  # t=6：当前卡片已展示 6 秒 ≥ 5 秒
        alert3 = make_alert("ev-3")
        s3 = self.gate.dispatch()
        self._deliver_ready(s3, alert3)
        self.assertEqual([a.event_id for a in self.shown], ["ev-1"],
                         "已有 pending 时后续 ready 不得立即替换展示")
        self.assertEqual(self.app._pending_alert, (s2, alert2),
                         "pending 不得被满时长的后续 ready 取消或覆盖")
        self.assertEqual([a.event_id for _s, a in self.app._alert_queue],
                         ["ev-3"], "后续 ready 必须按 FIFO 回队列等待")
        self.assertNotIn(stale_job, self.root.cancelled,
                         "正常展示路径不得取消已有 pending 计时器")
        self.assertIs(self.app._pending_hide_job, stale_job,
                      "pending 计时器必须保持不变")
        self.assertEqual(len(self._pending_registrations()), 1,
                         "等待期间不得新增计时器")
        self.assertEqual(len(_RecordingThread.started), 0,
                         "等待 pending 展示期间不得启动下一条后台准备")
        # 手动触发原 pending 到期：ev-2 实际展示，随后才启动 ev-3 的后台准备。
        self.assertIn(stale_job, self.root.jobs,
                      "原 pending 计时器必须仍存活（未被取消）")
        self.clock.advance(3.0)  # 原定 t=5 到期（手动 fire 模拟，绝不真实等待）
        self.root.fire(stale_job)
        self.assertEqual([a.event_id for a in self.shown], ["ev-1", "ev-2"])
        self.assertEqual(len(_RecordingThread.started), 1,
                         "ev-2 实际展示后才启动 ev-3 的后台准备")
        # ev-3 就绪：距 ev-2 展示 0 秒 < 5 秒 → 进入新的唯一 pending。
        self._run_next_flight()
        self.assertEqual(self.app._pending_alert[1].event_id, "ev-3")
        self.assertEqual([a.event_id for _s, a in self.app._alert_queue], [],
                         "ev-3 就绪后队列清空，无提醒滞留")
        self.clock.advance(5.0)
        self.root.fire(self.app._pending_hide_job)  # ev-3 展示
        self.assertEqual([a.event_id for a in self.shown],
                         ["ev-1", "ev-2", "ev-3"],
                         "三条提醒必须依序全部展示，无提醒丢失")
        self.assertEqual([row[0] for row in self.app.store.presented],
                         ["ev-1", "ev-2", "ev-3"],
                         "实际展示顺序与已推送提交顺序严格一致")

    # ---- 隐藏/关闭不误取消 pending 与队列 ----
    def test_auto_hide_keeps_pending_alert_and_queue(self):
        self._show_first()
        self.clock.advance(2.0)
        alert2 = make_alert("ev-2")
        s2 = self.gate.dispatch()
        self._deliver_ready(s2, alert2)
        pending_job = self.app._pending_hide_job
        card = self.app.card
        self.root.fire(self.app.card_hide_job)  # 自动隐藏到期（手动关闭走同一 _hide_card）
        self.assertTrue(card.destroyed)
        self.assertIsNone(self.app.card)
        self.assertIsNone(self.app.card_hide_job)
        self.assertIn(pending_job, self.root.jobs, "隐藏当前卡片不得误取消 pending 提醒")
        self.assertEqual(self.app._pending_alert, (s2, alert2))
        self.clock.advance(3.0)  # t=5 到期
        self.root.fire(pending_job)
        self.assertEqual([a.event_id for a in self.shown], ["ev-1", "ev-2"],
                         "pending 到期即使没有旧卡片也可正常展示")

    # ---- 展示失败：不提交已推送，队列后续仍可展示 ----
    def test_show_card_failure_not_presented_and_queue_continues(self):
        app, shown = _make_app(self.clock)
        self.app, self.shown = app, shown
        self.root = app.root

        def flaky_show_card(alert):
            if alert.event_id == "ev-2":
                raise RuntimeError("simulated card failure")
            app._hide_card()
            app.card = FakeCard()
            app._card_shown_at = self.clock()
            app.card_hide_job = app.root.after(12000, app._hide_card)
            shown.append(alert)

        app.show_card = flaky_show_card
        alert1 = make_alert("ev-1")
        app._on_pipeline_result(ProcessResult(alerts=[alert1, make_alert("ev-2"),
                                                      make_alert("ev-3")]))
        self._run_next_flight()
        self.assertEqual([a.event_id for a in shown], ["ev-1"])
        self.clock.advance(6.0)
        self._run_next_flight()
        self.assertEqual([a.event_id for a in shown], ["ev-1"],
                         "show_card 抛异常时不得展示")
        self.assertEqual([row[0] for row in app.store.presented], ["ev-1"],
                         "展示失败不得提交已推送（不伪造展示时间）")
        self.assertEqual(app.last_alert.event_id, "ev-1",
                         "last_alert 不得被失败展示改写")
        # 队列恢复处理能力：后续 ev-3 仍可正常展示并提交。
        self._run_next_flight()
        self.assertEqual([a.event_id for a in shown], ["ev-1", "ev-3"],
                         "失败处理后队列后续项仍可展示")
        self.assertEqual([row[0] for row in app.store.presented], ["ev-1", "ev-3"])

    def test_present_commits_store_only_after_show_card_returns(self):
        """提交必须发生在 show_card 正常返回之后（顺序固定）。"""
        app, shown = _make_app(self.clock)
        self.app, self.shown = app, shown
        self.root = app.root
        calls: list[str] = []
        original_present = app.store.mark_alert_presented

        def record_present(*a, **k):
            calls.append("presented")
            return original_present(*a, **k)

        def record_show(alert):
            calls.append("show")
            app._hide_card()
            app.card = FakeCard()
            app._card_shown_at = self.clock()
            app.card_hide_job = app.root.after(12000, app._hide_card)
            shown.append(alert)

        app.show_card = record_show
        app.store.mark_alert_presented = record_present
        alert = make_alert("ev-1")
        app._on_pipeline_result(ProcessResult(alerts=[alert]))
        self._run_next_flight()
        self.assertEqual(calls, ["show", "presented"],
                         "必须先 show_card 正常返回，再提交已推送")

    # ---- 生命周期 ----
    def test_shutdown_cancels_pending_clears_queue_and_never_marks_presented(self):
        self._show_first()
        self.clock.advance(2.0)
        alert2 = make_alert("ev-2")
        s2 = self.gate.dispatch()
        self._deliver_ready(s2, alert2)
        # 队列里再放一条未展示提醒
        queued = make_alert("ev-3")
        self.app._alert_queue.append((self.gate.dispatch(), queued))
        pending_job = self.app._pending_hide_job
        with mock.patch("news_sentinel.ui.tray_mod.arm_exit_watchdog",
                        return_value=object()):
            self.app.shutdown()
        self.assertIn(pending_job, self.root.cancelled,
                      "shutdown 必须显式取消 pending after job")
        self.assertNotIn(pending_job, self.root.jobs)
        self.assertIsNone(self.app._pending_alert, "shutdown 必须清空 pending")
        self.assertIsNone(self.app._pending_hide_job)
        self.assertEqual(len(self.app._alert_queue), 0, "shutdown 必须清空未展示队列")
        self.assertFalse(self.app._alert_preparing)
        self.assertEqual([row[0] for row in self.app.store.presented], ["ev-1"],
                         "shutdown 不得把 pending/队列中未展示项标为已推送")
        self.assertTrue(self.app._closing)


if __name__ == "__main__":
    unittest.main()
