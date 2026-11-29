"""热点哨兵数据模型。

约定：
- 所有时间字段均为 epoch 秒（float，UTC）。
- 所有新闻文本均为不可信纯文本，模型层不做任何转义执行。
- 状态与通道使用常量，保证确定性。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone

# ---- 核验状态 ----
STATUS_PENDING = "pending"
STATUS_VERIFIED = "verified"
STATUS_DISPUTED = "disputed"
STATUS_CORRECTED = "corrected"
ALL_STATUSES = (STATUS_PENDING, STATUS_VERIFIED, STATUS_DISPUTED, STATUS_CORRECTED)
STATUS_LABELS = {
    STATUS_PENDING: "待核验",
    STATUS_VERIFIED: "已核验",
    STATUS_DISPUTED: "存在争议",
    STATUS_CORRECTED: "已更正",
}

# ---- 领域 ----
DOMAIN_GENERAL = "general"
INTEREST_DOMAINS = ("ai", "radar", "military", "politics")
DOMAIN_LABELS = {
    DOMAIN_GENERAL: "全民",
    "ai": "AI",
    "radar": "雷达",
    "military": "军事",
    "politics": "政治",
}

# ---- 推送通道 ----
STREAM_GENERAL = "general"
STREAM_MAJOR = "major"
STREAM_INTEREST = "interest"
STREAM_LABELS = {
    STREAM_GENERAL: "全民热点",
    STREAM_MAJOR: "重大(I)",
    STREAM_INTEREST: "兴趣(R)",
}

RELIABLE_GRADES = ("S", "A", "B")


def sha1_id(prefix: str, text: str) -> str:
    """由文本生成确定性 ID（事件/文章 ID 不依赖随机数）。"""
    return f"{prefix}-{hashlib.sha1(text.encode('utf-8')).hexdigest()[:12]}"


def parse_iso8601(value: str) -> float:
    """解析 ISO8601 时间字符串为 epoch 秒；缺省时区按 UTC 处理。"""
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def format_local_time(ts: float) -> str:
    """epoch 秒 → 本地时间短格式（仅展示用）。"""
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


@dataclass
class Source:
    """来源登记项。

    grade: "S"/"A"/"B"，None 表示未分级（如被排除的地方媒体）。
    feed.url 为空表示未接入（不得伪称已采集）；configured_unverified 表示端点已配置
    但尚未经实际运行验证，运行结果由 source_status 记录。
    organization_id: 同一媒体组织共用同一 ID（不同栏目/语言/平台发布只算一个独立 origin）。
    excluded_local: 中国地方媒体标记，直接排除出推送计算。
    demo_only: 仅供虚构演示使用的来源，真实采集模式拒绝其文章。
    """

    source_id: str
    name: str
    organization_id: str | None = None
    grade: str | None = None
    aliases: list[str] = field(default_factory=list)
    editorial_enabled: bool = True
    feed_url: str | None = None
    feed_available: bool | None = None
    feed_status: str = "no_public_feed_verified"
    country: str = ""
    language: str = ""
    circle: str = ""
    influence: str = "normal"
    excluded_local: bool = False
    demo_only: bool = False
    notes: str = ""
    # ---- 动态发现来源（web_ 前缀）专用可选字段；静态来源保持默认值 ----
    # homepage: 发现种子对应的规范化官网根（scheme://host/）。
    # discovered: 是否为运行期自动发现/用户添加的动态来源。
    # discovered_at: 发现完成时间（epoch 秒）；discovery_note: 发现过程说明。
    # 启用（editorial_enabled=True）只表示允许采集入库，不代表编辑可信背书；
    # 动态来源 grade 恒为 None，不参与可靠来源统计。
    homepage: str = ""
    discovered: bool = False
    discovered_at: float | None = None
    discovery_note: str = ""

    @property
    def feed_configured(self) -> bool:
        return bool(self.feed_url)


@dataclass
class Article:
    """一篇文章（feed 条目或演示输入）。origin_* 字段为解析后的独立来源归属。"""

    article_id: str
    source_id: str
    url: str
    title: str
    summary: str = ""
    published_at: float = 0.0
    fetched_at: float = 0.0
    origin_id: str | None = None
    attribution: str | None = None
    origin_name: str | None = None
    origin_grade: str | None = None
    origin_local: bool = False
    origin_country: str = ""
    origin_language: str = ""
    origin_circle: str = ""
    is_correction: bool = False
    contradict: bool = False
    demo: bool = False
    language: str = ""


@dataclass
class OriginInfo:
    """一个独立 origin（事件内聚合后的转载链）。"""

    origin_id: str
    name: str
    grade: str | None = None
    is_local: bool = False
    source_ids: set = field(default_factory=set)
    countries: set = field(default_factory=set)
    languages: set = field(default_factory=set)
    circles: set = field(default_factory=set)
    first_at: float = 0.0
    latest_at: float = 0.0

    @property
    def reliable(self) -> bool:
        """可靠 origin：非地方来源且等级为 S/A/B。"""
        return (not self.is_local) and self.grade in RELIABLE_GRADES


@dataclass
class Scores:
    """一次评分结果（含分量，保证透明可解释）。

    has_new_fact: 事件是否存在实质事实（明确状态变化关键词或数字，且不被
    强评论标记否决）；纯评论/回顾/播客为 False，两条判决通道都要求为 True。
    默认 True：仅在评分器无法判断时保持与旧版一致的宽松行为。
    """

    H: float = 0.0
    I: float = 0.0
    R: float = 0.0
    components: dict = field(default_factory=dict)
    fact_numbers: tuple = ()
    has_new_fact: bool = True


@dataclass
class EventState:
    """事件状态（持久化单元）。提醒状态随事件落库，重启后仍有效。

    tags：事件携带的开放标签（规范化 canonical id 列表，权重绑定该身份而非
    原始字符串）；由通用模型在推送决策前生成，失败时保持为空（不丢新闻）。
    tag_attempts：打标失败重试次数，防止对同一事件无限重试。
    alert_pending：提醒已通过评审、进入推送队列等待实际展示；只有界面/入口
    实际展示成功（mark_alert_presented）后才写 alerted 与 last_alert_*，
    绝不提前把排队事件计入“已推送”。
    """

    event_id: str
    title: str
    summary: str = ""
    domain: str = DOMAIN_GENERAL
    status: str = STATUS_PENDING
    first_seen: float = 0.0
    last_update: float = 0.0
    muted: bool = False
    alerted: bool = False
    alert_pending: bool = False
    last_alert_at: float | None = None
    last_alert_reason: str | None = None
    last_streams: list = field(default_factory=list)
    fact_signature: tuple = ()
    demo: bool = False
    scores_h: float = 0.0
    scores_i: float = 0.0
    scores_r: float = 0.0
    tags: list = field(default_factory=list)
    tag_attempts: int = 0
    articles: list = field(default_factory=list)


@dataclass
class Decision:
    """推送决策。alert=False 时 suppressed 说明原因。"""

    alert: bool
    reason_key: str | None = None
    reason_text: str = ""
    streams: list = field(default_factory=list)
    suppressed: str | None = None


@dataclass
class Alert:
    """供界面展示的一条提醒。

    translation_status 为翻译展示副本的状态（原始事件/文章始终保留原文）：
    "translated" 全部需翻译文本成功；"partial" 部分成功；"failed" 有需翻译
    文本但全部失败（回退原文）；"not_needed" 无需翻译；空字符串表示未翻译。

    detail_url：该事件一条有效 http/https 报道链接（“查看详情”按钮使用），
    无可用链接时为空字符串，不伪造 URL。
    tags：事件开放标签（canonical id，展示名经标签注册表转换）；爱心/
    不感兴趣反馈作用于该列表的全部标签。
    source_material：本次 AI 概括用的展示侧临时上下文（汇总最多 6 篇报道的
    公开标题/摘要），仅随 Alert 在内存中传递给概括器，不写入数据库。
    summary_status：AI 概括状态（展示副本字段）："generated" 成功生成；
    "fallback" 生成失败回退为翻译/原文摘要；空字符串表示尚未概括。
    """

    event_id: str
    title: str
    summary: str
    domain: str
    status: str
    origin_count: int
    origin_names: list = field(default_factory=list)
    reason_key: str | None = None
    reason_text: str = ""
    streams: list = field(default_factory=list)
    latest_at: float = 0.0
    demo: bool = False
    translation_status: str = ""
    detail_url: str = ""
    source_material: str = ""
    summary_status: str = ""
    tags: list = field(default_factory=list)


@dataclass
class ProcessResult:
    alerts: list = field(default_factory=list)
    accepted: int = 0
    rejected: int = 0
    duplicates: int = 0
    new_events: int = 0
    updated_events: int = 0
    updated_event_ids: list = field(default_factory=list)
