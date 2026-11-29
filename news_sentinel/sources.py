"""来源白名单与注册表。

- 明确允许模式：配置之外的来源默认拒绝进入计算。
- 中国地方媒体 excluded_local=true 直接排除。
- 别名用于转载追溯（“据某媒体报道 / according to ...”）。
- local_media 仅用于追溯地方转载归属，本身不进入白名单。

动态来源（本轮新增）：
- 联网补缺找回的网页媒体与用户手动添加的媒体，经真实验证后写入独立的
  discovered_sources.json（绝不改写预置 sources.json）；
- 来源 ID 由规范化官网域名稳定生成并带 web_ 前缀，同域幂等；
- 动态来源 grade 恒为 None：验证 RSS 只证明接口可解析，不提升媒体等级、
  不增加独立可靠来源数；
- DynamicSourceStore 采用锁 + 原子替换写入；SourceRegistry 提供线程安全的
  合并、添加与更新，动态来源更新后现有 FetchWorker 下一轮 feed_sources()
  即可见，无需重启。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from .models import Source

log = logging.getLogger("news_sentinel.sources")

# 动态来源 feed 状态（与静态来源状态词分开，语义见指导文档）。
FEED_STATUS_DISCOVERED_UNVERIFIED = "discovered_unverified"
FEED_STATUS_VERIFIED = "verified"
FEED_STATUS_DISCOVERY_FAILED = "discovery_failed"

DISCOVERED_SOURCES_VERSION = 1


def normalize_site_domain(url_or_host: str) -> str:
    """从 URL 或主机名提取规范化域名（幂等键）：小写、去端口与开头 www.。

    无法解析或非 http(s) URL 时尽力取主机名；取不到返回空字符串。
    """
    raw = (url_or_host or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        try:
            parts = urlsplit(raw)
        except ValueError:
            return ""
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or not host:
            return ""
    else:
        host = raw.lower()
        if "/" in host:
            host = host.split("/", 1)[0]
    if " " in host:  # 含空格不可能是合法主机名（防止把任意文本当域名）
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def web_source_id_for_url(url_or_host: str) -> str:
    """由规范化域名稳定生成动态来源 ID（web_ 前缀，同域幂等）。

    域名仅保留 [a-z0-9.-]；空域名回退为域名的 sha1 摘要，保证仍然稳定。
    """
    domain = normalize_site_domain(url_or_host)
    if not domain:
        return ""
    safe = re.sub(r"[^a-z0-9.-]", "", domain)
    if not safe:
        safe = hashlib.sha1(domain.encode("utf-8")).hexdigest()[:12]
    return f"web_{safe}"


def make_web_source(url: str, site_name: str = "", feed_url: str | None = None,
                    feed_status: str = FEED_STATUS_DISCOVERED_UNVERIFIED,
                    discovered_at: float = 0.0, note: str = "") -> Source:
    """构造动态发现来源：grade=None、organization_id=source_id、允许采集。

    feed_url 为空表示尚未验证到可用接口（feed_available=False）；
    传入 feed_url 时视为已验证（feed_available=True）。
    """
    domain = normalize_site_domain(url)
    source_id = web_source_id_for_url(url)
    if not source_id:
        raise ValueError("无法从种子 URL 解析出可用的域名（动态来源需要 http/https 地址）")
    verified = bool(feed_url)
    return Source(
        source_id=source_id,
        name=(site_name or "").strip() or domain,
        organization_id=source_id,
        grade=None,
        editorial_enabled=True,
        feed_url=feed_url if verified else None,
        feed_available=True if verified else False,
        feed_status=FEED_STATUS_VERIFIED if verified else feed_status,
        homepage=f"https://{domain}/" if domain else "",
        discovered=True,
        discovered_at=float(discovered_at) or None,
        discovery_note=note,
    )


def _dynamic_source_to_dict(src: Source) -> dict:
    """动态来源 → 可持久化 dict（只保存动态来源相关字段）。"""
    return {
        "source_id": src.source_id,
        "name": src.name,
        "homepage": src.homepage,
        "feed_url": src.feed_url,
        "feed_available": bool(src.feed_available),
        "feed_status": src.feed_status,
        "organization_id": src.organization_id or src.source_id,
        "grade": None,
        "editorial_enabled": bool(src.editorial_enabled),
        "discovered": True,
        "discovered_at": src.discovered_at,
        "discovery_note": src.discovery_note,
        "aliases": list(src.aliases),
        "country": src.country,
        "language": src.language,
        "circle": src.circle,
        "notes": src.notes,
    }


def _dynamic_source_from_dict(item: dict) -> Source | None:
    """持久化 dict → Source；缺字段回退默认，非法条目返回 None（不崩溃）。"""
    if not isinstance(item, dict):
        return None
    source_id = str(item.get("source_id") or "").strip()
    if not source_id.startswith("web_"):
        return None
    feed_url = item.get("feed_url")
    feed_available = item.get("feed_available")
    discovered_at = item.get("discovered_at")
    try:
        discovered_at = float(discovered_at) if discovered_at is not None else None
    except (TypeError, ValueError):
        discovered_at = None
    aliases = item.get("aliases")
    return Source(
        source_id=source_id,
        name=str(item.get("name") or source_id),
        organization_id=str(item.get("organization_id") or source_id),
        grade=None,  # 动态来源不评级：持久化中的非 None grade 一律忽略
        aliases=[str(a) for a in aliases] if isinstance(aliases, list) else [],
        editorial_enabled=bool(item.get("editorial_enabled", True)),
        feed_url=str(feed_url) if isinstance(feed_url, str) and feed_url.strip() else None,
        feed_available=bool(feed_available) if isinstance(feed_available, bool) else None,
        feed_status=str(item.get("feed_status") or FEED_STATUS_DISCOVERED_UNVERIFIED),
        homepage=str(item.get("homepage") or ""),
        discovered=True,
        discovered_at=discovered_at,
        discovery_note=str(item.get("discovery_note") or ""),
        country=str(item.get("country") or ""),
        language=str(item.get("language") or ""),
        circle=str(item.get("circle") or ""),
        notes=str(item.get("notes") or ""),
    )


class DynamicSourceStore:
    """discovered_sources.json 的线程安全读写（锁 + 原子替换）。

    独立于预置 sources.json：任何写操作都不会触碰静态注册表文件。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()

    def _empty(self) -> dict:
        return {"version": DISCOVERED_SOURCES_VERSION, "sources": []}

    def load(self) -> list[Source]:
        """加载全部动态来源；文件缺失/损坏时返回空列表（不崩溃）。"""
        with self._lock:
            data = self._empty()
            if self.path.exists():
                try:
                    with open(self.path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict) and isinstance(loaded.get("sources"), list):
                        data = loaded
                except (json.JSONDecodeError, OSError) as exc:
                    log.warning("动态来源文件读取失败（按空处理）: %s", exc)
        sources = []
        for item in data.get("sources", []):
            src = _dynamic_source_from_dict(item)
            if src is not None:
                sources.append(src)
        return sources

    def _save_locked(self, data: dict) -> None:
        """原子替换写入：先写同目录临时文件再 os.replace，避免半截 JSON。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def _load_raw_locked(self) -> dict:
        data = self._empty()
        if self.path.exists():
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict) and isinstance(loaded.get("sources"), list):
                    data = loaded
            except (json.JSONDecodeError, OSError) as exc:
                log.warning("动态来源文件读取失败（按空处理）: %s", exc)
        return data

    def upsert_source(self, source: Source) -> bool:
        """按 source_id 插入或更新动态来源；返回是否发生写入。

        同域（source_id 相同）重复发现保持幂等：只更新字段，不新增条目。
        grade 强制 None，静态来源 ID 一律拒绝写入本文件。
        """
        if not source.source_id.startswith("web_"):
            raise ValueError("动态来源存储只接受 web_ 前缀来源")
        with self._lock:
            data = self._load_raw_locked()
            items = data.get("sources", [])
            source.grade = None  # 双保险：不评级
            payload = _dynamic_source_to_dict(source)
            replaced = False
            for i, item in enumerate(items):
                if isinstance(item, dict) and item.get("source_id") == source.source_id:
                    items[i] = payload
                    replaced = True
                    break
            if not replaced:
                items.append(payload)
            data["sources"] = items
            data["version"] = DISCOVERED_SOURCES_VERSION
            self._save_locked(data)
        return not replaced

    def update_feed(self, source_id: str, feed_url: str, note: str = "",
                    now: float = 0.0) -> bool:
        """发现验证成功后更新同一动态来源的接口与状态；来源不存在返回 False。"""
        with self._lock:
            data = self._load_raw_locked()
            for item in data.get("sources", []):
                if isinstance(item, dict) and item.get("source_id") == source_id:
                    item["feed_url"] = feed_url
                    item["feed_available"] = True
                    item["feed_status"] = FEED_STATUS_VERIFIED
                    item["discovery_note"] = note or item.get("discovery_note", "")
                    if now:
                        item["discovered_at"] = float(now)
                    data["version"] = DISCOVERED_SOURCES_VERSION
                    self._save_locked(data)
                    return True
        return False

    def mark_failed(self, source_id: str, note: str, now: float = 0.0) -> bool:
        """记录发现失败（保留来源条目与原因，允许稍后手动重试）。"""
        with self._lock:
            data = self._load_raw_locked()
            for item in data.get("sources", []):
                if isinstance(item, dict) and item.get("source_id") == source_id:
                    item["feed_status"] = FEED_STATUS_DISCOVERY_FAILED
                    item["discovery_note"] = note
                    if now:
                        item["discovered_at"] = float(now)
                    data["version"] = DISCOVERED_SOURCES_VERSION
                    self._save_locked(data)
                    return True
        return False


def default_registry_dict() -> dict:
    """首版来源登记默认值；与 data/sources.json 保持一致（tests 有同步校验）。"""
    return {
        "version": 1,
        "note": "feed.url 为空表示未接入（不得伪称已采集）；feed.available=null 且 status=configured_unverified 表示端点已配置但尚未经实际运行验证，运行结果由 source_status 记录；organization_id 相同的栏目/平台发布只算一个独立 origin；excluded_local=true 的来源直接排除；demo_only=true 仅用于虚构演示。",
        "sources": [
            # ---- 已配置公开 RSS/Atom 入口（A 级国际媒体；端点尚未经实际运行验证） ----
            {"source_id": "bbc_news", "name": "BBC News", "organization_id": "bbc",
             "aliases": ["BBC News", "BBC", "英国广播公司"], "grade": "A",
             "feed": {"url": "https://feeds.bbci.co.uk/news/rss.xml", "available": None, "status": "configured_unverified"},
             "country": "GB", "language": "en", "circle": "general", "influence": "high"},
            {"source_id": "bbc_world", "name": "BBC World", "organization_id": "bbc",
             "aliases": ["BBC World"], "grade": "A",
             "feed": {"url": "https://feeds.bbci.co.uk/news/world/rss.xml", "available": None, "status": "configured_unverified"},
             "country": "GB", "language": "en", "circle": "general", "influence": "high"},
            {"source_id": "bbc_technology", "name": "BBC Technology", "organization_id": "bbc",
             "aliases": ["BBC Technology"], "grade": "A",
             "feed": {"url": "https://feeds.bbci.co.uk/news/technology/rss.xml", "available": None, "status": "configured_unverified"},
             "country": "GB", "language": "en", "circle": "tech", "influence": "high"},
            {"source_id": "npr_news", "name": "NPR News", "organization_id": "npr",
             "aliases": ["NPR News", "NPR"], "grade": "A",
             "feed": {"url": "https://feeds.npr.org/1001/rss.xml", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "general", "influence": "high"},
            {"source_id": "npr_technology", "name": "NPR Technology", "organization_id": "npr",
             "aliases": ["NPR Technology"], "grade": "A",
             "feed": {"url": "https://feeds.npr.org/1019/rss.xml", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "tech", "influence": "high"},
            {"source_id": "aljazeera", "name": "Al Jazeera", "aliases": ["Al Jazeera", "半岛电视台"], "grade": "A",
             "feed": {"url": "https://www.aljazeera.com/xml/rss/all.xml", "available": None, "status": "configured_unverified"},
             "country": "QA", "language": "en", "circle": "general", "influence": "high"},
            {"source_id": "guardian_world", "name": "The Guardian World", "aliases": ["The Guardian", "Guardian", "卫报"], "grade": "A",
             "feed": {"url": "https://www.theguardian.com/world/rss", "available": None, "status": "configured_unverified"},
             "country": "GB", "language": "en", "circle": "general", "influence": "high"},
            {"source_id": "cnbc_top", "name": "CNBC", "aliases": ["CNBC"], "grade": "A",
             "feed": {"url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "finance", "influence": "high"},
            {"source_id": "marketwatch", "name": "MarketWatch", "aliases": ["MarketWatch"], "grade": "A",
             "feed": {"url": "https://feeds.content.dowjones.io/public/rss/mw_topstories", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "finance", "influence": "high"},
            {"source_id": "sky_world", "name": "Sky News World", "aliases": ["Sky News", "Sky News World"], "grade": "A",
             "feed": {"url": "https://feeds.skynews.com/feeds/rss/world.xml", "available": None, "status": "configured_unverified"},
             "country": "GB", "language": "en", "circle": "general", "influence": "high"},
            {"source_id": "france24_en", "name": "France 24", "aliases": ["France 24"], "grade": "A",
             "feed": {"url": "https://www.france24.com/en/rss", "available": None, "status": "configured_unverified"},
             "country": "FR", "language": "en", "circle": "general", "influence": "high"},

            # ---- 编辑白名单（部分已配置 feed 端点，见各条目；仍未配置 feed 的不得伪称已采集） ----
            {"source_id": "reuters", "name": "Reuters", "aliases": ["Reuters", "路透社", "路透"], "grade": "A",
             "feed": {"url": "https://news.google.com/rss/search?q=site%3Areuters.com%20when%3A1d&hl=en-US&gl=US&ceid=US%3Aen", "available": None, "status": "configured_unverified"},
             "country": "GB", "language": "en", "circle": "general", "influence": "high",
             "notes": "feed 为 Google News 限定 site:reuters.com 的搜索入口，仅作传输通道，来源归属仍为路透社；条目链接可能为 Google 跳转。"},
            {"source_id": "ap_news", "name": "Associated Press", "aliases": ["Associated Press", "AP", "AP News", "美联社"], "grade": "A",
             "feed": {"url": "https://news.google.com/rss/search?q=site%3Aapnews.com%20when%3A1d&hl=en-US&gl=US&ceid=US%3Aen", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "general", "influence": "high",
             "notes": "feed 为 Google News 限定 site:apnews.com 的搜索入口，仅作传输通道，来源归属仍为美联社；条目链接可能为 Google 跳转。"},
            {"source_id": "afp", "name": "AFP", "aliases": ["AFP", "法新社"], "grade": "A",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "FR", "language": "en", "circle": "general", "influence": "high"},
            {"source_id": "bloomberg", "name": "Bloomberg", "aliases": ["Bloomberg", "彭博社", "彭博"], "grade": "A",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "US", "language": "en", "circle": "finance", "influence": "high"},
            {"source_id": "ft", "name": "Financial Times", "aliases": ["Financial Times", "FT", "英国金融时报"], "grade": "A",
             "feed": {"url": "https://www.ft.com/rss/home", "available": None, "status": "configured_unverified"},
             "country": "GB", "language": "en", "circle": "finance", "influence": "high"},
            {"source_id": "wsj", "name": "The Wall Street Journal", "aliases": ["The Wall Street Journal", "WSJ", "华尔街日报"], "grade": "A",
             "feed": {"url": "https://feeds.content.dowjones.io/public/rss/RSSWorldNews", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "finance", "influence": "high"},
            {"source_id": "nyt", "name": "The New York Times", "aliases": ["The New York Times", "NYT", "纽约时报"], "grade": "A",
             "feed": {"url": "https://rss.nytimes.com/services/xml/rss/nyt/World.xml", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "general", "influence": "high"},
            {"source_id": "washington_post", "name": "The Washington Post", "aliases": ["The Washington Post", "华盛顿邮报"], "grade": "A",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "US", "language": "en", "circle": "general", "influence": "high"},
            {"source_id": "nikkei_asia", "name": "Nikkei Asia", "aliases": ["Nikkei Asia", "日经亚洲"], "grade": "A",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "JP", "language": "en", "circle": "general", "influence": "high"},
            {"source_id": "xinhua", "name": "新华社", "aliases": ["新华社", "新华网", "Xinhua", "Xinhua News Agency"], "grade": "A",
             "feed": {"url": "https://news.google.com/rss/search?q=site%3Anews.cn%20when%3A1d&hl=zh-CN&gl=CN&ceid=CN%3Azh-Hans", "available": None, "status": "configured_unverified"},
             "country": "CN", "language": "zh", "circle": "general", "influence": "high",
             "notes": "feed 为 Google News 限定 site:news.cn 的搜索入口，仅作传输通道，来源归属仍为新华社；条目链接可能为 Google 跳转。"},
            {"source_id": "cctv_news", "name": "央视新闻", "aliases": ["央视新闻", "央视网", "CCTV News", "央视"], "grade": "A",
             "feed": {"url": "https://news.google.com/rss/search?q=site%3Acctv.com%20when%3A1d&hl=zh-CN&gl=CN&ceid=CN%3Azh-Hans", "available": None, "status": "configured_unverified"},
             "country": "CN", "language": "zh", "circle": "general", "influence": "high",
             "notes": "feed 为 Google News 限定 site:cctv.com 的搜索入口，仅作传输通道，来源归属仍为央视；条目链接可能为 Google 跳转。"},
            {"source_id": "people_daily", "name": "人民日报", "aliases": ["人民日报", "人民网", "People's Daily"], "grade": "A",
             "feed": {"url": "https://news.google.com/rss/search?q=site%3Apeople.com.cn%20when%3A1d&hl=zh-CN&gl=CN&ceid=CN%3Azh-Hans", "available": None, "status": "configured_unverified"},
             "country": "CN", "language": "zh", "circle": "general", "influence": "high",
             "notes": "feed 为 Google News 限定 site:people.com.cn 的搜索入口，仅作传输通道，来源归属仍为人民日报；条目链接可能为 Google 跳转。"},
            {"source_id": "china_news_service", "name": "中国新闻社", "aliases": ["中国新闻社", "中国新闻网", "CNS"], "grade": "A",
             "feed": {"url": "https://news.google.com/rss/search?q=site%3Achinanews.com.cn%20when%3A1d&hl=zh-CN&gl=CN&ceid=CN%3Azh-Hans", "available": None, "status": "configured_unverified"},
             "country": "CN", "language": "zh", "circle": "general", "influence": "high",
             "notes": "feed 为 Google News 限定 site:chinanews.com.cn 的搜索入口，仅作传输通道，来源归属仍为中国新闻社；条目链接可能为 Google 跳转。"},
            {"source_id": "china_daily", "name": "中国日报", "aliases": ["中国日报", "China Daily"], "grade": "A",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "CN", "language": "zh", "circle": "general", "influence": "high",
             "notes": "国内媒体未验证到稳定公开 RSS，仅登记编辑白名单，未接入。"},
            {"source_id": "caixin", "name": "财新", "aliases": ["财新", "Caixin"], "grade": "B",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "CN", "language": "zh", "circle": "finance", "influence": "normal"},
            {"source_id": "cls_cn", "name": "财联社", "aliases": ["财联社", "CLS"], "grade": "B",
             "feed": {"url": "https://www.cls.cn/v1/roll/get_roll_list", "available": None, "status": "configured_unverified"},
             "country": "CN", "language": "zh", "circle": "finance", "influence": "normal",
             "notes": "财联社网页电报 JSON 入口，由内置适配器采集；非 RSS，接口可能变化。"},
            {"source_id": "yicai", "name": "第一财经", "aliases": ["第一财经", "Yicai"], "grade": "B",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "CN", "language": "zh", "circle": "finance", "influence": "normal"},
            {"source_id": "eeo", "name": "经济观察报", "aliases": ["经济观察报"], "grade": "B",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "CN", "language": "zh", "circle": "finance", "influence": "normal"},

            # ---- 专业来源（B 级） ----
            {"source_id": "mit_tech_review", "name": "MIT Technology Review", "aliases": ["MIT Technology Review", "MIT TR", "麻省理工科技评论"], "grade": "B",
             "feed": {"url": "https://www.technologyreview.com/feed/", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "tech", "influence": "normal"},
            {"source_id": "ieee_spectrum", "name": "IEEE Spectrum", "aliases": ["IEEE Spectrum"], "grade": "B",
             "feed": {"url": "https://spectrum.ieee.org/rss/fulltext", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "tech", "influence": "normal"},
            {"source_id": "nature", "name": "Nature", "aliases": ["Nature", "自然杂志"], "grade": "B",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "GB", "language": "en", "circle": "tech", "influence": "normal",
             "notes": "本条指 Nature 的媒体报道（B）；正式论文与公告本身按 S 级原始信源处理。"},
            {"source_id": "science_journal", "name": "Science", "aliases": ["Science", "科学杂志"], "grade": "B",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "US", "language": "en", "circle": "tech", "influence": "normal",
             "notes": "本条指 Science 的媒体报道（B）；正式论文与公告本身按 S 级原始信源处理。"},
            {"source_id": "ars_technica", "name": "Ars Technica", "aliases": ["Ars Technica"], "grade": "B",
             "feed": {"url": "https://feeds.arstechnica.com/arstechnica/index", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "tech", "influence": "normal"},
            {"source_id": "aviation_week", "name": "Aviation Week", "aliases": ["Aviation Week", "航空周刊"], "grade": "B",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "US", "language": "en", "circle": "military", "influence": "normal"},
            {"source_id": "janes", "name": "Janes", "aliases": ["Janes", "简氏"], "grade": "B",
             "feed": {"url": None, "available": False, "status": "no_public_feed_verified"},
             "country": "GB", "language": "en", "circle": "military", "influence": "normal"},
            {"source_id": "defense_news", "name": "Defense News", "aliases": ["Defense News"], "grade": "B",
             "feed": {"url": "https://www.defensenews.com/arc/outboundfeeds/rss/?outputType=xml", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "military", "influence": "normal"},
            {"source_id": "breaking_defense", "name": "Breaking Defense", "aliases": ["Breaking Defense"], "grade": "B",
             "feed": {"url": "https://breakingdefense.com/feed/", "available": None, "status": "configured_unverified"},
             "country": "US", "language": "en", "circle": "military", "influence": "normal"},

            # ---- 虚构演示来源（真实采集模式拒绝） ----
            {"source_id": "demo_cb", "name": "Demo Central Bank（虚构演示）", "aliases": ["Demo Central Bank"], "grade": "S",
             "feed": {"url": None, "available": False, "status": "demo_only"},
             "country": "ZZ", "language": "en", "circle": "general", "influence": "high", "demo_only": True},
            {"source_id": "demo_lab", "name": "DemoFrontier Lab（虚构演示）", "aliases": ["DemoFrontier Lab"], "grade": "S",
             "feed": {"url": None, "available": False, "status": "demo_only"},
             "country": "ZZ", "language": "en", "circle": "tech", "influence": "normal", "demo_only": True},
            {"source_id": "demo_city_daily", "name": "江城都市报（虚构演示）", "aliases": ["江城都市报"], "grade": None,
             "feed": {"url": None, "available": False, "status": "demo_only"},
             "country": "CN", "language": "zh", "circle": "general", "influence": "normal",
             "excluded_local": True, "demo_only": True,
             "notes": "地方媒体：不进入白名单，直接排除出推送计算。"},
        ],
        "local_media": [
            {"name": "江城日报", "aliases": ["江城日报", "Jiangcheng Daily"], "excluded_local": True,
             "note": "虚构演示用的地方媒体名，仅用于转载追溯：白名单媒体转载其内容时归属该地方来源，不能借转载完成核验。"},
        ],
    }


class SourceRegistry:
    """来源注册表：白名单查询、别名追溯、地方媒体识别、动态来源线程安全合并。

    - 静态来源来自 sources.json；动态来源（web_ 前缀）来自
      discovered_sources.json，经 load_with_dynamic / add_source 合并；
    - 同一 source_id 的动态来源更新（如验证到 feed）原处替换；静态来源
      永不被动态来源覆盖；
    - 读写内部表均持锁：发现线程更新后，采集线程下一轮 feed_sources()
      即可见，无需重启。
    """

    def __init__(self, data: dict):
        self._lock = threading.RLock()
        self._data = data
        self._sources: dict[str, Source] = {}
        self._alias_map: dict[str, str] = {}
        self._local_names: dict[str, dict] = {}
        self._dynamic_ids: set[str] = set()
        for item in data.get("sources", []):
            feed = item.get("feed") or {}
            src = Source(
                source_id=item["source_id"],
                name=item.get("name", item["source_id"]),
                organization_id=item.get("organization_id") or None,
                grade=item.get("grade"),
                aliases=list(item.get("aliases", [])),
                editorial_enabled=bool(item.get("editorial_enabled", True)),
                feed_url=feed.get("url"),
                feed_available=feed.get("available"),
                feed_status=feed.get("status", "no_public_feed_verified"),
                country=item.get("country", ""),
                language=item.get("language", ""),
                circle=item.get("circle", ""),
                influence=item.get("influence", "normal"),
                excluded_local=bool(item.get("excluded_local", False)),
                demo_only=bool(item.get("demo_only", False)),
                notes=item.get("notes", ""),
            )
            self._register(src)
        for item in data.get("local_media", []):
            entry = dict(item)
            self._local_names[self._clean(entry.get("name", ""))] = entry
            for alias in item.get("aliases", []):
                self._local_names[self._clean(alias)] = entry

    def _register(self, src: Source) -> None:
        """登记来源与别名（调用方需持锁或处于构造期）。"""
        self._sources[src.source_id] = src
        for alias in [src.name] + src.aliases:
            key = self._clean(alias)
            if key and key not in self._alias_map:
                self._alias_map[key] = src.source_id

    @classmethod
    def from_dict(cls, data: dict) -> "SourceRegistry":
        return cls(data)

    @classmethod
    def load(cls, path: str | Path) -> "SourceRegistry":
        path = Path(path)
        if not path.exists():
            return cls(default_registry_dict())
        with open(path, "r", encoding="utf-8") as f:
            return cls(json.load(f))

    @classmethod
    def load_with_dynamic(cls, static_path: str | Path,
                          dynamic_path: str | Path) -> "SourceRegistry":
        """加载静态注册表并合并独立持久化的动态来源（启动时调用）。

        动态文件缺失或损坏只记录日志，静态注册表照常可用。
        """
        registry = cls.load(static_path)
        store = DynamicSourceStore(dynamic_path)
        registry.merge_dynamic(store.load())
        return registry

    @staticmethod
    def _clean(name: str) -> str:
        return name.strip().strip("【】《》\"'“”。．.,;:;| ").lower()

    # ---- 动态来源：线程安全的合并 / 添加 / 更新 ----
    def merge_dynamic(self, sources: list[Source]) -> int:
        """合并一批动态来源；返回实际合并数量。静态同 ID 来源不被覆盖。"""
        merged = 0
        with self._lock:
            for src in sources or []:
                if src.source_id in self._sources and src.source_id not in self._dynamic_ids:
                    continue
                self._register(src)
                self._dynamic_ids.add(src.source_id)
                merged += 1
        return merged

    def add_dynamic(self, source: Source) -> bool:
        """新增或更新一个动态来源（web_ 前缀）；返回是否写入注册表。

        - 静态来源 ID 一律拒绝（静态 sources.json 不被动态来源覆盖）；
        - 同 ID 动态来源更新（如验证到 feed）在原位置替换。
        """
        if not source.source_id.startswith("web_"):
            return False
        with self._lock:
            if source.source_id in self._sources and source.source_id not in self._dynamic_ids:
                return False
            self._register(source)
            self._dynamic_ids.add(source.source_id)
        return True

    def update_dynamic_feed(self, source_id: str, feed_url: str,
                            status: str = FEED_STATUS_VERIFIED,
                            note: str = "") -> bool:
        """发现验证成功后更新动态来源接口；下一轮 feed_sources() 即可见。"""
        with self._lock:
            src = self._sources.get(source_id)
            if src is None or source_id not in self._dynamic_ids:
                return False
            src.feed_url = feed_url
            src.feed_available = True
            src.feed_status = status
            if note:
                src.discovery_note = note
        return True

    def update_dynamic_failure(self, source_id: str, note: str) -> bool:
        """记录发现失败状态（保留条目，允许稍后手动重试）。"""
        with self._lock:
            src = self._sources.get(source_id)
            if src is None or source_id not in self._dynamic_ids:
                return False
            src.feed_status = FEED_STATUS_DISCOVERY_FAILED
            src.discovery_note = note
        return True

    def is_dynamic(self, source_id: str | None) -> bool:
        with self._lock:
            return bool(source_id) and source_id in self._dynamic_ids

    def dynamic_sources(self) -> list[Source]:
        with self._lock:
            return [self._sources[sid] for sid in sorted(self._dynamic_ids)
                    if sid in self._sources]

    # ---- 查询（与旧行为一致，读操作持锁） ----
    def get(self, source_id: str | None) -> Source | None:
        if not source_id:
            return None
        with self._lock:
            return self._sources.get(source_id)

    def all_sources(self) -> list[Source]:
        with self._lock:
            return list(self._sources.values())

    def feed_sources(self) -> list[Source]:
        """已配置 feed 的来源。

        available=None（configured_unverified）表示端点尚未经实际运行验证，运行期仍
        会被尝试，实际可达性由 source_status 运行状态记录，不在配置里预先宣称。
        动态来源仅在验证到真实接口（feed_url 非空）后才会进入本列表。
        """
        with self._lock:
            return [s for s in self._sources.values() if s.feed_configured]

    def match_alias(self, name: str) -> str | None:
        with self._lock:
            return self._alias_map.get(self._clean(name))

    def is_local_media(self, name: str) -> bool:
        return self._clean(name) in self._local_names

    def local_entry(self, name: str) -> dict | None:
        return self._local_names.get(self._clean(name))
