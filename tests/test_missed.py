"""漏推提交服务测试：环节分析（已采集已提醒/已采集未达门槛/未采集）、
标签强反馈落档、打标失败降级不丢样本、标题必填、提交幂等（URL 规范化/
无 URL 同标题去重，重复提交不重复加权）、本地模糊检索（title_similarity
确定性规则、URL 精确优先、事件/文章标题取最佳、低于门槛不匹配、重复提交
可再触发检索推送）。

全部离线，不访问网络。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from news_sentinel.missed import (BEST_MATCH_THRESHOLD, STAGE_COLLECTED_ALERTED,
                                  STAGE_COLLECTED_UNALERTED, STAGE_NOT_COLLECTED,
                                  MissedSubmissionService, normalize_title,
                                  normalize_url, title_similarity)
from news_sentinel.models import EventState
from news_sentinel.preferences import PRIOR_SUBMISSION, PreferenceService, ProfileStore
from news_sentinel.storage import Store


class _FakeTagger:
    """可编程 fake 打标器：成功返回固定标签，或抛异常模拟模型失败；记录调用次数。"""

    def __init__(self, tags=None, error: Exception | None = None):
        self.tags = tags or []
        self.error = error
        self.calls = 0

    def tag_texts(self, title, texts):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return list(self.tags)


class MissedSubmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.prefs = PreferenceService(
            ProfileStore(Path(self.tmp.name) / "prefs.json"),
            feedback_source=self.store.feedback_rows,
            submissions_source=self.store.submission_rows)
        self.prefs.add_tags(["量子计算"], role="seed")

    def _service(self, tagger=None) -> MissedSubmissionService:
        return MissedSubmissionService(self.store, preference=self.prefs, tagger=tagger)

    def _add_alerted_event(self, url: str) -> EventState:
        from tests.helpers import make_article
        art = make_article("s_official", url, "Quantum breakthrough announced",
                           summary="New qubit error correction result.")
        ev = EventState(event_id="ev-q", title="Quantum breakthrough announced",
                        status="verified", alerted=True, tags=["量子计算"])
        ev.articles.append(art)
        self.store.upsert_event(ev)
        self.store.insert_article(art)
        self.store.attach_event(art.article_id, "ev-q")
        return ev

    def test_collected_alerted_stage(self):
        self._add_alerted_event("https://x.com/q1")
        result = self._service(_FakeTagger(tags=["量子计算"])).submit(
            "https://x.com/q1", "Quantum breakthrough announced", "")
        self.assertTrue(result["collected"])
        self.assertEqual(result["stage"], STAGE_COLLECTED_ALERTED)
        self.assertEqual(result["matched_event_id"], "ev-q")
        rows = self.store.submission_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][6], STAGE_COLLECTED_ALERTED)
        self.assertEqual(rows[0][8], ["量子计算"])

    def test_collected_unalerted_reports_scores(self):
        from tests.helpers import make_article
        art = make_article("s_official", "https://x.com/q2", "Quiet quantum note",
                           summary="Minor note.")
        ev = EventState(event_id="ev-q2", title="Quiet quantum note",
                        status="pending", alerted=False,
                        scores_h=10.0, scores_i=20.0, scores_r=30.0)
        ev.articles.append(art)
        self.store.upsert_event(ev)
        self.store.insert_article(art)
        self.store.attach_event(art.article_id, "ev-q2")
        result = self._service().submit("https://x.com/q2", "Quiet quantum note", "")
        self.assertEqual(result["stage"], STAGE_COLLECTED_UNALERTED)
        self.assertIn("R=30", result["detail"], "漏推原因应包含评分依据")
        self.assertIn("不自动改变全局阈值", result["detail"])

    def test_not_collected_and_title_match(self):
        self._add_alerted_event("https://x.com/q1")
        # URL 未收录 → 未采集
        result = self._service().submit("https://elsewhere.com/zzz", "全新标题甲", "")
        self.assertFalse(result["collected"])
        self.assertEqual(result["stage"], STAGE_NOT_COLLECTED)
        # URL 未收录但标题与既有事件一致 → 按标题归到已采集
        result2 = self._service().submit("", "Quantum breakthrough announced", "")
        self.assertEqual(result2["stage"], STAGE_COLLECTED_ALERTED)

    def test_tags_boost_profile_and_relevance(self):
        self._add_alerted_event("https://x.com/q1")
        self._service(_FakeTagger(tags=["量子计算"])).submit(
            "https://x.com/q1", "标题", "")
        w = self.prefs.weights()
        self.assertAlmostEqual(w["量子计算"], 1.0 * 1.6, msg="补投应较强提升标签权重")
        rows = self.store.submission_rows()
        self.assertEqual(rows[0][8], ["量子计算"], "补投标签应记录用于审计")

    def test_tagger_failure_keeps_submission(self):
        rows_before = len(self.store.submission_rows())
        result = self._service(_FakeTagger(error=RuntimeError("model down"))).submit(
            "", "纯标题提交", "")
        self.assertEqual(len(self.store.submission_rows()), rows_before + 1,
                         "打标失败不得丢失提交样本")
        self.assertEqual(result["tags"], [])

    def test_tag_error_distinguishes_failure_causes(self):
        """修复 4：tagger 抛错/未配置/空标签三种原因各自体现在 tag_error。"""
        # tagger 抛错：tag_error 携带异常消息（截断到约 120 字符）
        long_msg = "模型调用失败：网络超时，" + "详细原因" * 100
        result = self._service(_FakeTagger(error=RuntimeError(long_msg))).submit(
            "", "打标异常的全新标题", "")
        self.assertEqual(result["tags"], [])
        self.assertIn("网络超时", result["tag_error"])
        self.assertLessEqual(len(result["tag_error"]), 120, "tag_error 必须简短")

        # tagger 未配置：tag_error 说明未配置
        result2 = self._service(None).submit("", "另一个完全不同的全新标题", "")
        self.assertEqual(result2["tags"], [])
        self.assertIn("未配置", result2["tag_error"])

        # 模型返回空标签：tag_error 说明空标签
        result3 = self._service(_FakeTagger(tags=[])).submit(
            "", "第三个互不相同的全新标题", "")
        self.assertEqual(result3["tags"], [])
        self.assertIn("未返回有效标签", result3["tag_error"])

    def test_successful_tags_have_no_tag_error(self):
        result = self._service(_FakeTagger(tags=["量子计算"])).submit("", "标题", "")
        self.assertEqual(result["tags"], ["量子计算"])
        self.assertNotIn("tag_error", result, "打标成功时不得携带 tag_error")

    def test_empty_submit_rejected(self):
        with self.assertRaises(ValueError):
            self._service().submit("", "  ", "")

    def test_url_only_submit_rejected(self):
        """URL-only 不能假装具备新闻语义：即使提供链接也必须有标题。"""
        with self.assertRaises(ValueError):
            self._service().submit("https://x.com/no-title", "", "")


class DuplicateIdempotencyTests(unittest.TestCase):
    """提交幂等：规范化 URL / 无 URL 同标题命中后不重复写库、打标、加权。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.prefs = PreferenceService(
            ProfileStore(Path(self.tmp.name) / "prefs.json"),
            feedback_source=self.store.feedback_rows,
            submissions_source=self.store.submission_rows)

    def _service(self, tagger=None) -> MissedSubmissionService:
        return MissedSubmissionService(self.store, preference=self.prefs, tagger=tagger)

    def test_normalize_url_rules(self):
        self.assertEqual(normalize_url("HTTPS://Example.com:443/a/1?utm_source=x&b=2&a=1#frag"),
                         "https://example.com/a/1?a=1&b=2")
        self.assertEqual(normalize_url("http://example.com:80"),
                         "http://example.com/")
        self.assertEqual(normalize_url("https://example.com"),
                         "https://example.com/")
        self.assertEqual(normalize_url("https://example.com/p?fbclid=z&spm=y&gclid=w&keep=1"),
                         "https://example.com/p?keep=1")
        self.assertEqual(normalize_url(""), "")

    def test_duplicate_url_variant_not_reweighted(self):
        """同 URL 的 fragment / 跟踪参数变体：重复提交返回既有记录且不再加权。"""
        tagger = _FakeTagger(tags=["量子计算"])
        first = self._service(tagger).submit(
            "https://Example.com:443/a/1?utm_source=feed&id=9", "量子突破发布", "摘要一")
        self.assertFalse(first["duplicate"])
        self.assertAlmostEqual(self.prefs.weights()["量子计算"],
                               PRIOR_SUBMISSION * 1.60, msg="首次提交新标签首轮 1.44")
        second = self._service(_FakeTagger(tags=["量子计算"])).submit(
            "https://example.com/a/1?utm_source=email&id=9#top", "量子突破发布", "摘要二")
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["boosted_tags"], 0, "重复提交不得再次加权")
        self.assertEqual(second["submission_id"], first["submission_id"])
        self.assertEqual(second["tags"], first["tags"], "返回既有记录的标签")
        rows = self.store.submission_rows()
        self.assertEqual(len(rows), 1, "重复提交不得新增记录")
        self.assertEqual(tagger.calls, 1, "重复提交不得再次调用打标器")
        self.assertAlmostEqual(self.prefs.weights()["量子计算"],
                               PRIOR_SUBMISSION * 1.60,
                               msg="重复相同 URL 后权重仍为 1.44")

    def test_duplicate_without_url_same_title(self):
        """双方都无 URL：按压缩空白 + casefold 的标题判重。"""
        service = self._service()
        first = service.submit("", "Quantum  Breakthrough", "")
        second = self._service().submit("", "quantum breakthrough", "")
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["submission_id"], first["submission_id"])
        self.assertEqual(len(self.store.submission_rows()), 1)

    def test_url_vs_no_url_not_duplicate(self):
        """一方有 URL 一方没有：不视为重复。"""
        service = self._service()
        service.submit("https://x.com/p/1", "相同标题", "")
        result = self._service().submit("", "相同标题", "")
        self.assertFalse(result["duplicate"])
        self.assertEqual(len(self.store.submission_rows()), 2)


class TitleSimilarityTests(unittest.TestCase):
    """title_similarity 确定性规则：空文本/完全相同/包含匹配/token 共享。"""

    def test_empty_text_is_zero(self):
        self.assertEqual(title_similarity("", "量子计算突破"), 0.0)
        self.assertEqual(title_similarity("量子计算突破", "   "), 0.0)

    def test_identical_after_normalization_is_one(self):
        self.assertEqual(title_similarity("Quantum  Breakthrough", "quantum breakthrough"), 1.0)
        self.assertEqual(title_similarity("  量子计算突破  ", "量子计算突破"), 1.0)

    def test_containment_scores_at_least_point_nine(self):
        score = title_similarity("Quantum breakthrough announced",
                                 "Quantum breakthrough announced today by researchers")
        self.assertGreaterEqual(score, 0.90)
        reverse = title_similarity("Quantum breakthrough announced today by researchers",
                                   "Quantum breakthrough announced")
        self.assertEqual(reverse, score, "包含匹配应对称")
        # 中文包含：较短方长度 >= 4
        self.assertGreaterEqual(
            title_similarity("量子计算重大突破", "量子计算重大突破发布"), 0.90)

    def test_shared_token_below_two_is_zero(self):
        # 仅共享 1 个 token（"quantum"）：低于要求，相似度为 0
        self.assertEqual(
            title_similarity("Quantum museum opens", "Quantum breakthrough announced"), 0.0)
        # 无共享 token
        self.assertEqual(
            title_similarity("Apple earnings report", "Google smartphone launch"), 0.0)

    def test_approximate_titles_reach_threshold_without_containment(self):
        score = title_similarity(
            "Researchers report quantum breakthrough in error correction",
            "Quantum breakthrough announced")
        self.assertGreaterEqual(score, BEST_MATCH_THRESHOLD)
        self.assertLess(score, 0.90, "非包含情形不得套用包含分数")

    def test_chinese_bigram_overlap_reaches_threshold(self):
        score = title_similarity("量子计算研究取得重大突破", "量子计算领域迎来重大突破进展")
        self.assertGreaterEqual(score, BEST_MATCH_THRESHOLD)

    def test_threshold_constant(self):
        self.assertEqual(BEST_MATCH_THRESHOLD, 0.30)


class FuzzyRetrievalTests(unittest.TestCase):
    """提交后本地模糊检索：事件/文章标题取最佳、多事件选最高分、URL 精确优先、
    低于门槛维持未采集并明确“未推送”、重复提交可凭 matched_event_id 再推送。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.prefs = PreferenceService(
            ProfileStore(Path(self.tmp.name) / "prefs.json"),
            feedback_source=self.store.feedback_rows,
            submissions_source=self.store.submission_rows)

    def _service(self, tagger=None) -> MissedSubmissionService:
        return MissedSubmissionService(self.store, preference=self.prefs, tagger=tagger)

    def _add_event(self, event_id: str, title: str,
                   article_titles: list[tuple[str, str]] | None = None,
                   alerted: bool = True) -> None:
        from tests.helpers import make_article
        ev = EventState(event_id=event_id, title=title, status="verified",
                        alerted=alerted)
        for url, art_title in article_titles or []:
            art = make_article("s_official", url, art_title)
            ev.articles.append(art)
            self.store.insert_article(art)
            self.store.attach_event(art.article_id, event_id)
        self.store.upsert_event(ev)

    def test_approximate_english_title_matches_event(self):
        self._add_event("ev-q", "Quantum breakthrough announced",
                        [("https://x.com/q1", "Quantum breakthrough announced")])
        result = self._service().submit(
            "", "Researchers report quantum breakthrough in error correction", "")
        self.assertEqual(result["matched_event_id"], "ev-q")
        self.assertGreaterEqual(result["match_score"], BEST_MATCH_THRESHOLD)
        self.assertEqual(result["stage"], STAGE_COLLECTED_ALERTED)

    def test_approximate_chinese_title_matches_event(self):
        self._add_event("ev-cn", "量子计算研究取得重大突破", alerted=False)
        result = self._service().submit("", "量子计算领域迎来重大突破进展", "")
        self.assertEqual(result["matched_event_id"], "ev-cn")
        self.assertGreaterEqual(result["match_score"], BEST_MATCH_THRESHOLD)
        self.assertEqual(result["stage"], STAGE_COLLECTED_UNALERTED)

    def test_article_title_hit_while_event_title_differs(self):
        self._add_event("ev-art", "Global chip export rules tighten",
                        [("https://x.com/art1", "Quantum breakthrough announced")])
        result = self._service().submit("", "Quantum breakthrough achieved", "")
        self.assertEqual(result["matched_event_id"], "ev-art",
                         "文章标题命中而事件标题不同时，应通过事件内文章标题匹配")
        self.assertGreaterEqual(result["match_score"], BEST_MATCH_THRESHOLD)

    def test_multiple_events_pick_best_score(self):
        self._add_event("ev-a", "Quantum breakthrough announced",
                        [("https://x.com/a1", "Quantum breakthrough announced")])
        self._add_event("ev-b", "Lab team reports quantum milestone",
                        [("https://x.com/b1", "Quantum breakthrough announced by lab team")])
        result = self._service().submit(
            "", "Quantum breakthrough announced by lab team", "")
        self.assertEqual(result["matched_event_id"], "ev-b")
        self.assertEqual(result["match_score"], 1.0, "与文章标题完全一致应为最高分")

    def test_tie_break_is_deterministic_by_event_id(self):
        self._add_event("ev-t2", "Same Title Here")
        self._add_event("ev-t1", "Same Title Here")
        result = self._service().submit("", "Same Title Here", "")
        self.assertEqual(result["matched_event_id"], "ev-t1",
                         "同分时应保持 event_id 排序后的第一个（仅严格更高才替换）")

    def test_unrelated_title_below_threshold_not_pushed(self):
        self._add_event("ev-q", "Quantum breakthrough announced")
        result = self._service().submit("", "完全无关的烹饪食谱分享", "")
        self.assertFalse(result["collected"])
        self.assertEqual(result["stage"], STAGE_NOT_COLLECTED)
        self.assertEqual(result["matched_event_id"], "")
        self.assertEqual(result["match_score"], 0.0)
        self.assertIn("未找到足够相似的已收录新闻，未推送", result["detail"])

    def test_url_exact_hit_prioritized_with_score_one(self):
        self._add_event("ev-url", "Quantum breakthrough announced",
                        [("https://x.com/q1", "Quantum breakthrough announced")])
        self._add_event("ev-high", "Completely different topic release")
        # 标题与 ev-high 完全一致（模糊分数 1.0），但 URL 精确命中必须优先
        result = self._service().submit("https://x.com/q1",
                                        "Completely different topic release", "")
        self.assertEqual(result["matched_event_id"], "ev-url")
        self.assertEqual(result["match_score"], 1.0)

    def test_duplicate_not_reweighted_but_keeps_match_for_push(self):
        self._add_event("ev-q", "Quantum breakthrough announced")
        tagger = _FakeTagger(tags=["量子计算"])
        first = self._service(tagger).submit("https://Example.com/a?utm_source=x",
                                             "Quantum breakthrough announced", "")
        self.assertEqual(first["matched_event_id"], "ev-q")
        weight_after_first = self.prefs.weights()["量子计算"]
        self.assertAlmostEqual(weight_after_first, PRIOR_SUBMISSION * 1.60)
        second = self._service(_FakeTagger(tags=["量子计算"])).submit(
            "https://example.com/a", "Quantum breakthrough announced", "")
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["boosted_tags"], 0)
        self.assertIsNone(second["match_score"], "重复记录未保存分数时允许为 None")
        self.assertEqual(second["matched_event_id"], "ev-q",
                         "重复提交仍可凭已存 matched_event_id 触发检索推送")
        self.assertEqual(self.prefs.weights()["量子计算"], weight_after_first,
                         "重复提交不得再次加权")
        self.assertEqual(len(self.store.submission_rows()), 1)

    def test_match_does_not_change_event_state(self):
        self._add_event("ev-q", "Quantum breakthrough announced", alerted=True)
        before = {e.event_id: e for e in self.store.load_events()}["ev-q"]
        self._service().submit("", "Quantum breakthrough in error correction", "")
        after = {e.event_id: e for e in self.store.load_events()}["ev-q"]
        self.assertEqual(after.status, before.status, "检索匹配不得修改核验状态")
        self.assertEqual((after.scores_h, after.scores_i, after.scores_r),
                         (before.scores_h, before.scores_i, before.scores_r),
                         "检索匹配不得修改评分")


if __name__ == "__main__":
    unittest.main()
