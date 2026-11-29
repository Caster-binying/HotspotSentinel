"""动态来源注册与持久化离线测试（指导第七部分第 7 项）：

- web_ 来源 ID 同域幂等（去 www./端口/跟踪参数、大小写归一）；
- make_web_source 初始值：grade=None、feed_url=None、feed_available=False、
  feed_status=discovered_unverified、organization_id=source_id、
  editorial_enabled=True；
- DynamicSourceStore：独立持久化、原子替换、加锁、同 source_id 幂等、
  update_feed / mark_failed、损坏文件安全回退；
- SourceRegistry：重启合并、静态来源不被动态来源覆盖、update 后下一轮
  feed_sources() 即可见、is_dynamic / dynamic_sources；
- 静态 sources.json 文件内容绝不被写操作改写。

全部文件在临时目录，绝不触碰工程真实 data/。
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from news_sentinel.models import Source
from news_sentinel.sources import (DISCOVERED_SOURCES_VERSION,
                                   FEED_STATUS_DISCOVERED_UNVERIFIED,
                                   FEED_STATUS_VERIFIED, DynamicSourceStore,
                                   SourceRegistry, default_registry_dict,
                                   make_web_source, normalize_site_domain,
                                   web_source_id_for_url)


class WebSourceIdTests(unittest.TestCase):
    def test_same_domain_idempotent(self):
        variants = [
            "https://WWW.Example.com:443/a/1?utm_source=x#frag",
            "https://www.example.com/b",
            "http://example.com:80/c",
            "EXAMPLE.com",
        ]
        ids = {web_source_id_for_url(v) for v in variants}
        self.assertEqual(len(ids), 1, "同域（含 www/端口/参数变体）必须同 ID")
        self.assertTrue(ids.pop().startswith("web_"))

    def test_different_subdomain_distinct_id(self):
        a = web_source_id_for_url("https://news.example.com/1")
        b = web_source_id_for_url("https://example.com/1")
        self.assertNotEqual(a, b)

    def test_empty_input_returns_empty(self):
        self.assertEqual(web_source_id_for_url(""), "")
        self.assertEqual(web_source_id_for_url("not a url"), "")

    def test_normalize_site_domain(self):
        self.assertEqual(normalize_site_domain("https://www.Example.com:443/a"),
                         "example.com")
        self.assertEqual(normalize_site_domain("example.com"), "example.com")
        self.assertEqual(normalize_site_domain("ftp://x.com"), "")
        self.assertEqual(normalize_site_domain(""), "")


class MakeWebSourceTests(unittest.TestCase):
    def test_initial_values_ungraded(self):
        src = make_web_source("https://www.example.com/a/1", site_name="示例媒体",
                              discovered_at=123.0)
        self.assertEqual(src.source_id, web_source_id_for_url("https://example.com"))
        self.assertEqual(src.name, "示例媒体")
        self.assertIsNone(src.grade, "动态来源 grade 必须为 None")
        self.assertIsNone(src.feed_url)
        self.assertFalse(src.feed_available)
        self.assertEqual(src.feed_status, FEED_STATUS_DISCOVERED_UNVERIFIED)
        self.assertEqual(src.organization_id, src.source_id)
        self.assertTrue(src.editorial_enabled)
        self.assertTrue(src.discovered)
        self.assertEqual(src.homepage, "https://example.com/")
        self.assertFalse(src.excluded_local)
        self.assertFalse(src.demo_only)

    def test_verified_variant(self):
        src = make_web_source("https://example.com/", feed_url="https://example.com/rss",
                              feed_status=FEED_STATUS_VERIFIED)
        self.assertEqual(src.feed_url, "https://example.com/rss")
        self.assertTrue(src.feed_available)
        self.assertEqual(src.feed_status, FEED_STATUS_VERIFIED)
        self.assertIsNone(src.grade)

    def test_invalid_seed_raises(self):
        with self.assertRaises(ValueError):
            make_web_source("")


class DynamicSourceStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "discovered_sources.json"

    def test_persist_and_reload(self):
        store = DynamicSourceStore(self.path)
        src = make_web_source("https://example.com/a", site_name="示例媒体",
                              discovered_at=10.0)
        self.assertTrue(store.upsert_source(src))
        reloaded = DynamicSourceStore(self.path).load()
        self.assertEqual(len(reloaded), 1)
        back = reloaded[0]
        self.assertEqual(back.source_id, src.source_id)
        self.assertEqual(back.name, "示例媒体")
        self.assertIsNone(back.grade)
        self.assertEqual(back.homepage, "https://example.com/")
        self.assertEqual(back.discovered_at, 10.0)

    def test_same_source_id_upsert_is_idempotent(self):
        store = DynamicSourceStore(self.path)
        a = make_web_source("https://www.example.com/a", site_name="旧名")
        b = make_web_source("https://example.com/b", site_name="新名")
        store.upsert_source(a)
        self.assertFalse(store.upsert_source(b), "同 ID 二次写入应为更新而非新增")
        loaded = DynamicSourceStore(self.path).load()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].name, "新名")

    def test_rejects_non_web_prefix(self):
        store = DynamicSourceStore(self.path)
        with self.assertRaises(ValueError):
            store.upsert_source(Source(source_id="reuters", name="Reuters"))

    def test_update_feed_and_mark_failed(self):
        store = DynamicSourceStore(self.path)
        store.upsert_source(make_web_source("https://example.com/a", discovered_at=1.0))
        source_id = web_source_id_for_url("https://example.com/a")
        self.assertTrue(store.update_feed(source_id, "https://example.com/rss",
                                          note="已验证", now=2.0))
        loaded = DynamicSourceStore(self.path).load()
        self.assertEqual(loaded[0].feed_url, "https://example.com/rss")
        self.assertTrue(loaded[0].feed_available)
        self.assertEqual(loaded[0].feed_status, FEED_STATUS_VERIFIED)
        self.assertTrue(store.mark_failed(source_id, "接口失效", now=3.0))
        loaded = DynamicSourceStore(self.path).load()
        self.assertEqual(loaded[0].feed_status, "discovery_failed")
        self.assertEqual(loaded[0].discovery_note, "接口失效")
        self.assertFalse(store.update_feed("web_missing.example.com", "https://x"),
                         "不存在的来源不得凭空更新")

    def test_missing_or_corrupt_file_safe(self):
        self.assertEqual(DynamicSourceStore(self.path).load(), [])
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(DynamicSourceStore(self.path).load(), [])
        self.path.write_text('{"version": 1, "sources": ["bad", null, 3]}',
                             encoding="utf-8")
        self.assertEqual(DynamicSourceStore(self.path).load(), [],
                         "非法条目应被丢弃而非崩溃")

    def test_atomic_write_leaves_valid_json(self):
        store = DynamicSourceStore(self.path)
        for i in range(5):
            store.upsert_source(make_web_source(f"https://s{i}.example.com/a"))
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], DISCOVERED_SOURCES_VERSION)
        self.assertEqual(len(data["sources"]), 5)
        self.assertFalse(self.path.with_name(
            self.path.name + ".tmp").exists(), "临时文件应被原子替换清理")

    def test_concurrent_upsert_thread_safe(self):
        store = DynamicSourceStore(self.path)
        errors: list[Exception] = []

        def worker(i: int) -> None:
            try:
                for _ in range(10):
                    store.upsert_source(make_web_source("https://example.com/a",
                                                        site_name=f"名{i}"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        loaded = DynamicSourceStore(self.path).load()
        self.assertEqual(len(loaded), 1, "并发同源写入必须幂等")


class RegistryMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.static_path = Path(self.tmp.name) / "sources.json"
        with open(self.static_path, "w", encoding="utf-8") as f:
            json.dump(default_registry_dict(), f, ensure_ascii=False)
        self.static_bytes = self.static_path.read_bytes()
        self.dyn_path = Path(self.tmp.name) / "discovered_sources.json"

    def test_restart_merge_keeps_static_file_untouched(self):
        store = DynamicSourceStore(self.dyn_path)
        store.upsert_source(make_web_source("https://example.com/a",
                                            site_name="示例媒体"))
        registry = SourceRegistry.load_with_dynamic(self.static_path, self.dyn_path)
        source_id = web_source_id_for_url("https://example.com/a")
        merged = registry.get(source_id)
        self.assertIsNotNone(merged)
        self.assertEqual(merged.name, "示例媒体")
        self.assertIsNone(merged.grade)
        self.assertTrue(registry.is_dynamic(source_id))
        self.assertFalse(registry.is_dynamic("reuters"))
        self.assertIn("reuters", [s.source_id for s in registry.all_sources()])
        self.assertEqual([s.source_id for s in registry.dynamic_sources()],
                         [source_id])
        self.assertEqual(self.static_path.read_bytes(), self.static_bytes,
                         "静态 sources.json 绝不得被改写")

    def test_static_source_never_overwritten_by_dynamic(self):
        registry = SourceRegistry.load_with_dynamic(self.static_path, self.dyn_path)
        fake_static = Source(source_id="reuters", name="假路透", grade=None,
                             feed_url="https://fake/feed")
        self.assertFalse(registry.add_dynamic(fake_static),
                         "静态来源 ID 不得被动态来源覆盖")
        self.assertEqual(registry.get("reuters").name, "Reuters")
        merge_result = registry.merge_dynamic([fake_static])
        self.assertEqual(merge_result, 0)
        self.assertEqual(registry.get("reuters").grade, "A")

    def test_dynamic_add_and_update_feed_visible_next_round(self):
        registry = SourceRegistry.load_with_dynamic(self.static_path, self.dyn_path)
        source_id = web_source_id_for_url("https://example.com/a")
        self.assertNotIn(source_id, [s.source_id for s in registry.feed_sources()])
        self.assertTrue(registry.add_dynamic(
            make_web_source("https://example.com/a", site_name="示例媒体")))
        self.assertNotIn(source_id, [s.source_id for s in registry.feed_sources()],
                         "未验证 feed 的动态来源不得进入采集列表")
        self.assertTrue(registry.update_dynamic_feed(
            source_id, "https://example.com/rss", note="已验证"))
        self.assertIn(source_id, [s.source_id for s in registry.feed_sources()],
                      "更新后下一轮 feed_sources() 即可见（无需重启）")
        self.assertEqual(registry.get(source_id).feed_url, "https://example.com/rss")
        self.assertIsNone(registry.get(source_id).grade,
                          "接入 feed 也不得提升可信等级")

    def test_update_dynamic_failure(self):
        registry = SourceRegistry.load_with_dynamic(self.static_path, self.dyn_path)
        source_id = web_source_id_for_url("https://example.com/a")
        registry.add_dynamic(make_web_source("https://example.com/a"))
        self.assertTrue(registry.update_dynamic_failure(source_id, "发现失败原因"))
        self.assertEqual(registry.get(source_id).feed_status, "discovery_failed")
        self.assertFalse(registry.update_dynamic_failure("reuters", "x"),
                         "静态来源不得被标失败")
        self.assertFalse(registry.update_dynamic_feed("reuters", "https://x"),
                         "静态来源不得被动态更新改写")

    def test_pipeline_accepts_dynamic_source_articles_ungraded(self):
        """动态来源文章可经 Pipeline 入库（采集启用），但 origin 不可靠。"""
        from tests.helpers import FakeClock, make_settings
        from news_sentinel.models import Article
        from news_sentinel.pipeline import Pipeline
        from news_sentinel.scoring import Scorer, default_scoring_dict
        from news_sentinel.storage import Store
        registry = SourceRegistry.load_with_dynamic(self.static_path, self.dyn_path)
        source_id = web_source_id_for_url("https://example.com/a")
        registry.add_dynamic(make_web_source("https://example.com/a"))
        registry.update_dynamic_feed(source_id, "https://example.com/rss")
        store = Store(":memory:")
        self.addCleanup(store.close)
        pipeline = Pipeline(store, registry, Scorer(default_scoring_dict()),
                            lambda: make_settings(), clock=FakeClock())
        art = Article(article_id="ar-web-1", source_id=source_id,
                      url="https://example.com/a/1", title="动态来源文章标题",
                      summary="摘要", published_at=100.0, fetched_at=100.0)
        result = pipeline.process([art])
        self.assertEqual(result.accepted, 1, "editorial_enabled 的动态来源允许采集")
        self.assertEqual(result.rejected, 0)
        events = store.load_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].status, "pending")
        origins = pipeline.compute_origins(events[0].articles)
        self.assertFalse(any(o.reliable for o in origins),
                         "未分级动态来源不得计入可靠来源")


if __name__ == "__main__":
    unittest.main()
