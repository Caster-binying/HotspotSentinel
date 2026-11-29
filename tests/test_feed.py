"""feed 采集测试：RSS/Atom 本地样本解析、超时重试、大小上限、财联社 JSON 适配、
Google 搜索入口标题后缀清洗。全部离线，不访问网络。
"""
from __future__ import annotations

import hashlib
import json
import unittest
import urllib.parse

from news_sentinel.feed import FeedError, FeedFetcher, parse_date, parse_feed
from news_sentinel.models import parse_iso8601

RSS_SAMPLE = (
    '<?xml version="1.0"?><rss version="2.0"><channel>'
    "<title>Wire Feed</title>"
    "<item><title>First &amp; item</title><link>https://e.example/1</link>"
    "<description><![CDATA[<b>bold</b> body text]]></description>"
    "<pubDate>Tue, 15 Jan 2026 08:00:00 GMT</pubDate></item>"
    "<item><title>Second</title><link>https://e.example/2</link>"
    "<description>plain text</description></item>"
    "</channel></rss>")

ATOM_SAMPLE = (
    '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
    "<title>Atom Feed</title>"
    '<entry><title>Atom one</title><link rel="alternate" href="https://a.example/1"/>'
    "<summary>html <i>cleaned</i> summary</summary>"
    "<updated>2026-01-15T09:00:00Z</updated></entry>"
    '<entry><title>Atom two</title>'
    '<link rel="self" href="https://a.example/self"/>'
    '<link href="https://a.example/2"/>'
    "<content>content body</content>"
    "<published>2026-01-15T09:30:00Z</published></entry>"
    "</feed>")

GOOGLE_RSS_EN_SAMPLE = (
    '<?xml version="1.0"?><rss version="2.0"><channel>'
    "<title>Google News</title>"
    "<item><title>Global markets rally on rate hopes - Reuters</title>"
    "<link>https://news.google.com/rss/articles/g1</link>"
    "<description>markets story</description></item>"
    "<item><title>Plain headline without suffix</title>"
    "<link>https://news.google.com/rss/articles/g2</link>"
    "<description>plain story</description></item>"
    "</channel></rss>")

GOOGLE_RSS_ZH_SAMPLE = (
    '<?xml version="1.0"?><rss version="2.0"><channel>'
    "<title>Google News</title>"
    "<item><title>多国公布新贸易政策 - 新华网</title>"
    "<link>https://news.google.com/rss/articles/g3</link>"
    "<description>cn story</description></item>"
    "<item><title>Side story - 路透社</title>"
    "<link>https://news.google.com/rss/articles/g4</link>"
    "<description>keep suffix story</description></item>"
    "</channel></rss>")

CLS_SAMPLE = json.dumps({
    "errno": 0,
    "data": {
        "roll_data": [
            {"id": 1001, "title": "央行发布公告", "content": "<b>快讯正文</b> 内容 &amp; 更多",
             "ctime": 1763958000, "shareurl": "https://www.cls.cn/detail/1001"},
            {"id": 1002, "title": "", "content": "只有正文没有标题的快讯，标题截取正文前若干字",
             "ctime": "1763958100", "shareurl": ""},
        ]
    }
}, ensure_ascii=False)

CLS_ERRNO_SAMPLE = json.dumps({"errno": 11001, "data": {"roll_data": []}}, ensure_ascii=False)


class ParseFeedTests(unittest.TestCase):
    def test_parse_rss_sample(self):
        items = parse_feed(RSS_SAMPLE.encode("utf-8"))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["title"], "First & item")
        self.assertEqual(items[0]["link"], "https://e.example/1")
        self.assertEqual(items[0]["summary"], "bold body text")
        self.assertNotIn("<b>", items[0]["summary"])
        ts = parse_date(items[0]["published"], 0.0)
        self.assertAlmostEqual(ts, parse_iso8601("2026-01-15T08:00:00Z"), delta=1)

    def test_parse_atom_sample(self):
        items = parse_feed(ATOM_SAMPLE.encode("utf-8"))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["link"], "https://a.example/1")
        self.assertEqual(items[0]["summary"], "html cleaned summary")
        self.assertEqual(items[1]["link"], "https://a.example/2",
                         "rel=self 的 link 不得覆盖 alternate")
        self.assertEqual(items[1]["summary"], "content body")
        self.assertAlmostEqual(parse_date(items[0]["published"], 0.0),
                               parse_iso8601("2026-01-15T09:00:00Z"), delta=1)

    def test_parse_invalid_xml_raises_feed_error(self):
        with self.assertRaises(FeedError):
            parse_feed(b"<rss><channel><item></rss")

    def test_parse_unknown_root_raises_feed_error(self):
        with self.assertRaises(FeedError):
            parse_feed(b"<html><body>hi</body></html>")


class _FakeResp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self, n=-1):
        return self._payload if n < 0 else self._payload[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FetchRetryTests(unittest.TestCase):
    def test_timeout_retries_with_backoff_then_fails(self):
        attempts: list[float] = []
        sleeps: list[float] = []

        def flaky_opener(request, timeout=None):
            attempts.append(timeout)
            raise TimeoutError("simulated timeout")

        fetcher = FeedFetcher(timeout=1.25, max_retries=2, backoff_base=1.0,
                              opener=flaky_opener, sleeper=sleeps.append,
                              clock=lambda: 0.0)
        with self.assertRaises(FeedError):
            fetcher.fetch_bytes("https://example.invalid/feed")
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all(t == 1.25 for t in attempts))
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_timeout_success_on_last_attempt(self):
        state = {"calls": 0}

        def flaky_then_ok(request, timeout=None):
            state["calls"] += 1
            if state["calls"] < 2:
                raise TimeoutError("simulated timeout")
            return _FakeResp(RSS_SAMPLE.encode("utf-8"))

        fetcher = FeedFetcher(max_retries=2, backoff_base=0.0, opener=flaky_then_ok,
                              sleeper=lambda s: None, clock=lambda: 0.0)
        data = fetcher.fetch_bytes("https://example.invalid/feed")
        self.assertIn(b"First &amp; item", data)

    def test_size_cap_fails_without_retry(self):
        calls: list[int] = []

        def big_opener(request, timeout=None):
            calls.append(1)
            return _FakeResp(b"x" * 2_000_001)

        fetcher = FeedFetcher(max_bytes=2_000_000, max_retries=3, opener=big_opener,
                              sleeper=lambda s: None, clock=lambda: 0.0)
        with self.assertRaises(FeedError):
            fetcher.fetch_bytes("https://example.invalid/big")
        self.assertEqual(len(calls), 1, "大小超限属于永久错误，不得重试")

    def test_non_http_url_rejected(self):
        fetcher = FeedFetcher(opener=lambda *a, **k: None)
        with self.assertRaises(FeedError):
            fetcher.fetch_bytes("file:///etc/passwd")

    def test_fetch_source_builds_articles(self):
        def ok_opener(request, timeout=None):
            return _FakeResp(RSS_SAMPLE.encode("utf-8"))

        from news_sentinel.sources import SourceRegistry, default_registry_dict
        registry = SourceRegistry.from_dict(default_registry_dict())
        src = registry.get("bbc_news")
        fetcher = FeedFetcher(opener=ok_opener, clock=lambda: 0.0)
        result = fetcher.fetch_source(src)
        self.assertTrue(result.ok)
        self.assertEqual(len(result.articles), 2)
        art = result.articles[0]
        self.assertEqual(art.source_id, "bbc_news")
        self.assertEqual(art.language, "en")
        self.assertFalse(art.demo)

    def test_fetch_source_without_feed_does_not_invent_articles(self):
        from news_sentinel.sources import SourceRegistry, default_registry_dict
        registry = SourceRegistry.from_dict(default_registry_dict())
        result = FeedFetcher().fetch_source(registry.get("afp"))
        self.assertFalse(result.ok)
        self.assertEqual(result.articles, [])


class GoogleEntrySuffixTests(unittest.TestCase):
    """Google News 限定域名入口：标题尾部 “ - 媒体名” 后缀应去掉，其余标题不变。"""

    @staticmethod
    def _fetch(source_id: str, payload: bytes):
        def ok_opener(request, timeout=None):
            return _FakeResp(payload)

        from news_sentinel.sources import SourceRegistry, default_registry_dict
        registry = SourceRegistry.from_dict(default_registry_dict())
        fetcher = FeedFetcher(opener=ok_opener, clock=lambda: 0.0)
        return fetcher.fetch_source(registry.get(source_id))

    def test_reuters_english_suffix_stripped(self):
        result = self._fetch("reuters", GOOGLE_RSS_EN_SAMPLE.encode("utf-8"))
        self.assertTrue(result.ok)
        self.assertEqual([a.title for a in result.articles],
                         ["Global markets rally on rate hopes",
                          "Plain headline without suffix"])
        self.assertTrue(all(a.source_id == "reuters" and a.language == "en"
                            and not a.demo for a in result.articles))

    def test_xinhua_chinese_suffix_stripped_and_foreign_suffix_kept(self):
        result = self._fetch("xinhua", GOOGLE_RSS_ZH_SAMPLE.encode("utf-8"))
        self.assertTrue(result.ok)
        self.assertEqual([a.title for a in result.articles],
                         ["多国公布新贸易政策",
                          "Side story - 路透社"],
                         "仅去除本来源 name/alias 后缀，其他来源后缀不得误删")
        self.assertTrue(all(a.source_id == "xinhua" and a.language == "zh"
                            for a in result.articles))


class ClsTelegraphTests(unittest.TestCase):
    """财联社电报 JSON 适配：离线 fake opener，校验签名、清洗与失败路径。"""

    FIXED_CLOCK = 1763957900.0

    def _fetch(self, payload: bytes):
        requests = []

        def fake_opener(request, timeout=None):
            requests.append(request)
            return _FakeResp(payload)

        from news_sentinel.sources import SourceRegistry, default_registry_dict
        registry = SourceRegistry.from_dict(default_registry_dict())
        fetcher = FeedFetcher(opener=fake_opener, clock=lambda: self.FIXED_CLOCK)
        result = fetcher.fetch_source(registry.get("cls_cn"))
        return result, requests

    def test_request_has_sign_and_expected_params(self):
        result, requests = self._fetch(CLS_SAMPLE.encode("utf-8"))
        self.assertTrue(result.ok)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        parsed = urllib.parse.urlparse(request.full_url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.path, "/v1/roll/get_roll_list")
        params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        self.assertEqual(params["app"], "CailianpressWeb")
        self.assertEqual(params["os"], "web")
        self.assertEqual(params["sv"], "8.4.6")
        self.assertEqual(params["refresh_type"], "1")
        self.assertEqual(params["rn"], "30")
        self.assertEqual(params["last_time"], str(int(self.FIXED_CLOCK)))
        self.assertEqual(params["category"], "")
        plain = ("app=CailianpressWeb&category=&last_time=1763957900"
                 "&os=web&refresh_type=1&rn=30&sv=8.4.6")
        expected_sign = hashlib.md5(
            hashlib.sha1(plain.encode("utf-8")).hexdigest().encode("utf-8")).hexdigest()
        self.assertEqual(params["sign"], expected_sign, "sign 必须为 SHA-1 十六进制串再取 MD5")
        self.assertEqual(request.get_header("Referer"), "https://www.cls.cn/telegraph")
        self.assertEqual(request.get_header("Accept"), "application/json, text/plain, */*")
        self.assertIn("Mozilla/5.0", request.get_header("User-agent"))

    def test_cls_articles_parsed_and_cleaned(self):
        result, _ = self._fetch(CLS_SAMPLE.encode("utf-8"))
        self.assertTrue(result.ok)
        self.assertEqual(len(result.articles), 2)
        first, second = result.articles
        self.assertEqual(first.source_id, "cls_cn")
        self.assertEqual(first.language, "zh")
        self.assertFalse(first.demo)
        self.assertEqual(first.title, "央行发布公告")
        self.assertEqual(first.url, "https://www.cls.cn/detail/1001")
        self.assertEqual(first.summary, "快讯正文 内容 & 更多")
        self.assertNotIn("<b>", first.summary, "HTML 必须被清洗为纯文本")
        self.assertEqual(first.published_at, 1763958000.0)
        self.assertEqual(second.url, "https://www.cls.cn/detail/1002",
                         "shareurl 缺失时回退 https://www.cls.cn/detail/{id}")
        self.assertTrue(second.title.startswith("只有正文没有标题的快讯"),
                        "标题为空时用正文前 120 字")
        self.assertLessEqual(len(second.title), 120)
        self.assertEqual(second.published_at, 1763958100.0, "字符串 ctime 亦为有效时间")

    def test_cls_errno_nonzero_fails_without_articles(self):
        result, _ = self._fetch(CLS_ERRNO_SAMPLE.encode("utf-8"))
        self.assertFalse(result.ok)
        self.assertEqual(result.articles, [])
        self.assertIn("errno", result.error)

    def test_cls_invalid_json_fails_without_articles(self):
        result, _ = self._fetch(b"<xml>not json at all")
        self.assertFalse(result.ok)
        self.assertEqual(result.articles, [])


if __name__ == "__main__":
    unittest.main()
