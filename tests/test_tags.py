"""开放标签服务测试：标签规范化、注册表归并与审计、打标解析/缓存/降级、
兴趣域扩充（子主题方向、去重种子）。

全部离线（fake opener 注入），不访问网络。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from news_sentinel.model_client import ModelClient, ModelConfig
from news_sentinel.tags import (TAG_MAX_CHARS, TagError, TagRegistry, EventTagger,
                                InterestExpander, build_tag_material, normalize_tag,
                                parse_tag_list_output)


class _FakeResp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self, n=-1):
        return self._payload if n < 0 else self._payload[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_client(content: str) -> ModelClient:
    body = json.dumps({"choices": [{"message": {"content": content}}]},
                      ensure_ascii=False).encode("utf-8")
    return ModelClient(ModelConfig(provider="deepseek", api_key="fake-test-key"),
                       opener=lambda request, timeout=None: _FakeResp(body),
                       sleeper=lambda _s: None)


def make_capturing_client(content: str, seen: list, calls: list | None = None) -> ModelClient:
    """捕获请求的 fake 客户端：记录请求（供 prompt 断言）与调用次数（供缓存断言）。"""
    body = json.dumps({"choices": [{"message": {"content": content}}]},
                      ensure_ascii=False).encode("utf-8")

    def opener(request, timeout=None):
        seen.append(request)
        if calls is not None:
            calls.append(1)
        return _FakeResp(body)

    return ModelClient(ModelConfig(provider="deepseek", api_key="fake-test-key"),
                       opener=opener, sleeper=lambda _s: None)


class NormalizeTests(unittest.TestCase):
    def test_basic_normalization(self):
        self.assertEqual(normalize_tag("  AI 大模型 "), "ai 大模型")
        self.assertEqual(normalize_tag("半导体。"), "半导体")
        self.assertEqual(normalize_tag("、天文学、"), "天文学")
        self.assertEqual(normalize_tag("Quantum   Computing"), "quantum computing")

    def test_empty_or_non_string(self):
        self.assertEqual(normalize_tag(""), "")
        self.assertEqual(normalize_tag("！？"), "")
        self.assertEqual(normalize_tag(None), "")
        self.assertEqual(normalize_tag(123), "")

    def test_length_cap_stable(self):
        long = "标" * 100
        cid = normalize_tag(long)
        self.assertLessEqual(len(cid), TAG_MAX_CHARS)
        self.assertEqual(cid, normalize_tag(cid), "规范化结果必须幂等（权重绑定身份）")


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "tags.json"

    def test_alias_merge_keeps_first_display_and_audits_raw(self):
        reg = TagRegistry(self.path)
        c1 = reg.register("量子计算", origin="ai")
        c2 = reg.register("量子计算！", origin="user")
        c3 = reg.register(" 量子计算 ", origin="ai")
        self.assertEqual(c1, c2)
        self.assertEqual(c1, c3)
        entry = reg.entries()[c1]
        self.assertEqual(entry.display, "量子计算")
        self.assertIn("量子计算！", entry.aliases)
        self.assertEqual(entry.origin, "ai", "首注册来源保留")

    def test_different_tags_get_different_ids(self):
        reg = TagRegistry(self.path)
        a = reg.register("半导体")
        b = reg.register("固态电池")
        self.assertNotEqual(a, b)

    def test_save_reload_roundtrip(self):
        reg = TagRegistry(self.path)
        cid = reg.register("量化投资", origin="user")
        reg.save()
        reg2 = TagRegistry(self.path)
        self.assertEqual(reg2.display(cid), "量化投资")
        self.assertEqual(reg2.entries()[cid].origin, "user")

    def test_merge_save_preserves_disk_entries(self):
        reg_a = TagRegistry(self.path)
        a = reg_a.register("标签甲", origin="user")
        reg_a.save()
        reg_b = TagRegistry(self.path)
        b = reg_b.register("标签乙", origin="user")
        reg_b.save()  # 读盘合并，不得覆盖 reg_a 的条目
        reg_c = TagRegistry(self.path)
        self.assertIn(a, reg_c.entries())
        self.assertIn(b, reg_c.entries())

    def test_bad_json_file_falls_back_empty(self):
        self.path.write_text("not json{", encoding="utf-8")
        reg = TagRegistry(self.path)
        self.assertEqual(reg.entries(), {})

    def test_add_alias_governance(self):
        """add_alias 仅对已有 canonical 添加非空别名；重复返回 False；save 后仍可读。"""
        reg = TagRegistry(self.path)
        self.assertFalse(reg.add_alias("不存在", "别名"), "canonical 不存在时返回 False")
        cid = reg.register("财经", origin="user")
        self.assertTrue(reg.add_alias(cid, "金融"))
        self.assertFalse(reg.add_alias(cid, "金融"), "重复别名返回 False")
        self.assertFalse(reg.add_alias(cid, "   "), "空别名返回 False")
        reg.save()
        reg2 = TagRegistry(self.path)
        self.assertIn("金融", reg2.entries()[cid].aliases, "别名随注册表持久化")


class ParseTests(unittest.TestCase):
    def test_plain_json(self):
        tags = parse_tag_list_output('{"tags": ["A", "B"]}', 6)
        self.assertEqual(tags, ["a", "b"])

    def test_fenced_json_and_dedupe_and_cap(self):
        text = '```json\n{"tags": ["固态电池", "固态电池", "", "能源", "x", "y", "z"]}\n```'
        tags = parse_tag_list_output(text, 3)
        self.assertEqual(tags, ["固态电池", "能源", "x"])

    def test_invalid_output_raises_tag_error(self):
        for bad in ("not json", '["array"]', '{"no_tags": []}', '{"tags": "str"}'):
            with self.assertRaises(TagError):
                parse_tag_list_output(bad, 6)


class EventTaggerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = TagRegistry(Path(self.tmp.name) / "tags.json")

    def _tagger(self, content: str) -> EventTagger:
        return EventTagger(make_client(content), self.registry,
                           Path(self.tmp.name) / "tag_cache.json")

    def test_tag_and_register(self):
        content = json.dumps({"tags": ["固态电池", "固态电池", "能源革命！"]}, ensure_ascii=False)
        tags = self._tagger(content).tag_texts("电池突破", ["新型固态电池发布"])
        self.assertEqual(tags, ["固态电池", "能源革命"])
        self.assertIn("固态电池", self.registry.entries())

    def test_cache_hit_avoids_second_model_call(self):
        good = self._tagger(json.dumps({"tags": ["缓存命中"]}, ensure_ascii=False))
        tags = good.tag_texts("同一素材", ["同一摘要"])
        # 第二个 tagger 用坏客户端：命中缓存仍应成功
        bad = self._tagger("definitely not json")
        self.assertEqual(bad.tag_texts("同一素材", ["同一摘要"]), tags)
        # 换素材则解析失败抛 TagError
        with self.assertRaises(TagError):
            bad.tag_texts("全新素材", ["另一摘要"])

    def test_unconfigured_model_raises_tag_error(self):
        client = ModelClient(ModelConfig(provider="custom"))
        tagger = EventTagger(client, self.registry, Path(self.tmp.name) / "c.json")
        with self.assertRaises(TagError):
            tagger.tag_texts("标题", ["摘要"])

    def test_material_truncation(self):
        material = build_tag_material("标" * 500, ["摘要" * 1000] * 10)
        self.assertLessEqual(len(material), 3000)
        self.assertTrue(material.startswith("标题："))


class InterestMatchingTests(unittest.TestCase):
    """兴趣上下文与确定性匹配：手动标签动态生效、别名治理、缓存签名、开放性。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = TagRegistry(Path(self.tmp.name) / "tags.json")
        self.cache_path = Path(self.tmp.name) / "tag_cache.json"

    def test_interest_tag_matched_and_kept_with_open_tags(self):
        """provider 含“雷达”，模型只返回“相控阵雷达”：两者都保留，prompt 含兴趣。"""
        self.registry.register("雷达", origin="user")
        seen: list = []
        client = make_capturing_client('{"tags": ["相控阵雷达"]}', seen)
        tagger = EventTagger(client, self.registry, self.cache_path,
                             interest_provider=lambda: ["雷达"])
        tags = tagger.tag_texts("新型雷达交付", ["相控阵雷达完成测试，探测距离提升"])
        self.assertIn("雷达", tags)
        self.assertIn("相控阵雷达", tags)
        self.assertEqual(tags[0], "雷达", "匹配的兴趣标签应排在最前")
        prompt = seen[0].data.decode("utf-8")
        self.assertIn("雷达", prompt, "兴趣上下文必须进入打标 prompt")
        self.assertIn("仅用于兴趣匹配", prompt, "必须声明不限制开放打标")
        self.assertIn("开放新标签", prompt)

    def test_registered_alias_matches_model_output(self):
        """“财经”登记“金融”为别名后，AI 输出“金融”也能匹配“财经”。"""
        cid = self.registry.register("财经", origin="user")
        self.registry.add_alias(cid, "金融")
        seen: list = []
        client = make_capturing_client('{"tags": ["金融"]}', seen)
        tagger = EventTagger(client, self.registry, self.cache_path,
                             interest_provider=lambda: ["财经"])
        tags = tagger.tag_texts("金融政策发布", ["央行公布新政策"])
        self.assertIn("财经", tags, "登记别名后 AI 输出必须匹配用户标签")
        self.assertIn("金融", tags, "开放标签同时保留")

    def test_new_interest_not_blocked_by_old_cache(self):
        """同一素材先无兴趣打标缓存，再新增“雷达”兴趣后不得沿用旧缓存漏匹配。"""
        self.registry.register("雷达", origin="user")
        seen: list = []
        calls: list = []
        client = make_capturing_client('{"tags": ["相控阵雷达"]}', seen, calls)
        no_interest = EventTagger(client, self.registry, self.cache_path)
        tags1 = no_interest.tag_texts("雷达测试标题", ["相控阵雷达进展摘要"])
        self.assertNotIn("雷达", tags1, "无兴趣上下文时不补用户标签")
        with_interest = EventTagger(client, self.registry, self.cache_path,
                                    interest_provider=lambda: ["雷达"])
        tags2 = with_interest.tag_texts("雷达测试标题", ["相控阵雷达进展摘要"])
        self.assertIn("雷达", tags2, "新增兴趣后不得受旧缓存影响而漏匹配")
        self.assertIn("相控阵雷达", tags2)
        self.assertGreaterEqual(len(calls), 2, "兴趣签名变化应使缓存失效并重新打标")

    def test_cache_hit_still_applies_deterministic_matching(self):
        """缓存命中不联网，但仍执行确定性兴趣匹配。"""
        self.registry.register("雷达", origin="user")
        seen: list = []
        calls: list = []
        client = make_capturing_client('{"tags": ["相控阵雷达"]}', seen, calls)
        tagger = EventTagger(client, self.registry, self.cache_path,
                             interest_provider=lambda: ["雷达"])
        tags1 = tagger.tag_texts("同一标题", ["同一摘要"])
        tags2 = tagger.tag_texts("同一标题", ["同一摘要"])
        self.assertEqual(len(calls), 1, "第二次应命中缓存不再联网")
        self.assertEqual(tags1, tags2)
        self.assertIn("雷达", tags2)
        self.assertIn("相控阵雷达", tags2)

    def test_open_tags_kept_and_ascii_boundary_not_matched(self):
        """开放标签全部保留；ASCII 兴趣变体不得误伤 said 等普通英文单词。"""
        self.registry.register("AI", origin="user")
        seen: list = []
        client = make_capturing_client('{"tags": ["海洋生物", "珊瑚礁"]}', seen)
        tagger = EventTagger(client, self.registry, self.cache_path,
                             interest_provider=lambda: ["ai"])
        tags = tagger.tag_texts(
            "Coral reef survey",
            ["Marine biologists said the coral reefs recover slowly."])
        self.assertNotIn("ai", tags, "said 中的 ai 不得触发兴趣匹配")
        self.assertIn("海洋生物", tags, "开放标签必须保留")
        self.assertIn("珊瑚礁", tags, "开放标签必须保留")

    def test_interest_match_keeps_at_least_one_open_tag_under_cap(self):
        """兴趣命中后总数仍受 max_tags 限制，且不得丢弃全部开放标签。"""
        self.registry.register("雷达", origin="user")
        client = make_client('{"tags": ["相控阵雷达", "国防预算", "军贸出口"]}')
        tagger = EventTagger(client, self.registry, self.cache_path, max_tags=2,
                             interest_provider=lambda: ["雷达"])
        tags = tagger.tag_texts("雷达出口新闻", ["相控阵雷达与国防预算摘要"])
        self.assertLessEqual(len(tags), 2, "总数仍受 max_tags 限制")
        self.assertIn("雷达", tags)
        self.assertTrue(any(t != "雷达" for t in tags), "至少保留一个开放标签")


class InterestExpanderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = TagRegistry(Path(self.tmp.name) / "tags.json")
        self.registry.register("半导体", origin="user")

    def test_expand_registers_candidates(self):
        content = json.dumps({"tags": ["光刻机", "半导体设备", "半导体", ""]}, ensure_ascii=False)
        expander = InterestExpander(make_client(content), self.registry)
        tags = expander.expand(["半导体"])
        self.assertEqual(tags, ["光刻机", "半导体设备"], "种子本身与空标签必须剔除")
        for cid in tags:
            self.assertIn(cid, self.registry.entries())

    def test_empty_seeds_raise(self):
        expander = InterestExpander(make_client('{"tags": ["x"]}'), self.registry)
        with self.assertRaises(TagError):
            expander.expand(["  ", ""])


if __name__ == "__main__":
    unittest.main()
