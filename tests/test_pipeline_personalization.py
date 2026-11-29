"""流水线个性化集成测试：打标前置、标签偏好驱动联合通道的 R 组成条件、
反馈改变后续推送、打标失败降级（不丢新闻、不阻塞推送）。

全部离线（fake tagger / 真实 Store :memory:），不访问网络。
v1.0.3 两条判决通道后，联合通道要求 I 与 R 同时达标；本文件目的是标签/R
反馈行为，故 setUp 的测试 settings 显式 thresholds={'I_push': 0} 固定满足
I 组成条件以隔离 R 行为；默认 I_push=80 的高 R 低 I 拦截由专门用例覆盖。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from news_sentinel.model_client import ModelClient, ModelConfig
from news_sentinel.preferences import (PersonalRelevance, PreferenceService,
                                       ProfileStore)
from news_sentinel.pipeline import Pipeline
from news_sentinel.scoring import Scorer, default_scoring_dict
from news_sentinel.sources import SourceRegistry
from news_sentinel.storage import Store
from news_sentinel.tags import TagRegistry, EventTagger
from tests.helpers import FakeClock, make_article, make_settings, test_registry_dict

TITLE = "Quantum lab releases new qubit chip"


class _FakeResp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self, n=-1):
        return self._payload if n < 0 else self._payload[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _BrokenTagger:
    """模拟模型不可用：每次打标都失败。"""

    def tag_texts(self, title, texts):
        raise RuntimeError("model unavailable")


class PipelinePersonalizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp_path = Path(self.tmp.name)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.clock = FakeClock()
        # 兴趣领域全部关闭：个性化兴趣流必须凭标签偏好独立达到门槛。
        # 联合通道中固定满足 I（I_push=0），使本文件的断言只反映 R 行为；
        # 生产默认 I_push=80 不得更改，默认阈值行为另用专门用例验证。
        self.settings = make_settings(
            interests={"ai": False, "radar": False, "military": False, "politics": False},
            thresholds={"I_push": 0})
        self.registry = SourceRegistry.from_dict(test_registry_dict())
        self.scorer = Scorer(default_scoring_dict())
        # 偏好：种子标签“量子计算”
        self.prefs = PreferenceService(
            ProfileStore(tmp_path / "prefs.json"),
            feedback_source=self.store.feedback_rows,
            submissions_source=self.store.submission_rows)
        self.prefs.add_tags(["量子计算"], role="seed")
        self.relevance = PersonalRelevance(self.prefs)
        # 打标器：注入 fake 模型响应，固定返回种子标签
        tag_content = json.dumps({"tags": ["量子计算"]}, ensure_ascii=False)
        body = json.dumps({"choices": [{"message": {"content": tag_content}}]},
                          ensure_ascii=False).encode("utf-8")
        client = ModelClient(ModelConfig(provider="deepseek", api_key="fake"),
                             opener=lambda request, timeout=None: _FakeResp(body),
                             sleeper=lambda _s: None)
        self.tag_registry = TagRegistry(tmp_path / "tags.json")
        self.tagger = EventTagger(client, self.tag_registry, tmp_path / "tag_cache.json")

    def _pipeline(self, tagger=None, relevance=None) -> Pipeline:
        return Pipeline(self.store, self.registry, self.scorer,
                        lambda: self.settings, clock=self.clock,
                        tagger=tagger, relevance=relevance)

    def test_tags_generated_before_decision_and_drive_interest_stream(self):
        """联合通道中固定满足 I（I_push=0）：兴趣领域全部关闭时，标签偏好
        独立达到 R 组成条件门槛。"""
        pipeline = self._pipeline(tagger=self.tagger, relevance=self.relevance)
        art = make_article("s_official", "https://x/q1", TITLE,
                           summary="The lab says the chip doubles qubit count.")
        result = pipeline.process([art])
        self.assertEqual(result.accepted, 1)
        self.assertEqual(len(result.alerts), 1, "首次提醒应产生")
        streams = result.alerts[0].streams
        self.assertIn("interest", streams,
                      "标签偏好应独立满足联合通道的 R 组成条件（旧固定领域全部关闭）")
        events = self.store.load_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].tags, ["量子计算"])
        self.assertEqual(events[0].scores_r, 100.0, "种子标签直接命中 R=100")
        kinds = [k for _ts, k, _d in self.store.load_timeline(events[0].event_id)]
        self.assertIn("tags", kinds, "打标应记录在事件时间线（推送决策前生成）")

    def test_dislike_feedback_lowers_subsequent_relevance(self):
        pipeline = self._pipeline(tagger=self.tagger, relevance=self.relevance)
        art1 = make_article("s_official", "https://x/q1", TITLE,
                            summary="First report on the chip.")
        pipeline.process([art1])
        events = self.store.load_events()
        event_id = events[0].event_id
        # 用户对推送卡片点“不感兴趣”：作用于该新闻全部标签
        self.store.set_feedback(event_id, -1, list(events[0].tags), source="card")
        # 相似新闻后续到达（同一事件聚类更新）：个性化 R 必须已被负反馈拉低
        art2 = make_article("s_lab", "https://x/q2", TITLE,
                            summary="Second report confirms the chip.",
                            published_at=FakeClock().now + 60)
        self.clock.advance(60)
        pipeline.process([art2])
        events = self.store.load_events()
        self.assertEqual(len(events), 1)
        self.assertAlmostEqual(events[0].scores_r, 60.0,
                               msg="负反馈后种子标签权重 0.6 → R=60")

    def test_dislike_blocks_interest_entry_for_new_unclustered_event(self):
        """决策级断言：点踩后，标题不同（不会聚类）但同标签的新事件不得进联合通道。

        第一条新闻凭标签偏好满足 R 组成条件进入联合通道；点踩后第二条由
        fake tagger 返回同一标签、但标题完全不同的新闻应保持观察池（R<70），
        不得再触发联合推送。
        """
        pipeline = self._pipeline(tagger=self.tagger, relevance=self.relevance)
        art1 = make_article("s_official", "https://x/q1", TITLE,
                            summary="The lab announces chip results 42.")
        result1 = pipeline.process([art1])
        self.assertEqual(len(result1.alerts), 1, "第一条应推送")
        self.assertIn("interest", result1.alerts[0].streams,
                      "旧固定领域全关闭，标签偏好应满足联合通道的 R 组成条件")
        events = self.store.load_events()
        self.assertEqual(len(events), 1)
        self.store.set_feedback(events[0].event_id, -1, list(events[0].tags),
                                source="card")
        # 标题明显不同（不会聚类到同一事件），fake tagger 仍返回同一标签。
        other_title = "Completely different municipal budget meeting notes"
        art2 = make_article("s_official", "https://x/other-1", other_title,
                            summary="Budget session approves plan 7.",
                            published_at=FakeClock().now + 60)
        self.clock.advance(60)
        result2 = pipeline.process([art2])
        events = self.store.load_events()
        self.assertEqual(len(events), 2, "不同标题不得聚类到已点踩事件")
        for alert in result2.alerts:
            self.assertNotIn("interest", alert.streams,
                             "点踩后同标签新事件不得再触发联合推送")
        second = next(ev for ev in events if ev.event_id != events[0].event_id)
        self.assertAlmostEqual(second.scores_r, 60.0)
        self.assertFalse(second.alerted, "负反馈后 R=60<70，第二条应留在观察池")

    def test_no_feedback_means_neutral(self):
        """无操作视为中性：只按先验评分，不作负面推断。"""
        pipeline = self._pipeline(tagger=self.tagger, relevance=self.relevance)
        pipeline.process([make_article("s_official", "https://x/q1", TITLE,
                                       summary="Chip report.")])
        events = self.store.load_events()
        self.assertEqual(len(self.store.feedback_rows()), 0)
        self.assertEqual(events[0].scores_r, 100.0)

    def test_default_i_threshold_blocks_seed_tag_when_importance_low(self):
        """默认 I_push=80：种子标签 R=100 但 I 不足时联合通道不推送（高 R 低 I 不推）。

        本用例使用独立 settings（生产默认阈值，不改 Preferences 算法），
        验证联合通道的 I 组成条件不被个性化 R 满足而绕过。
        """
        settings = make_settings(
            interests={"ai": False, "radar": False, "military": False, "politics": False})
        pipeline = Pipeline(self.store, self.registry, self.scorer,
                            lambda: settings, clock=self.clock,
                            tagger=self.tagger, relevance=self.relevance)
        art = make_article("s_official", "https://x/low-i", TITLE,
                           summary="The lab says the chip doubles qubit count.")
        result = pipeline.process([art])
        self.assertEqual(result.accepted, 1, "不推送不得丢新闻")
        self.assertEqual(len(result.alerts), 0, "R=100 但 I<80：联合通道不得推送")
        events = self.store.load_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].tags, ["量子计算"])
        self.assertEqual(events[0].scores_r, 100.0, "种子标签直接命中 R=100")
        self.assertLess(events[0].scores_i, 80.0, "本例必须确实低于 I 阈值")
        self.assertFalse(events[0].alerted)
        self.assertFalse(events[0].alert_pending)

    def test_tagger_failure_falls_back_to_legacy_behavior(self):
        """模型不可用：事件保持无标签、旧版行为继续、新闻照常入库。"""
        pipeline = self._pipeline(tagger=_BrokenTagger(), relevance=self.relevance)
        art = make_article("s_official", "https://x/q1", TITLE,
                           summary="Chip report with number 42.")
        result = pipeline.process([art])
        self.assertEqual(result.accepted, 1, "打标失败不得丢新闻")
        events = self.store.load_events()
        self.assertEqual(events[0].tags, [])
        self.assertEqual(events[0].tag_attempts, 1, "失败计数用于限制重试")
        # 兴趣领域全部关闭 + 无标签 → 无兴趣流（退回旧版门槛）
        if result.alerts:
            self.assertNotIn("interest", result.alerts[0].streams)

    def test_tag_attempts_stop_after_limit(self):
        pipeline = self._pipeline(tagger=_BrokenTagger(), relevance=self.relevance)
        for i in range(5):
            self.clock.advance(60)
            pipeline.process([make_article(
                "s_official", f"https://x/q{i}", TITLE,
                summary=f"Report {i} of the chip.",
                published_at=FakeClock().now + i * 60)])
        events = self.store.load_events()
        self.assertEqual(events[0].tag_attempts, 3, "打标重试达到上限后不再尝试")

    def test_relevance_none_keeps_legacy_rule(self):
        """未接入个性化服务时保持旧版行为（领域开关 + 关键词 R）。"""
        pipeline = self._pipeline()
        art = make_article("s_official", "https://x/q1", TITLE, summary="Chip report.")
        result = pipeline.process([art])
        events = self.store.load_events()
        self.assertEqual(events[0].tags, [])
        if result.alerts:
            self.assertNotIn("interest", result.alerts[0].streams,
                             "旧版兴趣流必须受领域开关限制")


if __name__ == "__main__":
    unittest.main()
