"""流水线行为测试：聚类、独立 origin、核验状态、评分门槛、推送抑制、更正、重启去重。

全部使用临时数据库与固定时钟，不访问网络。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from news_sentinel import models as m
from news_sentinel.clustering import Clusterer
from news_sentinel.models import OriginInfo
from news_sentinel.scoring import Scorer, default_scoring_dict
from news_sentinel.sources import SourceRegistry, default_registry_dict
from news_sentinel.storage import Store

from tests.helpers import (BASE_TIME, FakeClock, TEST_ORIGIN_MAP, make_article,
                           make_pipeline, make_settings, make_store)


class SameOriginRepostTests(unittest.TestCase):
    """场景：五家媒体转载同一通讯社报道。"""

    ARTICLES = [
        make_article("wire", "https://t.test/port/rtr", "Major port expansion plan approved for test bay",
                     "The test bay port authority approved a plan to add two container berths.",
                     published_at=BASE_TIME - 300, origin_id="org-wire"),
        make_article("media_one", "https://t.test/port/m1", "Test bay approves major port expansion plan",
                     "The test bay port authority approved the expansion plan.",
                     published_at=BASE_TIME - 240, origin_id="org-wire"),
        make_article("media_two", "https://t.test/port/m2", "Test bay port expansion plan approved",
                     "The plan to expand the test bay port was approved.",
                     published_at=BASE_TIME - 180, origin_id="org-wire"),
        make_article("media_three", "https://t.test/port/m3", "Test bay port expansion plan gets approval",
                     "The test bay port authority approved the expansion plan.",
                     published_at=BASE_TIME - 120, origin_id="org-wire"),
        make_article("b_pro", "https://t.test/port/b", "Behind the test bay port expansion plan",
                     "What the approved test bay port expansion plan changes.",
                     published_at=BASE_TIME - 60, origin_id="org-wire"),
    ]

    def test_five_media_one_origin_single_event_no_alert(self):
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process(list(self.ARTICLES), origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(result.accepted, 5)
            self.assertEqual(result.rejected, 0)
            self.assertEqual(len(result.alerts), 0)
            events = store.load_events()
            self.assertEqual(len(events), 1)
            ev = events[0]
            self.assertEqual(ev.status, m.STATUS_PENDING)
            origins = pipe.compute_origins(ev.articles)
            self.assertEqual(len(origins), 1)
            self.assertTrue(origins[0].reliable)

    def test_reprocessing_same_urls_not_duplicated(self):
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            pipe.process(list(self.ARTICLES), origin_map=TEST_ORIGIN_MAP)
            again = pipe.process(list(self.ARTICLES), origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(again.accepted, 0)
            self.assertEqual(again.duplicates, 5)
            self.assertEqual(len(again.alerts), 0)
            events = store.load_events()
            self.assertEqual(len(events), 1)
            self.assertEqual(len(events[0].articles), 5)


class IndependentOriginTests(unittest.TestCase):
    """场景：三家以上高影响力媒体独立报道并跨两个圈层。"""

    @staticmethod
    def _quake_articles():
        return [
            make_article("wire", "https://t.test/quake/w",
                         "Major 6.5 earthquake hits test city, rescue underway",
                         "A 6.5 magnitude earthquake hit test city and rescue teams were deployed.",
                         published_at=BASE_TIME - 100 * 60, origin_id="org-wire"),
            make_article("media_two", "https://t.test/quake/m2",
                         "6.5 earthquake strikes test city, buildings damaged",
                         "Buildings were damaged in test city after the 6.5 earthquake.",
                         published_at=BASE_TIME - 80 * 60, origin_id="org-media-two"),
            make_article("media_three", "https://t.test/quake/m3",
                         "Earthquake of magnitude 6.5 damages test city",
                         "The earthquake of magnitude 6.5 caused damage across test city.",
                         published_at=BASE_TIME - 60 * 60, origin_id="org-media-three"),
            make_article("b_pro", "https://t.test/quake/b",
                         "6.5 earthquake disrupts test city insurers",
                         "Insurers reacted to the 6.5 earthquake near test city.",
                         published_at=BASE_TIME - 40 * 60, origin_id="org-pro"),
        ]

    def test_independent_origins_verified_alert_once(self):
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process(self._quake_articles(), origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(result.alerts), 1)
            alert = result.alerts[0]
            self.assertEqual(alert.reason_key, "first")
            self.assertIn(m.STREAM_GENERAL, alert.streams)
            self.assertEqual(alert.status, m.STATUS_VERIFIED)
            events = store.load_events()
            self.assertEqual(len(events), 1)
            ev = events[0]
            self.assertEqual(ev.status, m.STATUS_VERIFIED)
            self.assertGreaterEqual(len([o for o in pipe.compute_origins(ev.articles)
                                         if o.reliable]), 3)

            # 同 origin 后续转载不得再次提醒
            repost = make_article("media_one", "https://t.test/quake/repost",
                                  "Rescue continues after 6.5 earthquake in test city",
                                  "Rescue work continued in test city after the earthquake.",
                                  published_at=BASE_TIME - 20 * 60, origin_id="org-wire")
            second = pipe.process([repost], origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(second.alerts), 0)

    def test_single_s_official_high_i_low_r_no_alert(self):
        """单 S 高 I（I>=80）但 R 不足：联合判决不推送，事件照常 pending 入库。"""
        art = make_article(
            "s_official", "https://t.test/cb/rate",
            "Test central bank announces emergency 50 basis point rate cut, suspends trading in stock markets",
            "The test central bank announced an emergency half-point rate cut, citing a global credit "
            "crunch, and suspended trading in stock markets for the rest of the day.",
            published_at=BASE_TIME - 60)
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process([art])
            self.assertEqual(len(result.alerts), 0, "高 I 低 R：联合通道不得推送")
            self.assertEqual(result.accepted, 1, "不推送只影响提醒，不影响正常入库")
            events = store.load_events()
            self.assertEqual(len(events), 1)
            ev = events[0]
            self.assertEqual(ev.status, m.STATUS_PENDING)
            self.assertGreaterEqual(ev.scores_i, 80.0)
            self.assertFalse(ev.alerted)
            self.assertFalse(ev.alert_pending, "未推送不得进入推送队列")


class LocalMediaTests(unittest.TestCase):
    """场景：地方媒体排除与转载追溯。"""

    def test_local_media_directly_excluded(self):
        art = make_article("local_city", "https://t.test/local/1",
                           "测试地方日报：城东新区地块成交价创纪录",
                           "地方都市报独家报道。", language="zh")
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process([art])
            self.assertEqual(result.rejected, 1)
            self.assertEqual(result.accepted, 0)
            self.assertEqual(store.load_events(), [])
            self.assertEqual(result.alerts, [])

    def test_local_repost_keeps_local_origin_not_verified(self):
        art = make_article("reposter", "https://t.test/local/repost-1",
                           "据测试地方日报报道：某园区二期正式扩建",
                           "据测试地方日报报道，园区二期工程正式扩建，新增投资约40亿元。",
                           language="zh")
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process([art])
            self.assertEqual(result.accepted, 1)
            self.assertEqual(len(result.alerts), 0)
            events = store.load_events()
            self.assertEqual(len(events), 1)
            ev = events[0]
            self.assertEqual(ev.status, m.STATUS_PENDING)
            origins = pipe.compute_origins(ev.articles)
            self.assertEqual(len(origins), 1)
            self.assertTrue(origins[0].is_local)
            self.assertEqual(origins[0].name, "测试地方日报")
            self.assertFalse(origins[0].reliable)


class InterestStreamTests(unittest.TestCase):
    """场景：联合判决通道（I/R 必须同时达标）及其拦截反例。"""

    def test_single_b_professional_high_r_no_alert(self):
        art = make_article(
            "b_pro", "https://t.test/ai/pro-only",
            "Pro outlet examines new reasoning benchmark claims for language models",
            "The outlet reviewed a 92.5 point reasoning benchmark result; independent verification "
            "is still pending for the language model.",
            published_at=BASE_TIME - 30)
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process([art])
            self.assertEqual(len(result.alerts), 0)
            events = store.load_events()
            self.assertEqual(len(events), 1)
            ev = events[0]
            self.assertEqual(ev.status, m.STATUS_PENDING)
            self.assertGreaterEqual(ev.scores_r, 70.0)

    def test_high_r_low_i_ai_news_no_alert_under_default_thresholds(self):
        """原高 R 低 I 的 AI 小新闻：默认阈值下 R>=70、I<80，联合通道不推送。"""
        art = make_article(
            "wire", "https://t.test/ai/minor",
            "AI lab unveils updated documentation for its language model benchmark version 2",
            "The lab published new documentation describing version 2 of its language model benchmark.",
            published_at=BASE_TIME - 30)
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process([art])
            self.assertEqual(len(result.alerts), 0, "高 R 低 I：联合通道不得推送")
            events = store.load_events()
            self.assertEqual(len(events), 1)
            ev = events[0]
            self.assertEqual(ev.status, m.STATUS_PENDING)
            self.assertGreaterEqual(ev.scores_r, 70.0)
            self.assertLess(ev.scores_i, 80.0)
            self.assertFalse(ev.alerted)

    def test_verified_joint_event_alerts_major_and_interest_once(self):
        """默认阈值下 I/R 同时达标的集成正例（S 公告 + B 跟进，两个来源结构）：
        已核验后联合推送一次，streams 固定为 [major, interest]。"""
        arts = [
            make_article("s_lab", "https://t.test/ai/lab",
                         "DemoFrontier Lab announces emergency global release of Aurora-1 language model, scores 89.2 on reasoning benchmark",
                         "The DemoFrontier Lab on Friday announced the emergency worldwide release "
                         "of Aurora-1, a large language model for reasoning tasks, reporting 89.2 "
                         "points on a public benchmark for the global AI industry and market.",
                         published_at=BASE_TIME - 40 * 60, origin_id="org-s-lab"),
            make_article("b_pro", "https://t.test/ai/pro",
                         "Pro outlet examines DemoFrontier Lab Aurora-1 claims on reasoning benchmark",
                         "The outlet examined the Aurora-1 emergency release claim; independent "
                         "verification pending.",
                         published_at=BASE_TIME - 20 * 60, origin_id="org-pro"),
        ]
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process(arts, origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(result.alerts), 1, "联合通道只产生一次提醒")
            alert = result.alerts[0]
            self.assertEqual(alert.streams, [m.STREAM_MAJOR, m.STREAM_INTEREST])
            self.assertEqual(alert.status, m.STATUS_VERIFIED)
            self.assertNotIn(m.STREAM_GENERAL, alert.streams)
            ev = store.load_events()[0]
            self.assertGreaterEqual(ev.scores_i, 80.0)
            self.assertGreaterEqual(ev.scores_r, 70.0)


class JointChannelBoundaryTests(unittest.TestCase):
    """直接决策边界（不访问网络）：verified 事件、H=0、has_new_fact=True，
    I=80/R=70 恰好联合推送；I=79.999 或 R=69.999 均不产生提醒。"""

    @staticmethod
    def _decide_with(pipe, settings, i_value, r_value):
        thr = pipe._effective_thresholds(settings)
        event = m.EventState(event_id="ev-boundary", title="boundary event",
                             domain="ai", status=m.STATUS_VERIFIED)
        scores = m.Scores(H=0.0, I=i_value, R=r_value, has_new_fact=True)
        return pipe._decide(event, m.STATUS_PENDING, [], scores, thr, settings, BASE_TIME)

    def test_exact_thresholds_alert_once_with_both_streams(self):
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            decision = self._decide_with(pipe, make_settings(), 80.0, 70.0)
            self.assertTrue(decision.alert)
            self.assertEqual(decision.reason_key, "first")
            self.assertEqual(decision.streams, [m.STREAM_MAJOR, m.STREAM_INTEREST],
                             "恰好达阈值即产生联合推送，一次决策两个组成条件")

    def test_sub_threshold_i_or_r_does_not_alert(self):
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            settings = make_settings()
            for i_value, r_value in ((79.999, 70.0), (80.0, 69.999)):
                decision = self._decide_with(pipe, settings, i_value, r_value)
                self.assertFalse(decision.alert, f"I={i_value} R={r_value} 不得推送")
                self.assertEqual(decision.streams, [])


class SuppressionTests(unittest.TestCase):
    """全局暂停、领域静音、事件 muted 均阻止弹窗。"""

    @staticmethod
    def _verified_event(tmp, settings=None):
        store = make_store(Path(tmp))
        clock = FakeClock()
        pipe = make_pipeline(store, clock, settings=settings)
        arts = [
            make_article("wire", "https://t.test/quake/w",
                         "Major 6.5 earthquake hits test city, rescue underway",
                         "A 6.5 magnitude earthquake hit test city.",
                         published_at=BASE_TIME - 100 * 60, origin_id="org-wire"),
            make_article("media_two", "https://t.test/quake/m2",
                         "6.5 earthquake strikes test city, buildings damaged",
                         "Buildings were damaged after the earthquake.",
                         published_at=BASE_TIME - 80 * 60, origin_id="org-media-two"),
            make_article("media_three", "https://t.test/quake/m3",
                         "Earthquake of magnitude 6.5 damages test city",
                         "The earthquake caused damage across test city.",
                         published_at=BASE_TIME - 60 * 60, origin_id="org-media-three"),
        ]
        return store, clock, pipe, arts

    def test_global_paused_blocks_alert_but_keeps_collecting(self):
        settings = make_settings(global_paused=True)
        with tempfile.TemporaryDirectory() as tmp:
            store, _clock, pipe, arts = self._verified_event(tmp, settings)
            with store:
                result = pipe.process(arts, origin_map=TEST_ORIGIN_MAP)
                self.assertEqual(len(result.alerts), 0)
                # 全局暂停不停止后台采集与历史入库
                self.assertEqual(result.accepted, 3)
                events = store.load_events()
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].status, m.STATUS_VERIFIED)

    def test_domain_muted_blocks_alert(self):
        settings = make_settings(interests={"ai": False, "radar": True, "military": True,
                                            "politics": True})
        art = make_article(
            "s_lab", "https://t.test/ai/muted",
            "TestLab releases Alpha-2 language model, reports 91.3 on reasoning benchmark",
            "TestLab released Alpha-2 reporting 91.3 points on a public benchmark.",
            published_at=BASE_TIME - 30, origin_id="org-s-lab")
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock(), settings=settings)
            result = pipe.process([art], origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(result.alerts), 0)
            self.assertEqual(store.article_count(), 1)

    def test_event_muted_blocks_even_correction(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, clock, pipe, arts = self._verified_event(tmp)
            with store:
                first = pipe.process(arts, origin_map=TEST_ORIGIN_MAP)
                self.assertEqual(len(first.alerts), 1)
                eid = store.load_events()[0].event_id
                store.set_event_muted(eid, True)
                clock.advance(120)
                correction = make_article("wire", "https://t.test/quake/corr",
                                          "Correction: 6.5 earthquake hits test city, toll revised to 3",
                                          "The earlier toll was revised to 3.",
                                          published_at=clock() - 60, origin_id="org-wire",
                                          is_correction=True)
                second = pipe.process([correction], origin_map=TEST_ORIGIN_MAP)
                self.assertEqual(len(second.alerts), 0)


class RestartPersistenceTests(unittest.TestCase):
    """关闭后用同一数据库重开：同 URL/同事件不重复提醒。"""

    def test_reopen_db_no_duplicate_alerts(self):
        arts = [
            make_article("wire", "https://t.test/quake/w",
                         "Major 6.5 earthquake hits test city, rescue underway",
                         "A 6.5 magnitude earthquake hit test city.",
                         published_at=BASE_TIME - 100 * 60, origin_id="org-wire"),
            make_article("media_two", "https://t.test/quake/m2",
                         "6.5 earthquake strikes test city, buildings damaged",
                         "Buildings were damaged after the earthquake.",
                         published_at=BASE_TIME - 80 * 60, origin_id="org-media-two"),
            make_article("media_three", "https://t.test/quake/m3",
                         "Earthquake of magnitude 6.5 damages test city",
                         "The earthquake caused damage across test city.",
                         published_at=BASE_TIME - 60 * 60, origin_id="org-media-three"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sentinel.db"
            with Store(db) as store:
                clock = FakeClock()
                pipe = make_pipeline(store, clock)
                first = pipe.process(arts, origin_map=TEST_ORIGIN_MAP)
                self.assertEqual(len(first.alerts), 1)

            # 模拟程序重开：新 Store/Pipeline，同一数据库文件，时钟推进
            clock = FakeClock(BASE_TIME + 2 * 3600)
            with Store(db) as store2:
                pipe2 = make_pipeline(store2, clock)
                again = pipe2.process(arts, origin_map=TEST_ORIGIN_MAP)
                self.assertEqual(again.accepted, 0)
                self.assertEqual(again.duplicates, 3)
                self.assertEqual(len(again.alerts), 0)

                repost = make_article("wire", "https://t.test/quake/repost",
                                      "Rescue continues after 6.5 earthquake in test city",
                                      "Rescue work continued in test city.",
                                      published_at=clock() - 30 * 60, origin_id="org-wire")
                third = pipe2.process([repost], origin_map=TEST_ORIGIN_MAP)
                self.assertEqual(len(third.alerts), 0)
                events = store2.load_events()
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].status, m.STATUS_VERIFIED)


class CorrectionTests(unittest.TestCase):
    """可靠更正：绕过冷却、内容更新、保留时间线；普通同源转载不覆盖摘要。"""

    @staticmethod
    def _flood_articles():
        return [
            make_article("wire", "https://t.test/flood/w",
                         "Severe river flood hits test city, at least 12 killed",
                         "Severe flooding on the test river has killed at least 12 people.",
                         published_at=BASE_TIME - 100 * 60, origin_id="org-wire"),
            make_article("media_two", "https://t.test/flood/m2",
                         "River flood hits test city port, insurers fall",
                         "Shipping was suspended and insurance stocks fell as the flood hit the port.",
                         published_at=BASE_TIME - 80 * 60, origin_id="org-media-two"),
            make_article("media_three", "https://t.test/flood/m3",
                         "Thousands evacuated after river flood in test city",
                         "Thousands of residents were evacuated after the river flood.",
                         published_at=BASE_TIME - 60 * 60, origin_id="org-media-three"),
        ]

    def test_correction_bypasses_cooldown_updates_content_keeps_timeline(self):
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            clock = FakeClock()
            pipe = make_pipeline(store, clock)
            first = pipe.process(self._flood_articles(), origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(first.alerts), 1)
            # v1.0.2：评审通过只排队，先用实际展示提交完成首条（与界面弹出
            # 同一 mark_alert_presented），再验证更正更新提醒。
            store.mark_alert_presented(first.alerts[0].event_id,
                                       first.alerts[0].reason_key,
                                       first.alerts[0].reason_text,
                                       list(first.alerts[0].streams), clock())
            ev = store.load_events()[0]
            original_title = ev.title
            original_summary = ev.summary
            self.assertIn("12", original_summary)

            clock.advance(5 * 60)  # 仍在冷却期内
            correction = make_article(
                "wire", "https://t.test/flood/corr",
                "Correction: River flood hits test city, toll revised from 12 to 15",
                "The earlier toll of 12 was revised to 15; the original report has been corrected.",
                published_at=clock() - 5 * 60, origin_id="org-wire", is_correction=True)
            second = pipe.process([correction], origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(second.alerts), 1, "更正必须绕过冷却主动提醒")
            alert = second.alerts[0]
            self.assertEqual(alert.reason_key, "corrected")
            self.assertNotIn("Correction:", alert.title)
            self.assertIn("15", alert.summary)
            self.assertIn("revised to 15", alert.summary)

            ev = store.load_events()[0]
            self.assertEqual(ev.status, m.STATUS_CORRECTED)
            self.assertEqual(ev.title, "River flood hits test city, toll revised from 12 to 15")
            self.assertIn("15", ev.summary)
            self.assertEqual(len(ev.articles), 4, "更正并入原事件而非新建事件")
            timeline = store.load_timeline(ev.event_id)
            details = "\n".join(d for _ts, _kind, d in timeline)
            self.assertIn("事件创建", details)
            self.assertIn(original_title[:40], details, "时间线保留更正前的旧内容")
            self.assertIn("更正内容并入事件", details)

    def test_same_origin_repost_does_not_overwrite_summary(self):
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            clock = FakeClock()
            pipe = make_pipeline(store, clock)
            pipe.process(self._flood_articles()[:1], origin_map=TEST_ORIGIN_MAP)  # 单 origin 首发
            before = store.load_events()[0]
            repost = make_article("media_one", "https://t.test/flood/repost",
                                  "Test city flood: at least 12 killed says report",
                                  "A report says the flood killed at least 12 people.",
                                  published_at=BASE_TIME - 50 * 60, origin_id="org-wire")
            result = pipe.process([repost], origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(result.alerts), 0)
            after = store.load_events()[0]
            self.assertEqual(after.summary, before.summary, "同源转载不得覆盖首发摘要")


class ClusterTests(unittest.TestCase):
    """聚类：宽泛词相同不合并；相似标题合并。"""

    def setUp(self):
        cfg = default_scoring_dict()
        self.clusterer = Clusterer(cfg["thresholds"], cfg["keywords"]["broad_words"])

    def test_broad_words_only_do_not_merge(self):
        t1 = "Officials report new update, sources say"
        t2 = "Sources say officials report new update"
        index = {"ev-1": self.clusterer.build_entries("ev-1", [
            make_article("wire", "https://t.test/broad/1", t1, "")])}
        self.assertIsNone(self.clusterer.find_event(t2, BASE_TIME, "en", index),
                          "仅宽泛词相同不得合并事件")

    def test_similar_titles_merge(self):
        t1 = "6.5 earthquake hits test city"
        t2 = "6.5 earthquake strikes test city"
        index = {"ev-1": self.clusterer.build_entries("ev-1", [
            make_article("wire", "https://t.test/sim/1", t1, "")])}
        self.assertEqual(self.clusterer.find_event(t2, BASE_TIME, "en", index), "ev-1")

    def test_time_window_blocks_merge(self):
        t1 = "6.5 earthquake hits test city"
        index = {"ev-1": self.clusterer.build_entries("ev-1", [
            make_article("wire", "https://t.test/win/1", t1, "")])}
        far = BASE_TIME + 72 * 3600
        self.assertIsNone(self.clusterer.find_event(t1, far, "en", index))


class OrganizationOriginTests(unittest.TestCase):
    """同一媒体组织的栏目/平台共用 organization_id，不重复计独立 origin。"""

    def test_bbc_and_npr_sections_are_two_origins(self):
        registry = SourceRegistry.from_dict(default_registry_dict())
        self.assertEqual(registry.get("bbc_world").organization_id, "bbc")
        self.assertEqual(registry.get("bbc_technology").organization_id, "bbc")
        self.assertEqual(registry.get("npr_news").organization_id, "npr")
        arts = [
            make_article("bbc_world", "https://t.test/org/bbc-world",
                         "6.5 earthquake hits test city", ""),
            make_article("bbc_technology", "https://t.test/org/bbc-tech",
                         "6.5 earthquake strikes test city", ""),
            make_article("npr_news", "https://t.test/org/npr",
                         "Earthquake of magnitude 6.5 damages test city", ""),
        ]
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock(), registry=registry)
            pipe.process(arts)
            ev = store.load_events()[0]
            origins = pipe.compute_origins(ev.articles)
            self.assertEqual({o.origin_id for o in origins}, {"bbc", "npr"},
                             "BBC 两个栏目 + NPR 一个栏目只应有 2 个独立 origin")
            names = sorted(o.name for o in origins)
            self.assertTrue(names[0].startswith("BBC"),
                            f"origin_name 应保留可读栏目名，实际为 {names}")
            self.assertIn("NPR News", names)
            self.assertEqual(len([o for o in origins if o.reliable]), 2)


class RejectionTests(unittest.TestCase):
    """editorial_enabled=False 与配置外来源必须拒绝。"""

    def test_editorial_disabled_and_unknown_source_rejected(self):
        arts = [
            make_article("disabled_src", "https://t.test/rej/disabled",
                         "Some headline about a port expansion plan", ""),
            make_article("unknown_outlet", "https://t.test/rej/unknown",
                         "Another headline about a port expansion plan", ""),
            make_article("wire", "https://t.test/rej/ok", "6.5 earthquake hits test city", ""),
        ]
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process(arts)
            self.assertEqual(result.rejected, 2)
            self.assertEqual(result.accepted, 1)
            self.assertEqual(store.article_count(), 1)


class ScorerConservatismTests(unittest.TestCase):
    """不可靠 origin 不得抬高 H coverage/speed。"""

    def test_unreliable_origins_do_not_increase_h(self):
        scorer = Scorer(default_scoring_dict())
        s_origin = OriginInfo(origin_id="s", name="S", grade="S",
                              countries={"ZZ"}, languages={"en"}, circles={"general"},
                              latest_at=BASE_TIME)
        local = OriginInfo(origin_id="local-x", name="Local", grade=None, is_local=True,
                           latest_at=BASE_TIME)  # 很新：若计入会抬高 speed
        unknown = OriginInfo(origin_id="u", name="Unknown", grade=None,
                             latest_at=BASE_TIME)
        base = scorer.score("Some event title", [], [s_origin], BASE_TIME, BASE_TIME, BASE_TIME)
        boosted = scorer.score("Some event title", [], [s_origin, local, unknown],
                               BASE_TIME, BASE_TIME, BASE_TIME)
        self.assertEqual(boosted.H, base.H, "地方/未知 origin 不得抬高 H")
        self.assertEqual(boosted.components["H_coverage"], base.components["H_coverage"])
        self.assertEqual(boosted.components["H_speed"], base.components["H_speed"])
        self.assertEqual(boosted.components["H_independent_origins"],
                         base.components["H_independent_origins"])


class CommentaryFilterTests(unittest.TestCase):
    """纯评论/回顾/播客不推送：两条判决通道都要求 scores.has_new_fact。"""

    @staticmethod
    def _event_scores(pipe, store):
        ev = store.load_events()[0]
        origins = pipe.compute_origins(ev.articles)
        return pipe.scorer.score(ev.title, [a.summary for a in ev.articles],
                                 origins, ev.first_seen, ev.last_update, BASE_TIME), ev

    def test_podcast_retrospective_with_numbers_not_alerted(self):
        """类似真实样本：单 A 来源、R 达档、摘要含数字的播客回顾不得提醒。"""
        art = make_article(
            "wire", "https://t.test/podcast/1",
            "Machine Gods: Anthropic's early days",
            "In this podcast episode the hosts look back at Anthropic's early days, recounting "
            "how the AI lab scaled from a 200-person team, with the language model benchmark "
            "record discussed along the way.",
            published_at=BASE_TIME - 300, origin_id="org-wire")
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process([art], origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(result.alerts), 0, "纯回顾/播客内容不得提醒")
            scores, ev = self._event_scores(pipe, store)
            self.assertEqual(ev.status, m.STATUS_PENDING, "核验状态照常保存，只是不推送")
            # 联合判决的来源门槛（单 A）、R 达档、含数字均满足，仅因强评论
            # 标记（podcast/hosts/look back）判定为纯评论而拦截。
            self.assertFalse(scores.has_new_fact)
            self.assertTrue(scores.fact_numbers)
            self.assertGreaterEqual(scores.R, 70.0)

    def test_employee_protest_with_numbers_has_new_fact(self):
        """有明确新行动（签署请愿）+ 数字：has_new_fact=True，是否提醒按现有 S/A 规则。"""
        art = make_article(
            "wire", "https://t.test/protest/1",
            "Google employees protest AI in schools policy",
            "About 550 employees signed a petition against the policy.",
            published_at=BASE_TIME - 300, origin_id="org-wire")
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process([art], origin_map=TEST_ORIGIN_MAP)
            scores, ev = self._event_scores(pipe, store)
            self.assertTrue(scores.has_new_fact, "签署请愿是明确新行动，不得当纯评论拦截")
            self.assertIn("550", scores.fact_numbers)
            self.assertEqual(ev.status, m.STATUS_PENDING)
            # 本例 I/R 未达现有门槛，不弹窗，但事件与文章照常入库
            self.assertEqual(len(result.alerts), 0)
            self.assertEqual(result.accepted, 1)

    def test_mixed_commentary_and_real_announcement_still_alerts(self):
        """评论文章并入事件后，真实公告仍照常联合推送，且评论自身不构成事实。"""
        announcement = make_article(
            "s_official", "https://t.test/ai/ann-mixed",
            "DemoFrontier Lab announces emergency global release of Aurora-1 language model, scores 89.2 on reasoning benchmark",
            "The DemoFrontier Lab on Friday announced the emergency worldwide release of Aurora-1, "
            "a large language model for reasoning tasks, reporting 89.2 points on a public "
            "benchmark for the global AI industry and market.",
            published_at=BASE_TIME - 60)
        commentary = make_article(
            "media_one", "https://t.test/ai/opinion",
            "Opinion: Aurora-1 language model scores on reasoning benchmark will not last",
            "Two podcast hosts look back at earlier language model releases and argue the "
            "Aurora-1 benchmark lead will fade.",
            published_at=BASE_TIME - 30)
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process([announcement, commentary], origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(result.alerts), 1, "一篇评论不得否决同事件真实公告的推送")
            alert = result.alerts[0]
            self.assertEqual(alert.reason_key, "first")
            self.assertEqual(alert.streams, [m.STREAM_MAJOR, m.STREAM_INTEREST],
                             "最终只产生一次联合提醒")
            events = store.load_events()
            self.assertEqual(len(events), 1)
            self.assertEqual(len(events[0].articles), 2, "评论并入同一事件而非单独建事件")
            solo = pipe.scorer.score(commentary.title, [commentary.summary], [],
                                     BASE_TIME, BASE_TIME, BASE_TIME)
            self.assertFalse(solo.has_new_fact, "评论文章单独评分时不得视为实质报道")

    def test_weak_markers_do_not_veto_clear_action(self):
        """review/analysis 弱标记：不否决有明确新行动的新闻；仅数字+review 无行动时否决。"""
        scorer = Scorer(default_scoring_dict())
        action_text = "Journal reviews the new regulation approved by the ministry"
        self.assertTrue(scorer.score(action_text, [], [], BASE_TIME, BASE_TIME, BASE_TIME).has_new_fact,
                        "论文/评测语境的正常 review 不得否决明确新行动")
        review_only = "Review: the 5 biggest AI benchmark results of the year"
        self.assertFalse(scorer.score(review_only, [], [], BASE_TIME, BASE_TIME, BASE_TIME).has_new_fact,
                         "无明确新行动的盘点/评测类内容不视为实质事实")


class AlertQueuedStateTests(unittest.TestCase):
    """v1.0.2 提醒排队语义：评审通过 ≠ 已推送，实际展示才写 alerted。"""

    @staticmethod
    def _quake_articles():
        return [
            make_article("wire", "https://t.test/qw/w",
                         "Major 6.5 earthquake hits test city, rescue underway",
                         "A 6.5 magnitude earthquake hit test city and rescue teams were deployed.",
                         published_at=BASE_TIME - 100 * 60, origin_id="org-wire"),
            make_article("media_two", "https://t.test/qw/m2",
                         "6.5 earthquake strikes test city, buildings damaged",
                         "Buildings were damaged in test city after the 6.5 earthquake.",
                         published_at=BASE_TIME - 80 * 60, origin_id="org-media-two"),
            make_article("media_three", "https://t.test/qw/m3",
                         "Earthquake of magnitude 6.5 damages test city",
                         "The earthquake of magnitude 6.5 caused damage across test city.",
                         published_at=BASE_TIME - 60 * 60, origin_id="org-media-three"),
        ]

    def test_review_pass_marks_pending_not_alerted(self):
        """评审后、展示前：alert_pending=True、alerted=False、last_alert_at=None。"""
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process(self._quake_articles(), origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(result.alerts), 1)
            ev = store.load_events()[0]
            self.assertTrue(ev.alert_pending, "评审通过必须标记排队等待展示")
            self.assertFalse(ev.alerted, "未实际展示不得写 alerted=True")
            self.assertIsNone(ev.last_alert_at)
            self.assertIsNone(ev.last_alert_reason)
            self.assertEqual(ev.last_streams, [])
            kinds = [k for _ts, k, _d in store.load_timeline(ev.event_id)]
            self.assertIn("alert_queued", kinds)
            self.assertNotIn("alert", kinds, "实际展示前不得写 kind='alert'")
            detail = next(d for _ts, k, d in store.load_timeline(ev.event_id)
                          if k == "alert_queued")
            self.assertIn("进入推送队列，等待展示", detail)
            self.assertIn("首次达到推送条件", detail)

    def test_new_repost_while_pending_does_not_requeue(self):
        """实际展示前采集到新转载不得反复产生首次提醒。"""
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            first = pipe.process(self._quake_articles(), origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(first.alerts), 1)
            repost = make_article("media_one", "https://t.test/qw/repost",
                                  "Rescue continues after 6.5 earthquake in test city",
                                  "Rescue work continued in test city.",
                                  published_at=BASE_TIME - 20 * 60, origin_id="org-wire")
            second = pipe.process([repost], origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(second.alerts), 0, "排队期间新转载不得重复入队")
            ev = store.load_events()[0]
            queued = [d for _ts, k, d in store.load_timeline(ev.event_id)
                      if k == "alert_queued"]
            self.assertEqual(len(queued), 1, "仍只有一次排队记录（不丢弃事件本身）")
            self.assertTrue(ev.alert_pending)

    def test_after_presentation_update_follows_existing_rules(self):
        """实际展示后：alerted=True；更正绕过冷却产生更新提醒（原语义保持）。"""
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            clock = FakeClock()
            pipe = make_pipeline(store, clock)
            first = pipe.process(self._quake_articles(), origin_map=TEST_ORIGIN_MAP)
            eid = first.alerts[0].event_id
            self.assertTrue(store.mark_alert_presented(
                eid, "first", "首次达到推送条件",
                list(first.alerts[0].streams), clock()))
            ev = {e.event_id: e for e in store.load_events()}[eid]
            self.assertTrue(ev.alerted)
            self.assertFalse(ev.alert_pending)
            self.assertEqual(ev.last_alert_reason, "first")
            kinds = [k for _ts, k, _d in store.load_timeline(eid)]
            self.assertIn("alert", kinds, "实际展示成功写入 kind='alert'")

            clock.advance(10 * 60)  # 超出冷却
            correction = make_article(
                "wire", "https://t.test/qw/corr",
                "Correction: 6.5 earthquake hits test city, toll revised to 3",
                "The earlier toll was revised to 3.",
                published_at=clock() - 60, origin_id="org-wire", is_correction=True)
            second = pipe.process([correction], origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(second.alerts), 1, "展示后更正按既有规则提醒")
            self.assertEqual(second.alerts[0].reason_key, "corrected")
            # 第二条同样只排队：实际展示前 alerted 保持首条旧值（含旧 last_alert_at）
            ev = {e.event_id: e for e in store.load_events()}[eid]
            self.assertTrue(ev.alert_pending)
            self.assertEqual(ev.last_alert_reason, "first",
                             "更新排队期间保留旧的已推送字段，直到实际展示")
            self.assertTrue(ev.alerted, "已展示过且有更新排队的事件仍属已推送")

    def test_pause_muted_dnd_priority_unchanged_before_pending_suppression(self):
        """全局暂停 / muted / DND 优先级保持不变（先于 alert_pending 抑制）。"""
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            clock = FakeClock()
            pipe = make_pipeline(store, clock)
            first = pipe.process(self._quake_articles(), origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(first.alerts), 1)
            eid = store.load_events()[0].event_id
            # muted 事件即使在排队中也按原优先级静音（决策文案为 muted 而非排队）。
            store.set_event_muted(eid, True)
            repost = make_article("media_one", "https://t.test/qw/repost2",
                                  "Rescue continues after 6.5 earthquake in test city",
                                  "Rescue work continued in test city.",
                                  published_at=BASE_TIME - 20 * 60, origin_id="org-wire")
            second = pipe.process([repost], origin_map=TEST_ORIGIN_MAP)
            self.assertEqual(len(second.alerts), 0)


if __name__ == "__main__":
    unittest.main()
