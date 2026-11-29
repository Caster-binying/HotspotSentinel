"""手动检索推送测试：SentinelApp.push_submission_match（v1.0.2 排队语义）。

- 按 event_id 找事件，用 pipeline.compute_origins + _build_alert 构造 Alert；
  reason_key=manual_submission、streams=[interest]、reason_text 带“标题相似度”；
- Alert 保留原事件 status/tags/detail_url/source_material，不伪造；
- 排队时只经 mark_alert_pending 标记 alert_pending 并记录 alert_queued 时间线，
  绝不提前写 alerted/last_alert_* 或 kind='alert'；实际展示成功（经
  Store.mark_alert_presented，与界面弹出同一提交方法）后才进入“已推送”；
- 实际投递复用 _on_pipeline_result（统一 FIFO 队列 + 后台线程异步翻译/摘要，
  主线程不同步联网；用 mock Thread 捕获目标函数，不真正启动线程）；
- event_id 不存在返回 False；核验状态/评分不被修改；
- 显式手动推送继续绕过暂停/muted/门槛的原语义。

全部离线：真实 SQLite（:memory:）+ 真实 Pipeline + fake 翻译/概括。
"""
from __future__ import annotations

import queue
import unittest
from types import SimpleNamespace
from unittest import mock

from news_sentinel.models import Alert, EventState, ProcessResult
from news_sentinel.storage import Store
from news_sentinel.ui import AlertSerialGate, SentinelApp
from tests.helpers import FakeClock, make_article, make_pipeline


def make_event_with_article(store, event_id="ev-push",
                            title="Quantum breakthrough announced",
                            url="https://x.com/push-1", status="verified",
                            tags=("量子计算",)) -> EventState:
    art = make_article("s_official", url, title, summary="New qubit result.")
    art.origin_id = "org-s-official"
    art.origin_name = "Test Official Agency（S）"
    art.origin_grade = "S"
    art.origin_local = False
    ev = EventState(event_id=event_id, title=title, summary="New qubit result.",
                    status=status, tags=list(tags))
    ev.articles.append(art)
    store.upsert_event(ev)
    store.insert_article(art)
    store.attach_event(art.article_id, event_id)
    return ev


class FakeTranslator:
    def __init__(self):
        self.calls: list[Alert] = []

    def translate_alert(self, alert: Alert) -> Alert:
        self.calls.append(alert)
        return alert


class FakeSummarizer:
    def __init__(self):
        self.calls: list[Alert] = []

    def is_configured(self) -> bool:
        return True

    def summarize_alert(self, alert: Alert) -> Alert:
        self.calls.append(alert)
        return alert


class _FakeThread:
    """捕获 threading.Thread 目标，不真正启动（主线程绝不同步联网）。"""

    captured: dict = {}

    def __init__(self, target=None, args=(), **kw):
        _FakeThread.captured["target"] = target
        _FakeThread.captured["args"] = args
        self.daemon = True

    def start(self):
        _FakeThread.captured["started"] = True


def drain(q: queue.Queue) -> list:
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


class PushSubmissionMatchTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.pipeline = make_pipeline(self.store, FakeClock())
        self.event = make_event_with_article(self.store)
        self.app = SentinelApp.__new__(SentinelApp)
        self.app.store = self.store
        self.app.pipeline = self.pipeline
        self.app.history_win = None
        self.app.alert_gate = AlertSerialGate()
        self.app.ui_queue = queue.Queue()
        self.app.translator = FakeTranslator()
        self.app.summarizer = FakeSummarizer()
        _FakeThread.captured = {}

    def _push(self, *args, **kw) -> bool:
        with mock.patch("news_sentinel.ui.threading.Thread", _FakeThread):
            return self.app.push_submission_match(*args, **kw)

    def test_push_queues_only_pending_until_actually_presented(self):
        """排队时仅 alert_pending；实际展示成功（mark_alert_presented）才进入已推送。"""
        self.assertTrue(self._push("ev-push", 0.9))
        ev = {e.event_id: e for e in self.store.load_events()}["ev-push"]
        self.assertTrue(ev.alert_pending, "手动推送排队时必须标记 alert_pending")
        self.assertFalse(ev.alerted, "排队（未实际弹出）不得提前计入已推送")
        self.assertIsNone(ev.last_alert_at)
        self.assertIsNone(ev.last_alert_reason)
        self.assertEqual(ev.last_streams, [])
        timeline = self.store.load_timeline("ev-push")
        kinds = [k for _ts, k, _d in timeline]
        self.assertIn("alert_queued", kinds)
        self.assertNotIn("alert", kinds, "排队阶段不得产生实际展示 timeline")
        detail = next(d for _ts, k, d in timeline if k == "alert_queued")
        self.assertIn("进入推送队列，等待展示", detail)
        self.assertIn("根据你提交的漏推新闻检索推送", detail)
        self.assertIn("兴趣(R)", detail)
        # 模拟实际展示成功（与 UI._present_alert 同一提交方法）：
        self.assertTrue(self.store.mark_alert_presented(
            "ev-push", "manual_submission",
            "根据你提交的漏推新闻检索推送（标题相似度 90%）", ["interest"], 2000.0))
        ev = {e.event_id: e for e in self.store.load_events()}["ev-push"]
        self.assertTrue(ev.alerted)
        self.assertFalse(ev.alert_pending)
        self.assertEqual(ev.last_alert_at, 2000.0)
        self.assertEqual(ev.last_alert_reason, "manual_submission")
        self.assertEqual(ev.last_streams, ["interest"])
        kinds = [k for _ts, k, _d in self.store.load_timeline("ev-push")]
        self.assertIn("alert", kinds, "实际展示成功后写入 kind='alert'")
        detail = next(d for _ts, k, d in self.store.load_timeline("ev-push")
                      if k == "alert")
        self.assertIn("提醒：根据你提交的漏推新闻检索推送", detail)
        self.assertIn("兴趣(R)", detail)

    def test_alert_fields_preserved_and_reuses_pipeline_result(self):
        self.assertTrue(self._push("ev-push", 0.863))
        self.assertTrue(_FakeThread.captured.get("started"),
                         "投递必须复用 _on_pipeline_result 的后台线程路径")
        # 主线程不同步调用翻译/概括
        self.assertEqual(self.app.translator.calls, [])
        self.assertEqual(self.app.summarizer.calls, [])
        # 后台线程目标执行后恰好一次 alert_ready，字段来自原事件
        _FakeThread.captured["target"](*_FakeThread.captured["args"])
        messages = drain(self.app.ui_queue)
        self.assertEqual(len(messages), 1)
        kind, serial, alert = messages[0]
        self.assertEqual(kind, "alert_ready")
        self.assertEqual(serial, 1)
        self.assertEqual(alert.event_id, "ev-push")
        self.assertEqual(alert.reason_key, "manual_submission")
        self.assertEqual(alert.reason_text, "根据你提交的漏推新闻检索推送（标题相似度 86%）")
        self.assertEqual(alert.streams, ["interest"])
        self.assertEqual(alert.status, "verified", "核验状态必须保留原事件值")
        self.assertEqual(alert.title, "Quantum breakthrough announced")
        self.assertEqual(alert.detail_url, "https://x.com/push-1")
        self.assertEqual(alert.tags, ["量子计算"])
        self.assertEqual(self.app.translator.calls, [alert],
                         "翻译走既有异步流程（fake 已被调用）")

    def test_push_without_score_omits_percentage(self):
        self.assertTrue(self._push("ev-push"))
        _FakeThread.captured["target"](*_FakeThread.captured["args"])
        alert = drain(self.app.ui_queue)[0][2]
        self.assertEqual(alert.reason_text, "根据你提交的漏推新闻检索推送")
        self.assertNotIn("相似度", alert.reason_text)

    def test_unknown_event_id_returns_false_without_side_effects(self):
        before = {e.event_id: e for e in self.store.load_events()}["ev-push"]
        with mock.patch("news_sentinel.ui.threading.Thread", _FakeThread):
            ok = self.app.push_submission_match("ev-missing", 0.9)
        self.assertFalse(ok)
        self.assertFalse(_FakeThread.captured.get("started", False),
                         "未找到事件时不得投递提醒")
        self.assertEqual(drain(self.app.ui_queue), [])
        after = {e.event_id: e for e in self.store.load_events()}["ev-push"]
        self.assertEqual((after.alerted, after.last_alert_reason, after.last_streams,
                          after.alert_pending),
                         (before.alerted, before.last_alert_reason, before.last_streams,
                          before.alert_pending))

    def test_push_does_not_change_verification_status_or_scores(self):
        self.assertTrue(self._push("ev-push", 0.9))
        ev = {e.event_id: e for e in self.store.load_events()}["ev-push"]
        self.assertEqual(ev.status, "verified")
        self.assertEqual((ev.scores_h, ev.scores_i, ev.scores_r), (0.0, 0.0, 0.0))

    def test_push_bypasses_pause_and_muted(self):
        """显式请求的检索推送不受全局暂停/事件 muted 限制。"""
        ev = {e.event_id: e for e in self.store.load_events()}["ev-push"]
        ev.muted = True
        self.store.upsert_event(ev)
        self.assertTrue(self._push("ev-push", 0.9))
        self.assertTrue(_FakeThread.captured.get("started"))


if __name__ == "__main__":
    unittest.main()
