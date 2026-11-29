"""Pipeline 提醒新增字段测试：detail_url 选择策略与 source_material 上限。

全部使用临时数据库与固定时钟，不访问网络。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from news_sentinel import models as m
from news_sentinel.models import Alert
from news_sentinel.pipeline import Pipeline

from tests.helpers import (BASE_TIME, FakeClock, TEST_ORIGIN_MAP, make_article,
                           make_pipeline, make_store)

LONG_SUMMARY = ("The test authority reported detailed situation developments. " * 60)
LONG_TITLE_PREFIX = "Rescue update after 6.5 earthquake in test city "


def verified_quake(pipe, extra=None):
    """构建一个已核验地震事件并返回其提醒（3 个独立可靠 origin）。"""
    arts = [
        make_article("wire", "https://t.test/quake/w",
                     "Major 6.5 earthquake hits test city, rescue underway",
                     "A 6.5 magnitude earthquake hit test city.",
                     published_at=BASE_TIME - 100 * 60, origin_id="org-wire"),
        make_article("media_two", "https://t.test/quake/m2",
                     "6.5 earthquake strikes test city, buildings damaged",
                     "Buildings were damaged in test city after the 6.5 earthquake.",
                     published_at=BASE_TIME - 80 * 60, origin_id="org-media-two"),
        make_article("media_three", "https://t.test/quake/m3",
                     "Earthquake of magnitude 6.5 damages test city",
                     "The earthquake of magnitude 6.5 caused damage across test city.",
                     published_at=BASE_TIME - 60 * 60, origin_id="org-media-three"),
    ]
    arts.extend(extra or [])
    return pipe.process(arts, origin_map=TEST_ORIGIN_MAP)


class DetailUrlTests(unittest.TestCase):
    def test_default_fields_keep_constructor_compatible(self):
        alert = Alert(event_id="ev", title="t", summary="s", domain="general",
                      status="verified", origin_count=1)
        self.assertEqual(alert.detail_url, "")
        self.assertEqual(alert.source_material, "")
        self.assertEqual(alert.summary_status, "")

    def test_prefers_reliable_and_newest_article(self):
        # 全体最新的一篇属于不可靠 origin（未知等级），必须让位于可靠且较新的一篇。
        unreliable_newest = make_article(
            "unknown_outlet", "https://t.test/quake/unknown",
            "Earthquake rumored around test city", "Rumors spread about the quake.",
            published_at=BASE_TIME - 10 * 60, origin_id="org-unknown-x")
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = verified_quake(pipe, extra=[unreliable_newest])
            self.assertEqual(len(result.alerts), 1)
            alert = result.alerts[0]
            self.assertEqual(alert.detail_url, "https://t.test/quake/m3",
                             "应选可靠 origin 中最新的一篇，而非不可信的最新文章")

    def test_ignores_non_http_urls(self):
        file_article = make_article("media_two", "file:///C:/reports/quake.html",
                                    "6.5 earthquake strikes test city, buildings damaged",
                                    "Buildings were damaged in test city.",
                                    published_at=BASE_TIME - 10 * 60,
                                    origin_id="org-media-two")
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = verified_quake(pipe, extra=[file_article])
            self.assertEqual(len(result.alerts), 1)
            alert = result.alerts[0]
            self.assertTrue(alert.detail_url.startswith("https://"),
                            "file:// 不得成为详情链接")
            self.assertNotEqual(alert.detail_url, "file:///C:/reports/quake.html")

    def test_empty_when_no_valid_url(self):
        # 与现有联合通道场景一致（S 级单源 I>=80 且 R>=70），保证产生联合提醒
        # 后再校验空链接。
        art = make_article(
            "s_official", "not-a-valid-url",
            "DemoFrontier Lab announces emergency global release of Aurora-1 language model, scores 89.2 on reasoning benchmark",
            "The DemoFrontier Lab on Friday announced the emergency worldwide release of Aurora-1, "
            "a large language model for reasoning tasks, reporting 89.2 points on a public "
            "benchmark for the global AI industry and market.",
            published_at=BASE_TIME - 60)
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = pipe.process([art])
            self.assertEqual(len(result.alerts), 1, "前提：本场景应产生一条联合提醒")
            self.assertEqual(result.alerts[0].streams,
                             [m.STREAM_MAJOR, m.STREAM_INTEREST],
                             "前提：应为默认规则下的联合推送")
            self.assertEqual(result.alerts[0].detail_url, "",
                             "无有效链接时必须为空，不伪造 URL")


class SourceMaterialTests(unittest.TestCase):
    def test_includes_source_id_title_summary(self):
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = verified_quake(pipe)
            self.assertEqual(len(result.alerts), 1)
            material = result.alerts[0].source_material
            self.assertIn("source_id=wire", material)
            self.assertIn("Test Wire Agency（A）", material, "保留来源名")
            self.assertIn("Major 6.5 earthquake hits test city", material, "保留标题")
            self.assertIn("A 6.5 magnitude earthquake hit test city.", material, "保留摘要")

    def test_at_most_six_articles(self):
        extra = [make_article(
            "media_one", f"https://t.test/quake/rep{i}",
            f"Rescue update {i} after 6.5 earthquake in test city",
            "Rescue work continued in test city after the earthquake.",
            published_at=BASE_TIME - (50 - i) * 60, origin_id="org-wire")
            for i in range(7)]
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = verified_quake(pipe, extra=extra)
            self.assertEqual(len(result.alerts), 1)
            material = result.alerts[0].source_material
            self.assertEqual(material.count("[来源 "), 6, "最多汇总 6 篇报道")

    def test_total_and_item_hard_limits(self):
        extra = [make_article(
            "media_one", f"https://t.test/quake/long{i}",
            (LONG_TITLE_PREFIX * 4) + str(i),
            LONG_SUMMARY, published_at=BASE_TIME - (50 - i) * 60, origin_id="org-wire")
            for i in range(7)]
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = verified_quake(pipe, extra=extra)
            material = result.alerts[0].source_material
            self.assertLessEqual(len(material), Pipeline._MATERIAL_MAX_CHARS,
                                 "总上下文必须有硬上限（约 8000 字符）")
            for block in material.split("[来源 ")[1:]:
                # 非末尾块带有拼接分隔符尾部换行，测量前去掉
                summary_part = block.split("摘要：", 1)[-1].strip()
                self.assertLessEqual(len(summary_part), Pipeline._MATERIAL_ITEM_SUMMARY_CHARS,
                                     "单篇摘要上限约 1200 字符")

    def test_prefers_reliable_articles_over_unreliable(self):
        unreliable = make_article("unknown_outlet", "https://t.test/quake/u1",
                                  "Earthquake rumored around test city",
                                  "Rumors spread about the quake.",
                                  published_at=BASE_TIME - 10 * 60,
                                  origin_id="org-unknown-x")
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = verified_quake(pipe, extra=[unreliable])
            material = result.alerts[0].source_material
            self.assertIn("source_id=wire", material, "可靠来源必须进入素材")
            self.assertNotIn("org-unknown-x", material,
                             "不可靠 origin 不应在可靠来源充足时进入素材")

    def test_database_keeps_original_articles_only(self):
        """source_material 是展示侧临时上下文，事件库原文保持不变。"""
        with tempfile.TemporaryDirectory() as tmp, make_store(Path(tmp)) as store:
            pipe = make_pipeline(store, FakeClock())
            result = verified_quake(pipe)
            alert = result.alerts[0]
            self.assertTrue(alert.source_material)
            ev = [e for e in store.load_events() if e.event_id == alert.event_id][0]
            self.assertNotIn("source_material", ev.__dataclass_fields__)
            self.assertEqual(ev.articles[0].title,
                             "Major 6.5 earthquake hits test city, rescue underway",
                             "数据库原文不得改写")


if __name__ == "__main__":
    unittest.main()
