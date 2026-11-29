"""偏好服务测试：先验分级、反馈确定性重算（切换/撤销/顺序无关）、
补投强反馈、个性化相关度 R（冷启动/负反馈/恢复/多标签/旧版兼容门）。

全部离线，不访问网络。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from news_sentinel.preferences import (DISLIKE_FACTOR, LIKE_FACTOR, PRIOR_EXPANDED,
                                       PRIOR_SEED, PRIOR_SUBMISSION,
                                       LIKE_STRONG_FACTOR, WEIGHT_MIN,
                                       WEIGHT_REF, PersonalRelevance, PreferenceService,
                                       ProfileStore, InterestProfile,
                                       clamp_weight, compute_weights)


class FakeFeedbackStore:
    """模拟 sentinel.db 反馈表语义：每事件仅保留当前值（切换=替换，撤销=删行）。"""

    def __init__(self):
        self.rows: dict[str, tuple[int, list[str]]] = {}

    def writer(self, event_id, value, tags, source=""):
        if value is None:
            self.rows.pop(event_id, None)
        else:
            self.rows[event_id] = (1 if value > 0 else -1, list(tags))

    def reader(self):
        return [(i, eid, v[0], v[1], 0.0) for i, (eid, v) in enumerate(self.rows.items())]


class ProfileTests(unittest.TestCase):
    def test_role_priority_seed_beats_expanded(self):
        profile = InterestProfile(expanded_tags=["a"])
        self.assertTrue(profile.add("a", role="seed"))
        self.assertEqual(profile.seed_tags, ["a"])
        self.assertEqual(profile.expanded_tags, [])
        self.assertEqual(profile.role_of("a"), "seed")

    def test_remove_clears_all_roles(self):
        profile = InterestProfile(seed_tags=["x"], expanded_tags=["x"])
        self.assertTrue(profile.remove("x"))
        self.assertEqual(profile.all_tags(), [])


class WeightsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fb = FakeFeedbackStore()

    def _service(self, submissions=None) -> PreferenceService:
        return PreferenceService(ProfileStore(Path(self.tmp.name) / "prefs.json"),
                                 feedback_source=self.fb.reader,
                                 submissions_source=submissions or (lambda: []))

    def test_priors_by_role(self):
        svc = self._service()
        svc.add_tags(["种子"], role="seed")
        svc.add_tags(["手动"], role="manual")
        svc.add_tags(["补投"], role="submission")
        svc.add_tags(["扩充"], role="expanded")
        w = svc.weights()
        self.assertEqual(w["种子"], PRIOR_SEED)
        self.assertEqual(w["手动"], PRIOR_SEED)
        self.assertEqual(w["扩充"], PRIOR_EXPANDED)
        self.assertLess(w["扩充"], PRIOR_SEED, "扩充标签初始权重应较温和")

    def test_like_dislike_and_switch_no_double_count(self):
        svc = self._service()
        svc.add_tags(["a"], role="seed")
        svc.record_feedback(self.fb.writer, "e1", 1, ["a"])
        self.assertAlmostEqual(svc.weights()["a"], PRIOR_SEED * LIKE_FACTOR)
        svc.record_feedback(self.fb.writer, "e1", -1, ["a"])  # 切换：替换 +1，不累计
        self.assertAlmostEqual(svc.weights()["a"], PRIOR_SEED * DISLIKE_FACTOR)
        svc.record_feedback(self.fb.writer, "e1", None, ["a"])  # 撤销：回到先验
        self.assertAlmostEqual(svc.weights()["a"], PRIOR_SEED)

    def test_unknown_tags_receive_feedback_weight(self):
        """空档案中的未知 AI 标签也必须被反馈作用：+1 → 1.25，-1 → 0.60。"""
        svc = self._service()
        svc.record_feedback(self.fb.writer, "e1", 1, ["全新AI标签甲"])
        svc.record_feedback(self.fb.writer, "e2", -1, ["全新AI标签乙"])
        w = svc.weights()
        self.assertAlmostEqual(w["全新AI标签甲"], WEIGHT_REF * LIKE_FACTOR)
        self.assertAlmostEqual(w["全新AI标签乙"], WEIGHT_REF * DISLIKE_FACTOR)
        rel = PersonalRelevance(svc)
        r, _ = rel.compute(["全新AI标签乙"], 0.0, False)
        self.assertAlmostEqual(r, 60.0, msg="负反馈单标签权重 0.60 → R=60，低于默认 R_push=70")

    def test_multi_dislike_compounds_with_floor(self):
        svc = self._service()
        svc.add_tags(["b"], role="seed")
        for i in range(10):
            svc.record_feedback(self.fb.writer, f"e{i}", -1, ["b"])
        w = svc.weights()["b"]
        self.assertEqual(w, clamp_weight(PRIOR_SEED * DISLIKE_FACTOR ** 10))
        self.assertGreater(w, 0, "负反馈有下限，正样本可恢复")

    def test_cooccurrence_negative_then_partial_positive_differentiates(self):
        """共现负样本后仅部分标签正样本：财经/政治回升、娱乐保持较低。"""
        svc = self._service()
        svc.record_feedback(self.fb.writer, "e1", -1, ["娱乐", "财经", "政治"])
        svc.record_feedback(self.fb.writer, "e2", 1, ["财经", "政治"])
        w = svc.weights()
        self.assertAlmostEqual(w["娱乐"], WEIGHT_REF * DISLIKE_FACTOR)
        expected_up = WEIGHT_REF * DISLIKE_FACTOR * LIKE_FACTOR
        self.assertAlmostEqual(w["财经"], expected_up)
        self.assertAlmostEqual(w["政治"], expected_up)
        self.assertGreater(w["财经"], w["娱乐"])
        self.assertGreater(w["政治"], w["娱乐"])
        self.assertLess(abs(w["财经"] - w["政治"]), 1e-9)

    def test_weight_cap(self):
        svc = self._service()
        svc.add_tags(["c"], role="seed")
        for i in range(20):
            svc.record_feedback(self.fb.writer, f"e{i}", 1, ["c"])
        self.assertEqual(svc.weights()["c"], clamp_weight(99))

    def test_order_independence(self):
        profile = InterestProfile(seed_tags=["x"], expanded_tags=["y"])
        fb_a = [(1, "e1", 1, ["x", "y"], 1.0), (2, "e2", -1, ["x"], 2.0)]
        fb_b = [(2, "e2", -1, ["x"], 2.0), (1, "e1", 1, ["x", "y"], 1.0)]
        self.assertEqual(compute_weights(profile, fb_a, []),
                         compute_weights(profile, fb_b, []))

    def test_submission_strong_feedback_and_recruitment(self):
        sub_rows = [(1, "u", "t", "s", 0.0, False, "", "", ["已知", "新领域"], "")]
        svc = self._service(submissions=lambda: sub_rows)
        svc.add_tags(["已知"], role="seed")
        w = svc.weights()
        self.assertAlmostEqual(w["已知"], PRIOR_SEED * LIKE_STRONG_FACTOR,
                               msg="补投为较强正反馈")
        self.assertAlmostEqual(w["新领域"], PRIOR_SUBMISSION * LIKE_STRONG_FACTOR,
                               msg="补投新标签以先验 0.9 建立再乘强反馈，首轮 1.44")

    def test_submission_consistent_with_or_without_profile_role(self):
        """同一份提交记录：标签已由服务入 submission 档案与否，计算结果一致。"""
        sub_rows = [(1, "u", "t", "s", 0.0, False, "", "", ["标签甲"], "")]
        svc_with_role = self._service(submissions=lambda: sub_rows)
        svc_with_role.add_tags(["标签甲"], role="submission")
        svc_without_role = self._service(submissions=lambda: sub_rows)
        self.assertAlmostEqual(svc_with_role.weights()["标签甲"],
                               svc_without_role.weights()["标签甲"])
        self.assertAlmostEqual(svc_with_role.weights()["标签甲"],
                               PRIOR_SUBMISSION * LIKE_STRONG_FACTOR,
                               msg="先验 0.9 建立再乘强反馈，两路径同为 1.44")


class RelevanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fb = FakeFeedbackStore()
        self.svc = PreferenceService(ProfileStore(Path(self.tmp.name) / "prefs.json"),
                                     feedback_source=self.fb.reader,
                                     submissions_source=lambda: [])
        self.svc.add_tags(["量子计算"], role="seed")
        self.svc.add_tags(["固态电池"], role="expanded")
        self.rel = PersonalRelevance(self.svc)

    def test_seed_cold_start_reaches_push_threshold(self):
        r, comp = self.rel.compute(["量子计算"], 0.0, False)
        self.assertGreaterEqual(r, 70, "种子标签直接命中应达到个性化推送门槛")
        self.assertGreater(comp["R_personal"], 0)

    def test_expanded_cold_start_below_seed(self):
        r_seed, _ = self.rel.compute(["量子计算"], 0.0, False)
        r_exp, _ = self.rel.compute(["固态电池"], 0.0, False)
        self.assertLess(r_exp, r_seed, "扩充标签初始权重应较温和")
        self.assertGreaterEqual(r_exp, 70, "用户认可的扩充标签初始即可推荐")

    def test_dislike_then_like_recovers(self):
        tags = ["量子计算", "固态电池"]
        r0, _ = self.rel.compute(tags, 0.0, False)
        self.assertGreaterEqual(r0, 70)
        self.svc.record_feedback(self.fb.writer, "e1", -1, tags)
        r1, _ = self.rel.compute(tags, 0.0, False)
        self.assertLess(r1, 70, "不感兴趣应显著降低后续相似新闻推送")
        self.svc.record_feedback(self.fb.writer, "e1", 1, tags)
        r2, _ = self.rel.compute(tags, 0.0, False)
        self.assertGreaterEqual(r2, 70, "正样本可恢复")

    def test_no_stacking_advantage_for_many_tags(self):
        r_one, _ = self.rel.compute(["量子计算"], 0.0, False)
        many = ["量子计算", "无关甲", "无关乙", "无关丙", "无关丁"]
        r_many, comp = self.rel.compute(many, 0.0, False)
        self.assertLessEqual(r_many, r_one + 1e-6,
                             "标签数量多不得获得无限叠加优势")
        self.assertAlmostEqual(comp["R_coverage"], 1 / 5)

    def test_new_domain_independent_of_legacy(self):
        """有个人匹配：凭标签偏好独立计分；无个人匹配：legacy 仅作冷启动回退。"""
        r, comp = self.rel.compute(["量子计算"], 88.0, False)
        self.assertGreaterEqual(r, 88, "个性化分独立达到门槛，不依赖旧版分")
        self.assertFalse(comp["R_legacy_used"])
        r_legacy_on, comp_on = self.rel.compute(["完全未知"], 88.0, True)
        self.assertEqual(r_legacy_on, 88.0,
                         "无任何个人标签匹配时退回已启用的旧版评分（冷启动回退）")
        self.assertTrue(comp_on["R_legacy_used"])
        r_legacy_off, _ = self.rel.compute(["完全未知"], 88.0, False)
        self.assertEqual(r_legacy_off, 0.0, "旧领域关闭且无标签偏好时不推送")

    def test_personal_feedback_not_overridden_by_legacy(self):
        """明确的个人负反馈必须生效：权重压到下限 R=5 时，legacy 90 不得覆盖。"""
        for i in range(6):
            self.svc.record_feedback(self.fb.writer, f"e{i}", -1, ["量子计算"])
        w = self.svc.weights()["量子计算"]
        self.assertAlmostEqual(w, WEIGHT_MIN, msg="多次负反馈到达下限")
        r, comp = self.rel.compute(["量子计算"], 90.0, True)
        self.assertAlmostEqual(r, 5.0, msg="个人反馈压低的 R 不被旧版固定领域 R 覆盖")
        self.assertFalse(comp["R_legacy_used"], "实际使用了个人分，legacy 未启用")
        r_unknown, comp_unknown = self.rel.compute(["完全陌生"], 90.0, True)
        self.assertAlmostEqual(r_unknown, 90.0,
                               msg="只有完全无个人匹配的未知标签事件才回退 legacy")
        self.assertTrue(comp_unknown["R_legacy_used"])

    def test_no_match_zero(self):
        r, _ = self.rel.compute([], 0.0, False)
        self.assertEqual(r, 0.0)


if __name__ == "__main__":
    unittest.main()
