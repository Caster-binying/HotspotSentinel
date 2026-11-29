"""配置恢复后的历史打标回归测试：reset_tag_attempts、retry_failed_tags
（fake tagger 恢复标签并持久化、失败不重复占用名额、分批）、FetchWorker
恢复批次语义、模型配置指纹触发（无效配置不触发、恢复有效触发、配置未
变化不重复触发）。

全部离线（fake tagger / :memory: Store / 无真实 GUI），不访问网络。
"""
from __future__ import annotations

import os
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from news_sentinel.model_client import ModelClient, ModelConfig
from news_sentinel.models import EventState
from news_sentinel.pipeline import Pipeline
from news_sentinel.scoring import Scorer, default_scoring_dict
from news_sentinel.sources import SourceRegistry
from news_sentinel.storage import Store
from news_sentinel.summarization import DeepSeekFlashSummarizer
from news_sentinel.ui import FetchWorker, SentinelApp
from tests.helpers import FakeClock, make_settings, test_registry_dict


class _FakeTagger:
    """成功返回固定标签的 fake 打标器（记录调用次数）。"""

    def __init__(self, tags):
        self.tags = list(tags)
        self.calls = 0

    def tag_texts(self, title, texts):
        self.calls += 1
        return list(self.tags)


class _BrokenTagger:
    """模拟模型不可用：每次打标都失败（记录调用次数）。"""

    def __init__(self):
        self.calls = 0

    def tag_texts(self, title, texts):
        self.calls += 1
        raise RuntimeError("model unavailable")


class ResetTagAttemptsTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)

    def test_reset_only_untagged_events(self):
        failed = EventState(event_id="ev-failed", title="无标签失败事件", tag_attempts=3)
        tagged = EventState(event_id="ev-tagged", title="已带标签事件",
                            tags=["量子计算"], tag_attempts=2)
        clean = EventState(event_id="ev-clean", title="无标签零计数事件", tag_attempts=0)
        for ev in (failed, tagged, clean):
            self.store.upsert_event(ev)
        reset = self.store.reset_tag_attempts()
        self.assertEqual(reset, 1, "只有无标签且计数非零的事件被重置")
        by_id = {ev.event_id: ev for ev in self.store.load_events()}
        self.assertEqual(by_id["ev-failed"].tag_attempts, 0)
        self.assertEqual(by_id["ev-tagged"].tag_attempts, 2, "已带标签事件不受影响")
        self.assertEqual(by_id["ev-clean"].tag_attempts, 0)
        # 幂等：再次重置无变化。
        self.assertEqual(self.store.reset_tag_attempts(), 0)


class RetryFailedTagsTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.registry = SourceRegistry.from_dict(test_registry_dict())
        self.scorer = Scorer(default_scoring_dict())
        self.clock = FakeClock()

    def _pipeline(self, tagger) -> Pipeline:
        return Pipeline(self.store, self.registry, self.scorer,
                        lambda: make_settings(), clock=self.clock, tagger=tagger)

    def _add_untagged_event(self, event_id: str, attempts: int = 0) -> None:
        ev = EventState(event_id=event_id, title=f"历史事件 {event_id}",
                        summary="历史摘要。", tag_attempts=attempts,
                        scores_h=11.0, scores_i=22.0, scores_r=33.0)
        self.store.upsert_event(ev)

    def test_retry_restores_tags_and_persists_without_alert(self):
        self._add_untagged_event("ev-a")
        tagger = _FakeTagger(["量子计算"])
        remaining = self._pipeline(tagger).retry_failed_tags(limit=50)
        self.assertEqual(remaining, 0, "恢复完成后无剩余")
        self.assertEqual(tagger.calls, 1, "事件只打标一次")
        events = self.store.load_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].tags, ["量子计算"], "恢复的标签必须持久化")
        self.assertFalse(events[0].alerted, "恢复只补标签，不生成/补弹历史提醒")
        self.assertEqual(events[0].tag_attempts, 0)
        self.assertEqual((events[0].scores_h, events[0].scores_i, events[0].scores_r),
                         (11.0, 22.0, 33.0), "恢复不重新评分")

    def test_failed_event_not_retried_in_same_recovery_session(self):
        self._add_untagged_event("ev-b")
        broken = _BrokenTagger()
        pipeline = self._pipeline(broken)
        self.assertEqual(pipeline.retry_failed_tags(limit=50), 0,
                         "失败事件计数后不再计入剩余")
        self.assertEqual(broken.calls, 1)
        events = self.store.load_events()
        self.assertEqual(events[0].tags, [])
        self.assertEqual(events[0].tag_attempts, 1, "失败只计数和记录")
        # 同一恢复轮次内继续调用：失败事件不再占用名额、不再重复调用打标器。
        self.assertEqual(pipeline.retry_failed_tags(limit=50), 0)
        self.assertEqual(broken.calls, 1, "失败事件不得在同一恢复轮次反复调用")

    def test_batch_limit_processes_in_batches(self):
        for eid in ("ev-1", "ev-2", "ev-3"):
            self._add_untagged_event(eid)
        tagger = _FakeTagger(["标签"])
        pipeline = self._pipeline(tagger)
        remaining = pipeline.retry_failed_tags(limit=2)
        self.assertEqual(remaining, 1, "第一批只处理 limit 条，返回剩余数量")
        self.assertEqual(tagger.calls, 2)
        remaining = pipeline.retry_failed_tags(limit=2)
        self.assertEqual(remaining, 0, "第二批处理完剩余事件")
        self.assertEqual(tagger.calls, 3)
        self.assertEqual([ev.tags for ev in self.store.load_events()],
                         [["标签"]] * 3)

    def test_no_tagger_returns_zero(self):
        self._add_untagged_event("ev-c")
        pipeline = Pipeline(self.store, self.registry, self.scorer,
                            lambda: make_settings(), clock=self.clock, tagger=None)
        self.assertEqual(pipeline.retry_failed_tags(limit=50), 0,
                         "tagger 不可用时无从恢复，返回 0 以免 worker 无限重试")


class _RecoveryPipeline:
    """假流水线：按序返回 retry_failed_tags 的剩余数量。"""

    def __init__(self, results):
        self.results = list(results)
        self.calls: list[int] = []

    def retry_failed_tags(self, limit=50):
        self.calls.append(limit)
        return self.results.pop(0) if self.results else 0


class FetchWorkerRecoveryTests(unittest.TestCase):
    def _worker(self, recovery_event) -> FetchWorker:
        registry = SourceRegistry.from_dict(test_registry_dict())
        return FetchWorker(registry, Path("unused-settings.json"), queue.Queue(),
                           threading.Event(), tag_recovery_event=recovery_event)

    def test_recovery_batch_runs_until_zero_then_clears(self):
        event = threading.Event()
        event.set()
        worker = self._worker(event)
        pipeline = _RecoveryPipeline([2, 0])
        worker._maybe_retry_tags(pipeline)
        self.assertTrue(event.is_set(), "仍有剩余时保持恢复事件")
        worker._maybe_retry_tags(pipeline)
        self.assertFalse(event.is_set(), "返回 0 后才清除恢复事件")
        self.assertEqual(pipeline.calls, [50, 50], "每轮最多一批 limit=50")

    def test_recovery_skipped_without_event_or_pipeline(self):
        event = threading.Event()
        event.set()
        worker = self._worker(event)
        pipeline = _RecoveryPipeline([])
        worker._maybe_retry_tags(None)
        self.assertEqual(pipeline.calls, [], "流水线不可用时不得尝试恢复")
        self.assertTrue(event.is_set(), "流水线不可用时不得清除恢复事件")
        event.clear()
        worker._maybe_retry_tags(pipeline)
        self.assertEqual(pipeline.calls, [], "恢复事件未置位时不得尝试恢复")

    def test_no_recovery_event_keeps_old_behavior(self):
        worker = FetchWorker(SourceRegistry.from_dict(test_registry_dict()),
                             Path("unused-settings.json"), queue.Queue(),
                             threading.Event())
        pipeline = _RecoveryPipeline([])
        worker._maybe_retry_tags(pipeline)
        self.assertEqual(pipeline.calls, [], "未注入恢复事件时保持旧行为")


class ModelFingerprintRecoveryTests(unittest.TestCase):
    """_rebuild_model_services 配置指纹：变化才触发，且不写日志/不联网。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store.upsert_event(EventState(event_id="ev-old", title="历史未打标事件",
                                           tag_attempts=3))
        self.env = {"SENTINEL_MODEL_API_KEY": "", "DEEPSEEK_API_KEY": ""}

    def _app(self, model_dict) -> SentinelApp:
        app = SentinelApp.__new__(SentinelApp)
        app.settings = make_settings(model=model_dict)
        app.model_client = ModelClient(ModelConfig.from_dict(model_dict))
        app.summarizer = DeepSeekFlashSummarizer(Path(self.tmp.name) / "summary_cache.json")
        app.store = self.store
        app._model_fingerprint = None
        app.tag_recovery_event = threading.Event()
        return app

    def test_valid_config_triggers_once_then_quiet(self):
        app = self._app(ModelConfig(provider="deepseek", api_key="k1").to_dict())
        with mock.patch.dict(os.environ, self.env):
            app._rebuild_model_services()
        self.assertTrue(app.tag_recovery_event.is_set(),
                        "初次有效启动触发一次历史恢复")
        self.assertEqual(app.store.load_events()[0].tag_attempts, 0,
                         "触发时重置历史无标签事件计数")
        self.assertIsInstance(app._model_fingerprint, tuple)
        app.tag_recovery_event.clear()
        with mock.patch.dict(os.environ, self.env):
            app._rebuild_model_services()
        self.assertFalse(app.tag_recovery_event.is_set(),
                         "配置未变化（如主题保存）不得重复触发")

    def test_key_change_retriggers_and_invalid_config_resets_quietly(self):
        app = self._app(ModelConfig(provider="deepseek", api_key="k1").to_dict())
        with mock.patch.dict(os.environ, self.env):
            app._rebuild_model_services()
        app.tag_recovery_event.clear()
        app.settings = make_settings(model=ModelConfig(provider="deepseek",
                                                       api_key="k2").to_dict())
        with mock.patch.dict(os.environ, self.env):
            app._rebuild_model_services()
        self.assertTrue(app.tag_recovery_event.is_set(), "key 变化应再次触发")
        # 转为无效配置：只更新指纹，不触发（也无从恢复）。
        app.tag_recovery_event.clear()
        app.settings = make_settings(model=ModelConfig(provider="custom").to_dict())
        with mock.patch.dict(os.environ, self.env):
            app._rebuild_model_services()
        self.assertFalse(app.tag_recovery_event.is_set(), "无效配置不触发恢复")
        self.assertIsNone(app._model_fingerprint, "无效配置同样更新指纹")
        # 恢复为有效配置后能再次触发。
        app.settings = make_settings(model=ModelConfig(provider="deepseek",
                                                       api_key="k2").to_dict())
        with mock.patch.dict(os.environ, self.env):
            app._rebuild_model_services()
        self.assertTrue(app.tag_recovery_event.is_set(),
                        "之后恢复有效配置应能再次触发")

    def test_fingerprint_never_logged(self):
        """指纹仅存内存：含 key 的组合不得写入任何日志（patch log + 内存形状）。"""
        app = self._app(ModelConfig(provider="deepseek", api_key="secret-key").to_dict())
        with mock.patch.dict(os.environ, self.env), \
                mock.patch("news_sentinel.ui.log") as fake_log:
            app._rebuild_model_services()
            # 汇总全部日志调用（方法名 + 位置/关键字参数），确认 key 从未出现。
            fragments = [repr(fake_log.mock_calls)]
            for name, args, kwargs in fake_log.mock_calls:
                fragments.append(name)
                fragments.extend(str(arg) for arg in args)
                fragments.extend(f"{k}={v!r}" for k, v in kwargs.items())
            logged = "\n".join(fragments)
        fp = app._model_fingerprint
        self.assertIn("secret-key", fp, "指纹按口径含 effective key（仅内存）")
        self.assertEqual(len(fp), 3, "指纹 = (chat URL, model, key)")
        self.assertNotIn("secret-key", logged,
                         "重建模型服务时 secret-key 不得出现在任何日志调用中")


if __name__ == "__main__":
    unittest.main()
