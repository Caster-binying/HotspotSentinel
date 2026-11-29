"""真实 RSS 2.0 / Atom 采集，以及财联社电报 JSON 专用适配。

- HTTP：必须超时、响应大小上限、有限重试、指数退避；仅 http/https。
- 解析：xml.etree.ElementTree，按本地名匹配以兼容命名空间；文本一律清洗为纯文本。
- 财联社（cls_cn）为网页电报 JSON 入口（非 RSS），由内置适配器按官方前端签名规则采集。
- Google News 限定域名搜索入口仅作传输通道：条目标题尾部的 “ - 媒体名” 后缀会被去掉。
- 失败时返回失败状态，绝不伪造文章。
"""
from __future__ import annotations

import email.utils
import hashlib
import html
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime

from .models import Article, Source, sha1_id

USER_AGENT = "HotspotSentinel/0.1 (local personal news ticker; standard-library client)"

_GOOGLE_SEARCH_PREFIX = "https://news.google.com/rss/search"

_CLS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Referer": "https://www.cls.cn/telegraph",
    "Accept": "application/json, text/plain, */*",
}

_TAG_STRIP_SCRIPT = re.compile(r"(?is)<(script|style)\b.*?</\1>")
_TAG_STRIP = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


class FeedError(Exception):
    """采集失败（含原因）。"""


class _PermanentError(Exception):
    """不可重试错误（大小超限、HTTP 4xx、非法 URL 等）。"""


def clean_text(raw: str) -> str:
    """远程内容一律按不可信纯文本处理：去 HTML 标签、反转义、压缩空白。"""
    if not raw:
        return ""
    s = _TAG_STRIP_SCRIPT.sub(" ", raw)
    s = _TAG_STRIP.sub(" ", s)
    s = html.unescape(s)
    return _WS.sub(" ", s).strip()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _children(el, name):
    return [c for c in el if _local(c.tag) == name]


def _text(el) -> str:
    if el is None:
        return ""
    return clean_text("".join(el.itertext()))


def parse_date(value: str, fallback: float) -> float:
    if value:
        try:
            dt = email.utils.parsedate_to_datetime(value)
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=__import__("datetime").timezone.utc)
                return dt.timestamp()
        except (TypeError, ValueError, OverflowError):
            pass
        try:
            iso = value.strip()
            if iso.endswith("Z"):
                iso = iso[:-1] + "+00:00"
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=__import__("datetime").timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    return fallback


def parse_feed(data: bytes) -> list[dict]:
    """解析 RSS 2.0 或 Atom，返回 [{title, link, summary, published, id}]。"""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise FeedError(f"XML 解析失败: {exc}") from exc
    tag = _local(root.tag)
    items: list[dict] = []
    if tag == "rss":
        channel = _child(root, "channel")
        if channel is None:
            channel = root
        for item in _children(channel, "item"):
            items.append({
                "title": _text(_child(item, "title")),
                "link": _text(_child(item, "link")),
                "summary": _text(_child(item, "description")),
                "published": _text(_child(item, "pubDate")),
                "id": _text(_child(item, "guid")),
            })
    elif tag == "feed":
        for entry in _children(root, "entry"):
            link = ""
            for l in _children(entry, "link"):
                rel = l.get("rel") or "alternate"
                if rel == "alternate":
                    link = l.get("href") or ""
                    break
            if not link and _children(entry, "link"):
                link = _children(entry, "link")[0].get("href") or ""
            items.append({
                "title": _text(_child(entry, "title")),
                "link": link,
                "summary": _text(_first(_child(entry, "summary"), _child(entry, "content"))),
                "published": _text(_first(_child(entry, "published"), _child(entry, "updated"))),
                "id": _text(_child(entry, "id")),
            })
    else:
        raise FeedError(f"无法识别的 feed 类型: {tag}")
    return [i for i in items if i["title"] and i["link"]]


def _first(a, b):
    return a if a is not None else b


def _strip_google_source_suffix(title: str, source: Source) -> str:
    """去掉 Google News 搜索入口标题尾部的 “ - 媒体名” 后缀（name 或任一 alias）。

    只处理以 “ - ” 加来源标签结尾的标题，其余标题原样返回。
    """
    for label in [source.name, *source.aliases]:
        label = label.strip()
        if not label:
            continue
        suffix = f" - {label}"
        if title.endswith(suffix):
            return title[: -len(suffix)].strip()
    return title


@dataclass
class FetchResult:
    source_id: str
    ok: bool
    articles: list = field(default_factory=list)
    error: str = ""
    status_text: str = ""


class FeedFetcher:
    """可注入 opener / sleeper / clock，便于确定性测试。"""

    def __init__(self, timeout: float = 15.0, max_bytes: int = 2_000_000,
                 max_retries: int = 2, backoff_base: float = 1.0, backoff_cap: float = 8.0,
                 opener=None, sleeper=time.sleep, clock=time.time,
                 user_agent: str = USER_AGENT):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self._opener = opener or urllib.request.urlopen
        self._sleeper = sleeper
        self._clock = clock
        self.user_agent = user_agent

    def fetch_bytes(self, url: str, extra_headers: dict | None = None) -> bytes:
        if not url.startswith(("http://", "https://")):
            raise FeedError("仅允许 http/https URL")
        headers = {"User-Agent": self.user_agent}
        if extra_headers:
            headers.update(extra_headers)
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                request = urllib.request.Request(url, headers=headers)
                with self._opener(request, timeout=self.timeout) as resp:
                    data = resp.read(self.max_bytes + 1)
                if len(data) > self.max_bytes:
                    raise _PermanentError(f"响应超过大小上限 {self.max_bytes} 字节")
                return data
            except _PermanentError as exc:
                raise FeedError(str(exc)) from exc
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if exc.code not in (429, 500, 502, 503, 504):
                    raise FeedError(f"HTTP {exc.code}") from exc
            except (urllib.error.URLError, socket.timeout, TimeoutError, OSError, ValueError) as exc:
                last_exc = exc
            if attempt < self.max_retries:
                delay = min(self.backoff_cap, self.backoff_base * (2 ** attempt))
                self._sleeper(delay)
        raise FeedError(f"重试 {self.max_retries} 次后仍失败: {last_exc}")

    def _cls_request_url(self, base_url: str) -> str:
        """构造财联社电报列表请求 URL（含官方前端同款 sign：SHA-1 后再 MD5）。"""
        params = {
            "app": "CailianpressWeb",
            "os": "web",
            "sv": "8.4.6",
            "refresh_type": 1,
            "rn": 30,
            "last_time": int(self._clock()),
            "category": "",
        }
        plain = "&".join(f"{key}={value}" for key, value in sorted(params.items()))
        sha1_hex = hashlib.sha1(plain.encode("utf-8")).hexdigest()
        params["sign"] = hashlib.md5(sha1_hex.encode("utf-8")).hexdigest()
        return f"{base_url}?{urllib.parse.urlencode(params)}"

    def _fetch_cls_cn(self, source: Source) -> FetchResult:
        """财联社网页电报 JSON 采集：绝不当作 XML 解析，失败不伪造文章。"""
        try:
            data = self.fetch_bytes(self._cls_request_url(source.feed_url),
                                    extra_headers=_CLS_HEADERS)
        except FeedError as exc:
            return FetchResult(source.source_id, False, error=str(exc))
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return FetchResult(source.source_id, False, error=f"JSON 解析失败: {exc}")
        if not isinstance(payload, dict):
            return FetchResult(source.source_id, False, error="接口响应结构异常：顶层不是 JSON 对象")
        errno = payload.get("errno")
        if errno not in (None, 0, "0"):
            return FetchResult(source.source_id, False, error=f"接口返回 errno={errno}")
        data_obj = payload.get("data") or {}
        roll_data = data_obj.get("roll_data") if isinstance(data_obj, dict) else None
        if not isinstance(roll_data, list):
            return FetchResult(source.source_id, False, error="接口响应结构异常：缺少 data.roll_data 列表")
        now = self._clock()
        articles = []
        for item in roll_data:
            if not isinstance(item, dict):
                continue
            item_id = item.get("id")
            title = clean_text(str(item.get("title") or ""))
            content = clean_text(str(item.get("content") or ""))
            if not title:
                title = content[:120]
            if not title:
                continue
            link = str(item.get("shareurl") or "").strip()
            if not link and item_id not in (None, ""):
                link = f"https://www.cls.cn/detail/{item_id}"
            if not link:
                continue
            articles.append(Article(
                article_id=sha1_id("ar", link),
                source_id=source.source_id,
                url=link,
                title=title[:500],
                summary=content[:2000],
                published_at=self._cls_ctime(item.get("ctime"), now),
                fetched_at=now,
                demo=False,
                language=source.language,
            ))
        return FetchResult(source.source_id, True, articles=articles,
                           status_text=f"{len(articles)} 条")

    @staticmethod
    def _cls_ctime(value, fallback: float) -> float:
        try:
            ts = float(value)
        except (TypeError, ValueError):
            return fallback
        return ts if ts > 0 else fallback

    def fetch_source(self, source: Source) -> FetchResult:
        if not source.feed_configured:
            return FetchResult(source.source_id, False, error="未配置公开 feed（不伪造数据）")
        if source.source_id == "cls_cn":
            return self._fetch_cls_cn(source)
        try:
            data = self.fetch_bytes(source.feed_url)
        except FeedError as exc:
            return FetchResult(source.source_id, False, error=str(exc))
        try:
            entries = parse_feed(data)
        except FeedError as exc:
            return FetchResult(source.source_id, False, error=str(exc))
        now = self._clock()
        google_entry = bool(source.feed_url) and source.feed_url.startswith(_GOOGLE_SEARCH_PREFIX)
        articles = []
        for e in entries:
            title = e["title"]
            if google_entry:
                title = _strip_google_source_suffix(title, source)
                if not title:
                    continue
            published = parse_date(e.get("published", ""), now)
            articles.append(Article(
                article_id=sha1_id("ar", e["link"]),
                source_id=source.source_id,
                url=e["link"],
                title=title[:500],
                summary=e.get("summary", "")[:2000],
                published_at=published,
                fetched_at=now,
                demo=False,
                language=source.language,
            ))
        return FetchResult(source.source_id, True, articles=articles,
                           status_text=f"{len(articles)} 条")
