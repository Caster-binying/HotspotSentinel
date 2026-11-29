"""媒体订阅源有界发现：官网声明 → 常见路径 → 同源搜索，真实验证后才接入。

边界（与实施指导一致）：
- 发现顺序固定：直接验证种子 → 读取官网首页解析 HTML <link rel="alternate">
  的 RSS/Atom 声明及明确的 RSS/Atom/Feed 链接（相对地址 urljoin）→ 探测同源
  常见路径 → 前述全部失败且 DeepSeek 可用时最多一次 site:域名 搜索；
- 搜索与声明候选必须仍在种子主机或其子域名内，防止把无关网站接入；
- 单次发现最多验证 12 个候选地址；所有请求经 FeedFetcher（超时、限大小、
  有限重试）；网页内容只作为不可信数据解析，不执行其中任何代码；
- 只有 FeedFetcher 实际请求成功且至少解析出一篇具有效标题和 http/https
  链接的文章才算验证通过；无效 XML、空 feed、普通 HTML 一律拒绝；
- 找不到时返回明确的 discovery_failed 与可读原因，不生成虚假接口；
- 名称搜索只提供官网候选列表，必须由用户确认 URL 后才能接入
  （needs_confirmation 语义由界面层保证，本模块只返回候选）。
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from .feed import FeedError, FeedFetcher
from .models import Source
from .sources import normalize_site_domain, web_source_id_for_url
from .web_retrieval import (SEARCH_MAX_RESULTS, WebConfigError,
                            WebRetrievalError, WebSearchResult, is_fetchable_url)

log = logging.getLogger("news_sentinel.source_discovery")

# 探测的同源常见路径（指导 4.2 固定顺序）。
COMMON_FEED_PATHS = ("/feed", "/feed.xml", "/rss", "/rss.xml", "/atom.xml", "/index.xml")

# 单次发现最多验证的候选地址数。
MAX_VALIDATE_CANDIDATES = 12

STATUS_VERIFIED = "verified"
STATUS_FAILED = "discovery_failed"

# HTML 中的 feed 声明类型与明确链接特征（不可信数据，仅按文本解析）。
_FEED_TYPE_RE = re.compile(r"(rss|atom)", re.IGNORECASE)
_FEED_HINT_RE = re.compile(r"(rss|atom|feed)", re.IGNORECASE)
_TAG_RE = re.compile(r"<\s*(link|a)\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(
    r"([a-zA-Z-]+)\s*=\s*(\"([^\"]*)\"|'([^']*)'|([^\s\"'>]+))")


@dataclass
class DiscoveryAttempt:
    """一次候选验证的记录（审计用）。"""

    url: str
    method: str
    ok: bool
    reason: str = ""


@dataclass
class DiscoveryResult:
    """一次后台发现的最终结果（供持久化与界面反馈）。"""

    ok: bool
    seed: str = ""
    source_id: str = ""
    site_name: str = ""
    feed_url: str = ""
    status: str = ""  # STATUS_VERIFIED / STATUS_FAILED
    reason: str = ""
    method: str = ""  # direct_seed / html_declaration / common_path / site_search
    candidates_checked: int = 0
    attempts: list = field(default_factory=list)


def extract_feed_links(html_text: str, base_url: str) -> list[str]:
    """从不可信 HTML 文本提取候选 feed 地址（声明优先，其次明确链接）。

    只按纯文本正则解析；相对地址用 urljoin 解析；去重保序；非法
    （非 http/https 或缺主机）的地址丢弃。
    """
    text = html_text or ""
    base = (base_url or "").strip()
    declarations: list[str] = []
    explicit: list[str] = []
    for match in _TAG_RE.finditer(text):
        tag = match.group(0).lower()
        attrs = {}
        for am in _ATTR_RE.finditer(match.group(0)):
            name = am.group(1).lower()
            value = am.group(3) if am.group(3) is not None else (
                am.group(4) if am.group(4) is not None else am.group(5))
            attrs[name] = value or ""
        href = (attrs.get("href") or "").strip()
        if not href:
            continue
        kind = "declaration" if tag.startswith("<link") else "explicit"
        if kind == "declaration":
            # <link rel="alternate" type="application/rss+xml|atom+xml">
            rel = attrs.get("rel", "")
            type_ = attrs.get("type", "")
            if "alternate" in rel.lower() and _FEED_TYPE_RE.search(type_):
                declarations.append(href)
                continue
        # 明确的 RSS/Atom/Feed 链接（href 特征）
        if _FEED_HINT_RE.search(href):
            explicit.append(href)
    ordered: list[str] = []
    seen: set[str] = set()
    for href in declarations + explicit:
        absolute = urljoin(base, href) if base else href
        absolute = absolute.strip()
        if not absolute or absolute in seen:
            continue
        if not is_fetchable_url(absolute):
            continue
        seen.add(absolute)
        ordered.append(absolute)
    return ordered


def same_site(url: str, domain: str) -> bool:
    """候选地址必须与种子同主机或为其子域名（域名已去 www. 归一）。"""
    cand = normalize_site_domain(url)
    if not cand or not domain:
        return False
    return cand == domain or cand.endswith("." + domain)


@dataclass
class _Candidate:
    url: str
    method: str


class FeedDiscoverer:
    """有界 Feed 发现器：真实请求验证，第一个通过的候选即接入。

    fetcher 必须可注入（测试用 fake opener）；retriever 可选（site: 搜索），
    不可用时发现仍可用（只是少了最后一个搜索阶段）。
    """

    def __init__(self, fetcher: FeedFetcher, retriever=None,
                 max_candidates: int = MAX_VALIDATE_CANDIDATES,
                 clock=time.time):
        self.fetcher = fetcher
        self.retriever = retriever
        self.max_candidates = max(1, int(max_candidates))
        self._clock = clock

    # ---- 对外入口 ----
    def discover(self, seed_url: str, site_name: str = "") -> DiscoveryResult:
        seed = (seed_url or "").strip()
        result = DiscoveryResult(ok=False, seed=seed,
                                 site_name=(site_name or "").strip())
        if not is_fetchable_url(seed):
            result.status = STATUS_FAILED
            result.reason = "种子不是可访问的 http/https 地址（无主机或含用户名密码）"
            return result
        result.source_id = web_source_id_for_url(seed)
        domain = normalize_site_domain(seed)
        origin = self.origin_of(seed)
        attempts: list[DiscoveryAttempt] = []
        checked = 0
        for candidate in self._candidates(seed, domain, origin, attempts):
            if checked >= self.max_candidates:
                break  # 有界：达到上限立即停止，不再发起任何验证请求
            checked += 1
            ok, reason = self._validate(candidate.url)
            attempts.append(DiscoveryAttempt(candidate.url, candidate.method, ok, reason))
            if ok:
                return DiscoveryResult(
                    ok=True, seed=seed, source_id=result.source_id,
                    site_name=result.site_name, feed_url=candidate.url,
                    status=STATUS_VERIFIED, reason=reason, method=candidate.method,
                    candidates_checked=checked, attempts=attempts)
        result.status = STATUS_FAILED
        result.candidates_checked = checked
        result.attempts = attempts
        result.reason = self._failure_reason(attempts, checked)
        return result

    @staticmethod
    def origin_of(url: str) -> str:
        """从文章/官网 URL 提取 scheme://host/（含端口，不含路径）。"""
        try:
            parts = urlsplit((url or "").strip())
        except ValueError:
            return ""
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return ""
        return f"{parts.scheme}://{parts.netloc}/"

    # ---- 候选生成（惰性：搜索阶段仅在前序全部失败后执行） ----
    def _candidates(self, seed: str, domain: str, origin: str,
                    attempts: list[DiscoveryAttempt]):
        yield _Candidate(seed, "direct_seed")
        links, home_error = self._feed_links_from_homepage(origin)
        if home_error:
            attempts.append(DiscoveryAttempt(origin, "homepage_read", False, home_error))
        for url in links:
            if same_site(url, domain):
                yield _Candidate(url, "html_declaration")
        for path in COMMON_FEED_PATHS:
            yield _Candidate(origin.rstrip("/") + path, "common_path")
        # 前述方式均失败且 DeepSeek 可用时，最多一次 site:域名 RSS/Feed 搜索
        if self.retriever is not None:
            for url in self._site_search_candidates(domain, attempts):
                yield _Candidate(url, "site_search")

    def _feed_links_from_homepage(self, origin: str) -> tuple[list[str], str]:
        if not origin:
            return [], "无法从种子解析官网首页地址"
        try:
            data = self.fetcher.fetch_bytes(origin)
        except FeedError as exc:
            return [], f"官网首页读取失败: {exc}"
        except Exception as exc:  # noqa: BLE001 - 注入实现异常按失败处理
            return [], f"官网首页读取异常: {type(exc).__name__}"
        text = data.decode("utf-8", errors="replace")
        return extract_feed_links(text, origin), ""

    def _site_search_candidates(self, domain: str,
                                attempts: list[DiscoveryAttempt]) -> list[str]:
        try:
            if not self.retriever.available():
                attempts.append(DiscoveryAttempt("", "site_search", False,
                                                 "联网搜索不可用，跳过同源搜索"))
                return []
            results = self.retriever.search(f"site:{domain} RSS Atom feed")
        except (WebRetrievalError, WebConfigError) as exc:
            attempts.append(DiscoveryAttempt("", "site_search", False,
                                             f"同源搜索失败: {exc}"))
            return []
        urls: list[str] = []
        for item in results[:SEARCH_MAX_RESULTS]:
            url = (item.url or "").strip()
            if url and same_site(url, domain):
                urls.append(url)
        attempts.append(DiscoveryAttempt(f"site:{domain}", "site_search", False,
                                         f"搜索返回 {len(results)} 条，"
                                         f"同源候选 {len(urls)} 条"))
        return urls

    # ---- 真实验证 ----
    def _validate(self, url: str) -> tuple[bool, str]:
        """复用 FeedFetcher.fetch_source 真实抓取解析；至少一篇有效文章才算通过。"""
        probe = Source(source_id="discovery_probe", name="probe", feed_url=url,
                       feed_available=None, feed_status="probe")
        try:
            result = self.fetcher.fetch_source(probe)
        except Exception as exc:  # noqa: BLE001
            return False, f"验证异常: {type(exc).__name__}"
        if not result.ok:
            return False, result.error or "抓取失败"
        valid = [a for a in result.articles
                 if a.title and isinstance(a.url, str)
                 and a.url.startswith(("http://", "https://"))]
        if not valid:
            return False, "接口可访问但未解析出任何有效文章（普通网页或空 feed）"
        return True, f"解析出 {len(valid)} 篇有效文章"

    @staticmethod
    def _failure_reason(attempts: list[DiscoveryAttempt], checked: int) -> str:
        if checked <= 0:
            return "没有可验证的候选地址"
        recent = attempts[-3:]
        detail = "；".join(
            f"{a.method or 'attempt'}[{a.url[:60]}]: {a.reason[:60]}" for a in recent)
        return f"已验证 {checked} 个候选均未通过；最近尝试：{detail}"


def search_official_sites(name: str, retriever) -> list[WebSearchResult]:
    """按媒体名称搜索官网候选（设置页“添加媒体”用）。

    只返回真实候选列表；联网不可用抛 WebConfigError，搜索失败抛
    WebRetrievalError。候选必须由用户确认 URL 后才会进入发现流程。
    """
    query = (name or "").strip()
    if not query:
        raise WebConfigError("媒体名称为空")
    if retriever is None or not retriever.available():
        raise WebConfigError(retriever.unavailable_reason() if retriever is not None
                             else "联网搜索不可用")
    return retriever.search(query)[:SEARCH_MAX_RESULTS]
