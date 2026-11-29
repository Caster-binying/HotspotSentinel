"""演示流水线端到端测试：直接驱动 data/demo_articles.json，独立验证演示期望。

不访问网络、不启动 GUI；期望与 app.py --self-test 中 pipeline.demo 一致，
但由 unittest 独立断言，避免只靠入口脚本自证。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from news_sentinel import models as m
from news_sentinel.models import parse_iso8601
from news_sentinel.pipeline import Pipeline
from news_sentinel.scoring import Scorer, default_scoring_dict
from news_sentinel.sources import SourceRegistry, default_registry_dict
from news_sentinel.storage import Settings, SettingsStore, Store

import app

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEMO_PATH = PROJECT_ROOT / "data" / "demo_articles.json"
SOURCES_PATH = PROJECT_ROOT / "data" / "sources.json"

from tests.helpers import make_settings


def load_demo() -> dict:
    return json.loads(DEMO_PATH.read_text(encoding="utf-8"))


def demo_articles_from_batch(batch: dict, registry: SourceRegistry) -> list[m.Article]:
    articles = []
    for item in batch.get("articles", []):
        src = registry.get(item["source_id"])
        articles.append(m.Article(
            article_id=m.sha1_id("ar", item["url"]),
            source_id=item["source_id"],
            url=item["url"],
            title=item.get("title", ""),
            summary=item.get("summary", ""),
            published_at=parse_iso8601(item["published_at"]),
            fetched_at=0.0,
            origin_id=item.get("origin_id"),
            is_correction=bool(item.get("is_correction", False)),
            contradict=bool(item.get("contradict", False)),
            demo=True,
            language=src.language if src else "",
        ))
    return articles


class DemoPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.demo = load_demo()
        cls.registry = SourceRegistry.from_dict(json.loads(
            SOURCES_PATH.read_text(encoding="utf-8")))
        cls.now = parse_iso8601(cls.demo["simulated_now"])

    def _run(self):
        """按演示批次顺序离线处理全部文章，返回 (store, pipeline, alerts)。

        演示数据验证旧版固定领域 R 评分行为（联合通道的 R 组成条件），故使用
        显式启用旧四领域的测试 fixture；生产默认 Settings().interests == {}
        （零预置兴趣），两者不得混淆。
        v1.0.2 起：评审通过只排队（alert_pending），不提前计入已推送；每批
        提醒收集后用 Store.mark_alert_presented 模拟实际展示完成（与界面/
        CLI 打印同一提交方法），更正等更新提醒才能在后续批次继续验证。
        """
        store = Store(":memory:")
        pipeline = Pipeline(store, self.registry, Scorer(default_scoring_dict()),
                            lambda: make_settings(), clock=lambda: self.now)
        alerts = []
        for batch in self.demo.get("batches", []):
            arts = demo_articles_from_batch(batch, self.registry)
            result = pipeline.process(arts, origin_map=self.demo.get("origins", {}))
            alerts.extend(result.alerts)
            for alert in result.alerts:
                store.mark_alert_presented(alert.event_id, alert.reason_key,
                                           alert.reason_text, list(alert.streams),
                                           self.now)
        return store, pipeline, alerts

    def test_alert_sequence_matches_expectation(self):
        with tempfile.TemporaryDirectory():
            store, _pipeline, alerts = self._run()
            try:
                keys = [a.reason_key for a in alerts]
                self.assertEqual(keys, ["first", "first", "first", "corrected"])
                self.assertEqual(alerts[0].streams, [m.STREAM_GENERAL])
                self.assertEqual(alerts[1].streams,
                                 [m.STREAM_MAJOR, m.STREAM_INTEREST])
                self.assertEqual(alerts[2].streams, [m.STREAM_GENERAL])
                statuses = {ev.status for ev in store.load_events()}
                self.assertIn(m.STATUS_VERIFIED, statuses)
                self.assertIn(m.STATUS_PENDING, statuses)
                self.assertIn(m.STATUS_CORRECTED, statuses)
            finally:
                store.close()

    def test_batch1_blocked_and_batch5_joint_channel(self):
        """批次1 央行事件仅 I 高（R 不足）不得推送；批次5 AI 事件 I/R 同时
        达标，联合通道只产生一次决策，streams 固定为 [major, interest]。"""
        store, _pipeline, alerts = self._run()
        try:
            self.assertEqual(len(alerts), 4, "批次1 不得产生提醒（高 I 低 R 不推）")
            events = {ev.title: ev for ev in store.load_events()}
            cb = next(ev for t, ev in events.items() if "central bank" in t.lower())
            self.assertGreaterEqual(cb.scores_i, 80.0, "央行事件 I 达到阈值")
            self.assertLess(cb.scores_r, 70.0, "央行事件 R 不足是拦截原因")
            self.assertFalse(cb.alert_pending, "仅 I 高不得进入推送队列")
            self.assertFalse(cb.alerted, "仅 I 高不得记为已推送")
            ai = next(ev for t, ev in events.items() if "aurora-1" in t.lower())
            self.assertGreaterEqual(ai.scores_i, 80.0, "AI 事件 I 达到阈值")
            self.assertGreaterEqual(ai.scores_r, 70.0, "AI 事件 R 达到阈值")
            ai_alerts = [a for a in alerts if a.event_id == ai.event_id]
            self.assertEqual(len(ai_alerts), 1, "联合通道只产生一次决策/弹窗")
            self.assertEqual(ai_alerts[0].streams,
                             [m.STREAM_MAJOR, m.STREAM_INTEREST])
            self.assertEqual(ai_alerts[0].reason_key, "first")
        finally:
            store.close()

    def test_batch3_earthquake_is_verified_with_independent_origins(self):
        store, pipeline, alerts = self._run()
        try:
            quake = next(ev for ev in store.load_events() if "earthquake" in ev.title.lower())
            origins = pipeline.compute_origins(quake.articles)
            reliable_ids = {o.origin_id for o in origins if o.reliable}
            self.assertGreaterEqual(len(reliable_ids), 3,
                                    "批次3 必须是真正的多家独立 origin，而非同一 origin")
            self.assertEqual(quake.status, m.STATUS_VERIFIED)
            self.assertGreaterEqual(quake.scores_h, 75.0)
            quake_alert = next(a for a in alerts if a.event_id == quake.event_id)
            self.assertEqual(quake_alert.reason_key, "first", "出圈后只提醒一次")
        finally:
            store.close()

    def test_batch8_flood_is_single_event(self):
        store, pipeline, _alerts = self._run()
        try:
            flood_events = [ev for ev in store.load_events() if "flood" in ev.title.lower()]
            self.assertEqual(len(flood_events), 1, "批次8 四篇洪灾文章必须聚为同一事件")
            flood = flood_events[0]
            # 批次8 的 4 篇 + 批次9 的 1 篇更正，全部并入同一事件
            self.assertEqual(len(flood.articles), 5)
            flood_urls = {a.url for a in flood.articles}
            for suffix in ("rtr", "gua", "ap", "bbg"):
                self.assertIn(f"https://demo.example/flood/{suffix}", flood_urls,
                              f"批次8 的 {suffix} 文章必须在洪灾事件内")
            self.assertEqual(flood.status, m.STATUS_CORRECTED)  # 批次9 更正之后
            origins = pipeline.compute_origins(flood.articles)
            self.assertGreaterEqual(len([o for o in origins if o.reliable]), 3)
        finally:
            store.close()

    def test_batch9_correction_updates_content_keeps_old_in_timeline(self):
        store, _pipeline, alerts = self._run()
        try:
            corrected_alert = alerts[-1]
            self.assertEqual(corrected_alert.reason_key, "corrected")
            self.assertNotIn("Correction:", corrected_alert.title,
                             "事件标题应去掉更正前缀、保留事实内容")
            self.assertIn("15", corrected_alert.summary,
                          "更正提醒必须显示更正后的数字而非旧伤亡数字")
            flood = next(ev for ev in store.load_events() if "flood" in ev.title.lower())
            self.assertIn("15", flood.summary)
            details = "\n".join(d for _ts, _kind, d in store.load_timeline(flood.event_id))
            self.assertIn("事件创建", details)
            self.assertIn("Severe river flood", details, "时间线保留更正前的旧标题")
            self.assertIn("更正内容并入事件", details)
        finally:
            store.close()

    def test_local_media_rejected_and_repost_traced(self):
        store, _pipeline, alerts = self._run()
        try:
            # 批次6 的都市报被直接排除；批次7 的转载事件保留地方来源归属
            local_events = [ev for ev in store.load_events() if "江城" in ev.title]
            self.assertEqual(len(local_events), 1, "地方都市报不得进入推送计算")
            self.assertNotIn("都市报", local_events[0].title)
            self.assertEqual(len(alerts), 4)
        finally:
            store.close()


class DemoDeterministicSettingsTests(unittest.TestCase):
    """干净安装（interests={}）下 --demo / --self-test 仍须确定给出 4 条提醒。

    产品约定零预置兴趣（tests/test_default_interests），v1.0.3 联合通道的 R
    组成条件在演示流水线（未接入个性化 relevance）下依赖旧版固定领域评分；
    app._apply_demo_interest_domains 在内存中启用全部旧领域（与
    tests.helpers.make_settings 同口径）且绝不写回 settings.json。
    本类用默认注册表/默认设置复现干净安装环境，不读用户 sources.json。
    """

    @classmethod
    def setUpClass(cls):
        cls.demo = load_demo()
        cls.now = parse_iso8601(cls.demo["simulated_now"])
        cls.registry = SourceRegistry.from_dict(default_registry_dict())

    def test_apply_demo_interest_domains_enables_all_in_memory(self):
        st = Settings()
        self.assertEqual(st.interests, {}, "产品默认必须保持零预置兴趣")
        app._apply_demo_interest_domains(st)
        self.assertEqual(st.interests,
                         {d: True for d in m.INTEREST_DOMAINS},
                         "演示设置必须启用全部旧版兴趣域（内存副本）")

    def test_apply_demo_interest_domains_never_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            SettingsStore(path).save(Settings())
            loaded = SettingsStore(path).load()
            app._apply_demo_interest_domains(loaded)
            reread = SettingsStore(path).load()
            self.assertEqual(reread.interests, {},
                             "演示兴趣域只改内存副本，不得写回 settings.json")

    def test_clean_install_demo_yields_expected_alerts(self):
        store = Store(":memory:")
        try:
            st = Settings()
            app._apply_demo_interest_domains(st)
            pipeline = Pipeline(store, self.registry,
                                Scorer(default_scoring_dict()),
                                lambda: st, clock=lambda: self.now)
            alerts = []
            for batch in self.demo.get("batches", []):
                arts = demo_articles_from_batch(batch, self.registry)
                result = pipeline.process(arts, origin_map=self.demo.get("origins", {}))
                alerts.extend(result.alerts)
                # 与 self-test 同口径：每批模拟展示完成（mark_alert_presented），
                # 更正等更新提醒才能在后续批次验证。
                for a in result.alerts:
                    store.mark_alert_presented(a.event_id, a.reason_key,
                                               a.reason_text, list(a.streams),
                                               self.now)
            self.assertEqual([a.reason_key for a in alerts],
                             ["first", "first", "first", "corrected"],
                             "干净安装下演示提醒序列必须与 self-test 期望一致")
            self.assertEqual(alerts[1].streams, [m.STREAM_MAJOR, m.STREAM_INTEREST],
                             "批次5 联合事件必须触发联合通道（不依赖用户设置）")
            self.assertEqual(alerts[0].streams, [m.STREAM_GENERAL],
                             "其他批次不得因演示兴趣域多出联合通道")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
