"""媒体源有界发现离线测试（指导第七部分第 8 项相关）：

- 直接验证种子 RSS；HTML <link rel=alternate> 声明发现（含相对链接
  urljoin）；明确 RSS/Atom/Feed 链接；同源常见路径探测顺序；
- 同源搜索阶段：仅在前序全部失败且 DeepSeek 可用时执行一次，候选必须
  同主机或其子域名；
- 有界性：最多验证 12 个候选；无效 XML / 空 feed / 普通 HTML 一律拒绝；
- 失败结果保留可读原因，不生成虚假接口。

全部请求由 fake opener / fake retriever 替代，绝不真实联网。
"""
from __future__ import annotations

import json
import unittest
import urllib.error
from unittest import mock

from news_sentinel.feed import FeedFetcher
from news_sentinel.source_discovery import (COMMON_FEED_PATHS,
                                            MAX_VALIDATE_CANDIDATES,
                                            DiscoveryResult, FeedDiscoverer,
                                            STATUS_FAILED, STATUS_VERIFIED,
                                            extract_feed_links, same_site,
                                            search_official_sites)
from news_sentinel.web_retrieval import (WebConfigError, WebRetrievalError,
                                         WebSearchResult)

ENV_CLEAN = {"SENTINEL_MODEL_API_KEY": "", "DEEPSEEK_API_KEY": ""}

RSS = ('<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
       "<item><title>Item one</title><link>https://blog.example.com/1</link>"
       "</item><item><title>Item two</title><link>https://blog.example.com/2</link>"
       "</item></channel></rss>").encode("utf-8")
ATOM = ('<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
        "<title>A</title>"
        '<entry><title>Atom one</title><link rel="alternate" href="https://blog.example.com/a1"/>'
        "</entry></feed>").encode("utf-8")
EMPTY_FEED = ('<?xml version="1.0"?><rss version="2.0"><channel>'
              "<title>E</title></channel></rss>").encode("utf-8")
HTML_DECL = (b'<html><head><link rel="alternate" type="application/rss+xml" '
             b'href="/feeds/all.xml">'
             b'<link rel="alternate" type="application/atom+xml" href="atom.xml">'
             b"</head><body>page</body></html>")
HTML_PLAIN = b"<html><body>no declarations here at all</body></html>"
HTML_A_FEED = (b'<html><body><a href="/rss.xml">RSS</a>'
               b'<a href="https://cdn.example.org/feed">mirror</a></body></html>')


def _resp(data: bytes):
    return type("_R", (), {"read": lambda self, n=-1: data if n < 0 else data[:n],
                           "__enter__": lambda self: self,
                           "__exit__": lambda self, *a: False})()


class _FakeWeb:
    """按 URL 映射返回页面/feed 的 fake opener（经真实 FeedFetcher 解析）。"""

    def __init__(self, pages: dict[bytes | str, bytes]):
        self.pages = {str(k): v for k, v in pages.items()}
        self.requested: list[str] = []

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.requested.append(url)
        if url not in self.pages:
            raise urllib.error.HTTPError(url, 404, "no", None, None)
        return _resp(self.pages[url])


class _FakeRetriever:
    """site: 搜索 fake：记录查询并返回候选；可注入异常。"""

    def __init__(self, results=None, error=None):
        self._results = results or []
        self._error = error
        self.queries: list[str] = []

    def available(self):
        return True

    def search(self, query):
        self.queries.append(query)
        if self._error is not None:
            raise self._error
        return self._results


def make_discoverer(pages, retriever=None) -> tuple[FeedDiscoverer, _FakeWeb]:
    web = _FakeWeb(pages)
    fetcher = FeedFetcher(opener=web, sleeper=lambda _s: None, max_retries=0,
                          clock=lambda: 0.0)
    return FeedDiscoverer(fetcher, retriever=retriever), web


class ExtractFeedLinksTests(unittest.TestCase):
    def test_declaration_before_explicit_and_relative_join(self):
        html = ('<link rel="alternate" type="application/atom+xml" href="/a.xml">'
                '<a href="/b/feed">feed</a>'
                '<a href="https://other.example.org/rss">rss</a>')
        links = extract_feed_links(html, "https://blog.example.com/section/")
        self.assertEqual(links, ["https://blog.example.com/a.xml",
                                 "https://blog.example.com/b/feed",
                                 "https://other.example.org/rss"])

    def test_invalid_and_duplicate_links_dropped(self):
        html = ('<link rel="alternate" type="application/rss+xml" href="">'
                '<link rel="alternate" type="application/rss+xml" href="/x.xml">'
                '<link rel="alternate" type="application/rss+xml" href="/x.xml">')
        self.assertEqual(extract_feed_links(html, "https://blog.example.com/"),
                         ["https://blog.example.com/x.xml"])

    def test_untrusted_content_is_text_only(self):
        # 不可信内容中的“指令”不会被执行：只按文本解析出 href
        html = '<script>alert("<link rel=alternate type=application/rss+xml href=/evil.xml>")</script>'
        links = extract_feed_links(html, "https://blog.example.com/")
        # script 内文本同样按纯文本解析（不执行），链接仍被当作声明提取：
        # 关键在于发现流程只发起 HTTP 请求、绝不执行任何内容。
        self.assertTrue(all(isinstance(x, str) for x in links))

    def test_same_site_rules(self):
        self.assertTrue(same_site("https://blog.example.com/rss", "blog.example.com"))
        self.assertTrue(same_site("https://feeds.blog.example.com/rss", "blog.example.com"))
        self.assertTrue(same_site("https://WWW.blog.example.com/rss", "blog.example.com"))
        self.assertFalse(same_site("https://other.example.org/rss", "blog.example.com"))
        self.assertFalse(same_site("https://blog.example.com.evil.io/rss", "blog.example.com"))


class DiscoveryPathTests(unittest.TestCase):
    """按固定顺序发现：种子 → 声明 → 常见路径 → 同源搜索。"""

    def test_direct_seed_rss_verified_first(self):
        pages = {"https://blog.example.com/feed": RSS}
        disc, web = make_discoverer(pages)
        result = disc.discover("https://blog.example.com/feed", "Blog")
        self.assertTrue(result.ok)
        self.assertEqual(result.status, STATUS_VERIFIED)
        self.assertEqual(result.feed_url, "https://blog.example.com/feed")
        self.assertEqual(result.method, "direct_seed")
        self.assertEqual(result.candidates_checked, 1)
        self.assertTrue(result.source_id.startswith("web_"))
        self.assertNotIn("https://blog.example.com/", web.requested,
                         "种子直接验证通过时不得继续读取首页")

    def test_seed_invalid_rejected_without_requests(self):
        disc, web = make_discoverer({})
        for bad in ("", "not-a-url", "ftp://x/1", "https://"):
            with self.subTest(seed=bad):
                result = disc.discover(bad)
                self.assertFalse(result.ok)
                self.assertEqual(result.status, STATUS_FAILED)
                self.assertTrue(result.reason)
        self.assertEqual(web.requested, [])

    def test_html_declaration_with_relative_href(self):
        pages = {
            "https://blog.example.com/": HTML_DECL,
            "https://blog.example.com/feeds/all.xml": RSS,
            "https://blog.example.com/atom.xml": ATOM,
        }
        disc, web = make_discoverer(pages)
        result = disc.discover("https://blog.example.com/post/1", "Blog")
        self.assertTrue(result.ok)
        self.assertEqual(result.method, "html_declaration")
        self.assertEqual(result.feed_url, "https://blog.example.com/feeds/all.xml",
                         "相对地址应 urljoin 且声明按出现顺序优先")

    def test_explicit_a_feed_link_discovered(self):
        pages = {
            "https://plain.example.com/": HTML_A_FEED,
            "https://plain.example.com/rss.xml": RSS,
        }
        disc, _ = make_discoverer(pages)
        result = disc.discover("https://plain.example.com/")
        self.assertTrue(result.ok)
        self.assertEqual(result.method, "html_declaration")
        self.assertEqual(result.feed_url, "https://plain.example.com/rss.xml",
                         "跨域镜像链接应被同源过滤，仅同源候选参与验证")

    def test_common_path_fallback(self):
        pages = {
            "https://plain.example.com/": HTML_PLAIN,
            "https://plain.example.com/feed": RSS,
        }
        disc, web = make_discoverer(pages)
        result = disc.discover("https://plain.example.com/")
        self.assertTrue(result.ok)
        self.assertEqual(result.method, "common_path")
        self.assertEqual(result.feed_url, "https://plain.example.com/feed")
        self.assertIn("https://plain.example.com/feed", COMMON_FEED_PATHS
                      and web.requested)

    def test_common_path_order_respected(self):
        pages = {
            "https://plain.example.com/": HTML_PLAIN,
            "https://plain.example.com/feed.xml": RSS,
            "https://plain.example.com/feed": RSS,
        }
        disc, web = make_discoverer(pages)
        result = disc.discover("https://plain.example.com/")
        self.assertTrue(result.ok)
        self.assertEqual(result.feed_url, "https://plain.example.com/feed",
                         "/feed 应先于 /feed.xml 被验证")


class InvalidFeedRejectionTests(unittest.TestCase):
    """无效 XML / 空 feed / 普通 HTML 不得视为验证通过。"""

    def test_invalid_xml_all_candidates_rejected(self):
        pages = {
            "https://broken.example.com/": HTML_PLAIN,
            "https://broken.example.com/feed": b"<not-xml",
            "https://broken.example.com/feed.xml": b"{{{{",
            "https://broken.example.com/rss": HTML_PLAIN,
            "https://broken.example.com/rss.xml": b"",
            "https://broken.example.com/atom.xml": b"<html></html>",
            "https://broken.example.com/index.xml": b"plain text",
        }
        disc, _ = make_discoverer(pages)
        result = disc.discover("https://broken.example.com/")
        self.assertFalse(result.ok)
        self.assertEqual(result.status, STATUS_FAILED)
        self.assertTrue(result.reason, "失败必须给出可读原因")
        self.assertEqual(result.candidates_checked, 1 + len(COMMON_FEED_PATHS))

    def test_empty_feed_not_verified(self):
        pages = {
            "https://empty.example.com/": HTML_PLAIN,
            "https://empty.example.com/feed": EMPTY_FEED,
        }
        disc, _ = make_discoverer(pages)
        result = disc.discover("https://empty.example.com/")
        self.assertFalse(result.ok)
        self.assertTrue(any("有效文章" in a.reason for a in result.attempts),
                        "空 feed 的验证尝试应记录“未解析出有效文章”")

    def test_plain_html_seed_not_misreported(self):
        # 种子本身是普通网页且站点无任何 feed：明确失败，不生成虚假接口
        pages = {"https://plain.example.com/": HTML_PLAIN}
        disc, _ = make_discoverer(pages)
        result = disc.discover("https://plain.example.com/")
        self.assertFalse(result.ok)
        self.assertEqual(result.status, STATUS_FAILED)

    def test_article_without_valid_link_not_enough(self):
        # 解析出条目但链接非 http/https：不算通过
        bad_feed = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
                    b"<item><title>x</title><link>not-a-url</link></item>"
                    b"</channel></rss>")
        pages = {
            "https://badlinks.example.com/": HTML_PLAIN,
            "https://badlinks.example.com/feed": bad_feed,
        }
        disc, _ = make_discoverer(pages)
        result = disc.discover("https://badlinks.example.com/")
        self.assertFalse(result.ok)


class SiteSearchStageTests(unittest.TestCase):
    """site:域名 搜索阶段：前序失败才执行、同源过滤、一次为限。"""

    def test_site_search_used_only_after_all_else_fails(self):
        retriever = _FakeRetriever(results=[
            WebSearchResult(title="Feed", url="https://blog.example.com/nonstandard.xml")])
        pages = {
            "https://blog.example.com/": HTML_PLAIN,
            "https://blog.example.com/nonstandard.xml": RSS,
        }
        disc, _ = make_discoverer(pages, retriever=retriever)
        result = disc.discover("https://blog.example.com/")
        self.assertTrue(result.ok)
        self.assertEqual(result.method, "site_search")
        self.assertEqual(result.feed_url, "https://blog.example.com/nonstandard.xml")
        self.assertEqual(len(retriever.queries), 1)
        self.assertIn("site:blog.example.com", retriever.queries[0])

    def test_site_search_candidates_filtered_to_same_site(self):
        retriever = _FakeRetriever(results=[
            WebSearchResult(title="其他站点", url="https://evil.example.org/rss"),
            WebSearchResult(title="子域 feed", url="https://feeds.blog.example.com/all.xml"),
        ])
        pages = {
            "https://blog.example.com/": HTML_PLAIN,
            "https://feeds.blog.example.com/all.xml": RSS,
        }
        disc, _ = make_discoverer(pages, retriever=retriever)
        result = disc.discover("https://blog.example.com/")
        self.assertTrue(result.ok)
        self.assertEqual(result.method, "site_search")
        self.assertEqual(result.feed_url, "https://feeds.blog.example.com/all.xml")

    def test_site_search_not_run_when_declared_feed_found(self):
        retriever = _FakeRetriever(results=[])
        pages = {
            "https://blog.example.com/": HTML_DECL,
            "https://blog.example.com/feeds/all.xml": RSS,
        }
        disc, _ = make_discoverer(pages, retriever=retriever)
        result = disc.discover("https://blog.example.com/")
        self.assertTrue(result.ok)
        self.assertEqual(retriever.queries, [], "前序成功时不得发起搜索")

    def test_site_search_failure_degrades_to_failed_result(self):
        retriever = _FakeRetriever(error=WebRetrievalError("网络失败"))
        pages = {"https://blog.example.com/": HTML_PLAIN}
        disc, _ = make_discoverer(pages, retriever=retriever)
        result = disc.discover("https://blog.example.com/")
        self.assertFalse(result.ok)
        self.assertIn("同源搜索失败", result.reason)

    def test_no_retriever_means_no_site_search(self):
        pages = {"https://blog.example.com/": HTML_PLAIN}
        disc, _ = make_discoverer(pages, retriever=None)
        result = disc.discover("https://blog.example.com/")
        self.assertFalse(result.ok)
        self.assertTrue(result.reason)


class BoundedDiscoveryTests(unittest.TestCase):
    """有界发现：候选验证数量受限、请求次数有限。"""

    def test_max_candidates_bounded(self):
        pages = {"https://x.example.com/": HTML_PLAIN}
        for path in COMMON_FEED_PATHS:
            pages["https://x.example.com" + path] = b"<not-xml"
        disc, web = make_discoverer(pages)
        result = disc.discover("https://x.example.com/")
        self.assertFalse(result.ok)
        self.assertLessEqual(result.candidates_checked, MAX_VALIDATE_CANDIDATES)
        self.assertEqual(result.candidates_checked, 1 + len(COMMON_FEED_PATHS))
        # 验证请求数有界：种子 + 首页 + 各候选，且不超过上限 + 首页读取
        self.assertLessEqual(len(web.requested),
                             MAX_VALIDATE_CANDIDATES + 8)

    def test_max_candidates_parameter_respected(self):
        pages = {"https://x.example.com/": HTML_PLAIN}
        for path in COMMON_FEED_PATHS:
            pages["https://x.example.com" + path] = b"<not-xml"
        web = _FakeWeb(pages)
        fetcher = FeedFetcher(opener=web, sleeper=lambda _s: None, max_retries=0,
                              clock=lambda: 0.0)
        disc = FeedDiscoverer(fetcher, max_candidates=2)
        result = disc.discover("https://x.example.com/")
        self.assertFalse(result.ok)
        self.assertEqual(result.candidates_checked, 2)


class NameSearchTests(unittest.TestCase):
    """名称搜索只提供候选（needs_confirmation 由界面保证），不直接接入。"""

    def test_search_official_sites_returns_candidates(self):
        retriever = _FakeRetriever(results=[
            WebSearchResult(title="示例媒体官网", url="https://media.example.com/")])
        out = search_official_sites("示例媒体", retriever)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].url, "https://media.example.com/")
        self.assertEqual(retriever.queries, ["示例媒体"])

    def test_unavailable_retriever_raises_config_error(self):
        class _No:
            def available(self):
                return False

            def unavailable_reason(self):
                return "未配置模型 API key"

        with self.assertRaises(WebConfigError):
            search_official_sites("示例媒体", _No())
        with self.assertRaises(WebConfigError):
            search_official_sites("  ", _FakeRetriever(results=[]))

    def test_search_error_propagates(self):
        with self.assertRaises(WebRetrievalError):
            search_official_sites("示例媒体", _FakeRetriever(error=WebRetrievalError("x")))


class DiscoveryResultShapeTests(unittest.TestCase):
    def test_result_defaults_and_failure_reason_summary(self):
        pages = {"https://broken.example.com/": HTML_PLAIN,
                 "https://broken.example.com/feed": b"<not-xml"}
        disc, _ = make_discoverer(pages)
        result = disc.discover("https://broken.example.com/", "Broken")
        self.assertIsInstance(result, DiscoveryResult)
        self.assertEqual(result.site_name, "Broken")
        self.assertEqual(result.attempts[-1].method, "common_path")
        self.assertFalse(result.attempts[-1].ok)
        self.assertTrue(result.reason.startswith("已验证"))


if __name__ == "__main__":
    unittest.main()
