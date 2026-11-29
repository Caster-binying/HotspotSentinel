"""采集后处理流水线：过滤 → 聚类 → 独立 origin 统计 → 状态迁移 → 评分 → 推送决策 → 持久化。

核心规则（与 PRD 一致）：
- 配置外来源、地方媒体、demo_only 来源在真实模式下直接拒绝。
- 同源转载只算一个独立 origin；显式 origin_id 优先，其次按“据某媒体报道 /
  according to ...”追溯；无法识别时保守使用发布者自身。
- 状态：一个 S/A 可形成 pending；≥2 个独立可靠 origin 才 verified；
  可靠冲突 disputed；可靠更正 corrected（更正状态保持）。
- 推送判决通道（v1.0.3）共两条：A) 出圈性 H 独立判决，达到既有出圈条件
  即可推送，不要求 I/R；B) 重要 I 与相关 R 联合判决，二者必须同时达到
  各自阈值才推送——高 R 低 I、高 I 低 R 均不推。单一 B 不得直接弹出。
- 同一事件首次提醒一次；pending→verified / 争议 / 实质事实按冷却更新；
  更正绕过冷却；全局暂停、领域关闭、事件免打扰、免打扰时段优先。
- 提醒生命周期（v1.0.2）：评审通过只把事件标记为 alert_pending（进入推送
  队列，timeline kind='alert_queued'），绝不提前写 alerted/last_alert_*；
  只有界面/入口实际展示成功后（Store.mark_alert_presented）才写已推送与
  kind='alert'。alert_pending 期间抑制重复入队：实际展示前采集到新转载
  不得反复产生首次提醒。
- 个性化（可选接入）：推送决策前先由通用模型为事件生成开放标签；兴趣流
  相关度 R 由标签偏好（爱心/不感兴趣/补投）驱动，旧版固定领域评分仅在
  事件无任何个人标签匹配时作冷启动/兼容回退。
  标签或偏好服务不可用时自动退回旧版行为：不丢新闻、不丢历史、不阻塞推送。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime

from .clustering import Clusterer
from .models import (Alert, Article, Decision, EventState, OriginInfo, ProcessResult,
                     RELIABLE_GRADES, STATUS_CORRECTED, STATUS_DISPUTED, STATUS_PENDING,
                     STATUS_VERIFIED, STATUS_LABELS, STREAM_GENERAL, STREAM_INTEREST,
                     STREAM_MAJOR, STREAM_LABELS, DOMAIN_LABELS, sha1_id)

log = logging.getLogger("news_sentinel.pipeline")

REASON_TEXTS = {
    "first": "首次达到推送条件",
    "verified": "状态更新：已获独立来源核验",
    "disputed": "状态更新：可靠来源出现冲突",
    "corrected": "更正：原报道已被更正",
    "substantive": "出现实质新增事实",
}

_STATUS_UPDATE_MAP = {
    STATUS_VERIFIED: "verified",
    STATUS_DISPUTED: "disputed",
    STATUS_CORRECTED: "corrected",
}

# 更正标题前缀（并入事件时去掉，事件标题保留事实内容本身）。
_CORRECTION_PREFIX = re.compile(
    r"^\s*(?:correction|update|revised|更正(?:报道|说明)?|修订)\s*[:：\-—]+\s*", re.IGNORECASE)
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _strip_correction_prefix(title: str) -> str:
    s = (title or "").strip()
    while True:
        mobj = _CORRECTION_PREFIX.match(s)
        if not mobj:
            return s
        s = s[mobj.end():].strip()


class Pipeline:
    def __init__(self, store, registry, scorer, settings_provider, clock=None,
                 tagger=None, relevance=None):
        import time
        self.store = store
        self.registry = registry
        self.scorer = scorer
        self._settings_provider = settings_provider
        self.clock = clock or time.time
        # tagger：通用模型打标器（推送决策前生成事件开放标签）；None 保持旧版行为。
        # relevance：标签偏好驱动的个性化相关度；None 保持旧版固定领域 R。
        # 两者失败都必须降级为旧行为：模型不可用时不丢新闻、不丢历史。
        self.tagger = tagger
        self.relevance = relevance
        self.clusterer = Clusterer(scorer.cfg["thresholds"],
                                   scorer.cfg["keywords"].get("broad_words", []))
        self._attr_patterns = [re.compile(p) for p in scorer.cfg.get("attribution_patterns", [])]

    # ---------- 主入口 ----------
    def process(self, articles: list[Article], origin_map: dict | None = None) -> ProcessResult:
        result = ProcessResult()
        if not articles:
            return result
        origin_map = origin_map or {}
        now = self.clock()
        events = {e.event_id: e for e in self.store.load_events()}
        index = {eid: self.clusterer.build_entries(eid, ev.articles)
                 for eid, ev in events.items()}
        touched: set[str] = set()

        for art in sorted(articles, key=lambda a: (a.published_at, a.article_id)):
            src = self.registry.get(art.source_id)
            if src is None:
                result.rejected += 1
                log.info("拒绝配置外来源: %s (%s)", art.source_id, art.url)
                continue
            if not src.editorial_enabled:
                result.rejected += 1
                log.info("拒绝未启用编辑审核的来源: %s (%s)", art.source_id, art.url)
                continue
            if src.demo_only and not art.demo:
                result.rejected += 1
                log.info("拒绝 demo_only 来源的真实文章: %s", art.source_id)
                continue
            if src.excluded_local:
                result.rejected += 1
                log.info("地方媒体直接排除: %s", src.source_id)
                continue
            self._resolve_origin(art, src, origin_map)
            if not art.language:
                art.language = src.language or art.origin_language or ""
            if not self.store.insert_article(art):
                result.duplicates += 1
                continue
            result.accepted += 1
            event = self._find_event(art, events, index)
            if event is None:
                event = self._create_event(art, now)
                events[event.event_id] = event
                index[event.event_id] = []
                result.new_events += 1
                self.store.add_timeline(event.event_id, now, "event",
                                        f"事件创建：{art.title[:60]}")
            event.articles.append(art)
            index[event.event_id] = self.clusterer.build_entries(event.event_id, event.articles)
            self.store.attach_event(art.article_id, event.event_id)
            touched.add(event.event_id)

        ordered = sorted(touched, key=lambda k: events[k].first_seen)
        for eid in ordered:
            event = events[eid]
            alert = self._finalize(event, now)
            result.updated_events += 1
            result.updated_event_ids.append(eid)
            if alert is not None:
                result.alerts.append(alert)
        return result

    # ---------- 聚类 ----------
    def _find_event(self, art: Article, events: dict, index: dict) -> EventState | None:
        event_id = self.clusterer.find_event(art.title, art.published_at, art.language, index)
        return events.get(event_id) if event_id else None

    def _create_event(self, art: Article, now: float) -> EventState:
        text = f"{art.title} {art.summary}"
        return EventState(
            event_id=sha1_id("ev", art.url),
            title=art.title,
            summary=art.summary,
            domain=self.scorer.domain_of(text),
            status=STATUS_PENDING,
            first_seen=art.published_at or now,
            last_update=art.published_at or now,
            demo=art.demo,
        )

    # ---------- 独立 origin ----------
    def compute_origins(self, articles: list[Article]) -> list[OriginInfo]:
        return self._origins(articles)

    def _resolve_origin(self, art: Article, src, origin_map: dict) -> None:
        """显式 origin_id 优先；其次按署名线索追溯；否则保守使用发布者自身。"""
        explicit = origin_map.get(art.origin_id) if art.origin_id else None
        if art.origin_id and explicit:
            art.origin_name = explicit.get("name", art.origin_id)
            art.origin_grade = explicit.get("grade")
            art.origin_local = bool(explicit.get("excluded_local", False))
            art.origin_country = explicit.get("country", "")
            art.origin_language = explicit.get("language", "")
            art.origin_circle = explicit.get("circle", "")
            return
        if art.origin_id:
            traced = self.registry.get(art.origin_id)
            if traced is not None:
                self._fill_from_source(art, traced)
                return
            # 非注册表来源的显式链 ID（如匿名消息链）：保守按未知等级处理。
            art.origin_name = art.origin_id
            art.origin_grade = None
            art.origin_local = False
            art.origin_country = art.origin_country or ""
            art.origin_language = art.origin_language or ""
            art.origin_circle = art.origin_circle or ""
            return
        name = self._find_attribution(art, src)
        if name:
            sid = self.registry.match_alias(name)
            traced = self.registry.get(sid) if sid else None
            if traced is not None:
                self._fill_from_source(art, traced)
                art.attribution = name
                return
            if self.registry.is_local_media(name):
                art.origin_id = "local-" + sha1_id("o", name).split("-", 1)[1]
                art.origin_name = name
                art.origin_grade = None
                art.origin_local = True
                art.origin_country = ""
                art.origin_language = ""
                art.origin_circle = ""
                art.attribution = name
                return
        self._fill_from_source(art, src)

    def _fill_from_source(self, art: Article, src) -> None:
        # 同一媒体组织的栏目/语言/平台发布共用 organization_id，只算一个独立 origin；
        # origin_name 保留具体栏目名，保证展示可读。
        art.origin_id = src.organization_id or src.source_id
        art.origin_name = src.name
        art.origin_grade = src.grade
        art.origin_local = bool(src.excluded_local)
        art.origin_country = src.country
        art.origin_language = src.language
        art.origin_circle = src.circle

    def _find_attribution(self, art: Article, src) -> str | None:
        text = f"{art.title} {art.summary}"
        own = {src.name.lower()} | {a.lower() for a in src.aliases}
        for pattern in self._attr_patterns:
            mobj = pattern.search(text)
            if not mobj:
                continue
            name = mobj.group(1).strip().strip(",;、。．. ")
            if not name or name.lower() in own:
                continue
            return name
        return None

    def _origins(self, articles: list[Article]) -> list[OriginInfo]:
        by_id: dict[str, OriginInfo] = {}
        for a in articles:
            oi = by_id.get(a.origin_id or "")
            if oi is None:
                oi = OriginInfo(origin_id=a.origin_id or "", name=a.origin_name or a.origin_id or "",
                                grade=a.origin_grade, is_local=bool(a.origin_local))
                by_id[oi.origin_id] = oi
            oi.source_ids.add(a.source_id)
            if a.origin_country:
                oi.countries.add(a.origin_country)
            if a.origin_language:
                oi.languages.add(a.origin_language)
            if a.origin_circle:
                oi.circles.add(a.origin_circle)
            if oi.first_at == 0.0 or a.published_at < oi.first_at:
                oi.first_at = a.published_at
            oi.latest_at = max(oi.latest_at, a.published_at)
        return list(by_id.values())

    # ---------- 状态迁移 ----------
    def _transition(self, event: EventState, origins: list[OriginInfo]) -> str:
        if event.status == STATUS_CORRECTED:
            return STATUS_CORRECTED
        reliable_ids = {o.origin_id for o in origins if o.reliable}
        if any(a.contradict and a.origin_id in reliable_ids for a in event.articles):
            return STATUS_DISPUTED
        if any(a.is_correction and a.origin_id in reliable_ids for a in event.articles):
            return STATUS_CORRECTED
        if len(reliable_ids) >= 2:
            return STATUS_VERIFIED
        return STATUS_PENDING

    # ---------- 评分与决策 ----------
    def _effective_thresholds(self, settings) -> dict:
        thr = dict(self.scorer.cfg["thresholds"])
        thr.update(settings.thresholds or {})
        return thr

    def _decide(self, event: EventState, prev_status: str, origins: list[OriginInfo],
                scores, thr: dict, settings, now: float) -> Decision:
        def suppress(reason: str) -> Decision:
            return Decision(False, None, "", [], reason)

        if settings.global_paused:
            return suppress("全局暂停中，所有推送停止")
        if event.muted:
            return suppress("该事件已被设为不再提醒")
        if self._in_dnd(settings.dnd, now):
            return suppress("处于免打扰时段")
        # 已有提醒在推送队列等待实际展示：抑制重复入队，避免实际展示前采集到
        # 新转载时不断产生首次提醒（实际展示成功后 alert_pending 由
        # mark_alert_presented 清零，后续更新/更正按既有冷却规则正常评估）。
        if event.alert_pending:
            return suppress("已有提醒进入推送队列，等待实际展示")

        reliable = [o for o in origins if o.reliable]
        has_sa = any((o.grade or "") in ("S", "A") for o in origins)
        gate = (event.status == STATUS_VERIFIED) or (event.status == STATUS_PENDING and has_sa)
        groups = self.scorer.region_language_groups(origins)
        circles = self.scorer.circles(origins)

        streams: list[str] = []
        # 两条判决通道（v1.0.3）都要求 has_new_fact：纯评论/回顾/播客不推送。
        # 通道 A：出圈性 H 独立判决，达到出圈条件即可推送，不要求 I/R。
        if (settings.general_enabled and event.status == STATUS_VERIFIED
                and scores.has_new_fact
                and scores.H >= thr["H_push"] and len(reliable) >= thr["H_min_origins"]
                and max(groups, circles) >= thr["H_min_groups"]):
            streams.append(STREAM_GENERAL)
        # 通道 B：重要 I 与相关 R 联合判决，必须同时达到各自阈值才推送
        # （高 R 低 I / 高 I 低 R 均不推送）。gate = 已核验，或待核验且有
        # S/A 来源；已核验事件不额外要求 S/A，单一 B 仍不能推送。
        # 兴趣相关度 R 已在 _finalize 中折算为有效个人相关度（标签偏好驱动；
        # 无标签/无偏好时退回旧版固定领域评分）。旧版行为（relevance 未接入）
        # 保持“领域开关 + 关键词 R”门槛不变；接入后标签偏好单独即可达到门槛，
        # 新领域不再受固定领域限制。
        legacy_domain_ok = (event.domain in settings.interests
                            and settings.interests.get(event.domain))
        joint_ok = (scores.has_new_fact and gate
                    and scores.I >= thr["I_push"] and scores.R >= thr["R_push"]
                    and (legacy_domain_ok if self.relevance is None else True))
        if joint_ok:
            # 同一联合通道的两个组成条件：一次决策、一次弹窗，streams 顺序
            # 固定为 [重大, 兴趣]，不得重复入队。
            streams.extend([STREAM_MAJOR, STREAM_INTEREST])

        if not event.alerted:
            if streams:
                return Decision(True, "first", REASON_TEXTS["first"], streams, None)
            return suppress("未达到任何推送门槛（观察池）")

        reason = None
        if event.status != prev_status:
            reason = _STATUS_UPDATE_MAP.get(event.status)
        if reason is None and streams and scores.has_new_fact \
                and (set(scores.fact_numbers) - set(event.fact_signature)):
            reason = "substantive"
        if reason is None:
            return suppress("无合规更新（同源转载/来源数增加/标题改写不重复提醒）")
        if reason == "verified" and not streams:
            return suppress("已核验但当前未达到推送门槛")
        if reason != "corrected" and event.last_alert_at is not None \
                and (now - event.last_alert_at) < thr["cooldown_minutes"] * 60:
            return suppress(f"更新冷却期内（{thr['cooldown_minutes']} 分钟）")
        return Decision(True, reason, REASON_TEXTS[reason], streams, None)

    @staticmethod
    def _in_dnd(dnd, now: float) -> bool:
        if dnd is None or not getattr(dnd, "enabled", False):
            return False

        def minutes(text) -> int | None:
            mobj = _TIME_RE.match(str(text).strip())
            if not mobj:
                return None
            return int(mobj.group(1)) * 60 + int(mobj.group(2))

        start, end = minutes(dnd.start), minutes(dnd.end)
        if start is None or end is None:
            # 非法时间配置安全禁用（不得让处理流程崩溃）。
            log.warning("免打扰时间配置非法（%r - %r），免打扰已安全禁用", dnd.start, dnd.end)
            return False
        cur = datetime.fromtimestamp(now)
        cur_min = cur.hour * 60 + cur.minute
        if start <= end:
            return start <= cur_min < end
        return cur_min >= start or cur_min < end

    # ---------- 收尾与持久化 ----------
    # 打标重试上限：模型不可用时每事件最多重试 3 次，之后保持无标签（旧版行为），
    # 绝不让打标失败阻塞推送决策或丢失新闻。
    _TAG_MAX_ATTEMPTS = 3

    # 配置恢复后的单批历史补标上限（由后台 worker 分批调用，直到无剩余）。
    RETRY_TAGS_BATCH_LIMIT = 50

    def retry_failed_tags(self, limit: int = RETRY_TAGS_BATCH_LIMIT) -> int:
        """配置恢复后的历史补标：只处理无标签且 tag_attempts==0 的事件。

        - 最多处理 limit 条；逐条调用 _ensure_tags 并 upsert_event 持久化；
        - 只恢复标签：不重新评分、不生成/补弹历史提醒、不改 alerted 状态；
        - 只选 attempts==0：打标失败过的事件在本恢复轮次内不再反复占用名额
          （失败已计数，等下一次配置指纹变化重置后再试）；
        - 返回处理后仍剩余的无标签且 attempts==0 事件数量（0 表示本轮恢复
          完成，后台 worker 可停止）。tagger 不可用时返回 0（无从恢复，
          也不得让 worker 无限重试）。
        """
        if self.tagger is None:
            return 0
        candidates = [ev for ev in self.store.load_events()
                      if not ev.tags and ev.tag_attempts == 0]
        batch = candidates[:max(1, int(limit))]
        for ev in batch:
            self._ensure_tags(ev)
            self.store.upsert_event(ev)
        remaining = [ev for ev in self.store.load_events()
                     if not ev.tags and ev.tag_attempts == 0]
        return len(remaining)

    def _ensure_tags(self, event: EventState) -> None:
        """推送决策前为事件补齐开放标签（打标在事件处理流程内完成）。

        - 已有标签（含历史事件补标成功）直接返回；
        - 失败计数达到上限后不再重试，保持无标签并沿用旧版评分；
        - 任何异常只记录日志并计数，绝不向上抛（不丢新闻、不丢历史）。
        """
        if self.tagger is None or event.tags or event.tag_attempts >= self._TAG_MAX_ATTEMPTS:
            return
        texts = [a.summary for a in event.articles if a.summary]
        if not texts:
            texts = [event.summary] if event.summary else []
        try:
            tags = self.tagger.tag_texts(event.title, texts)
            if tags:
                event.tags = tags
                self.store.add_timeline(event.event_id, self.clock(), "tags",
                                        "生成标签：" + "、".join(tags[:6]))
            else:
                event.tag_attempts += 1
        except Exception as exc:  # noqa: BLE001 - 打标失败必须降级而非中断处理
            event.tag_attempts += 1
            log.info("事件打标失败（第 %d 次，保持无标签）: %s: %s",
                     event.tag_attempts, event.event_id, type(exc).__name__)

    def _apply_correction_content(self, event: EventState, origins: list[OriginInfo],
                                  now: float) -> None:
        """最新可靠更正的事实内容并入事件标题与摘要。

        - 普通转载/新增报道不覆盖首发摘要，只有可靠 origin 的更正才更新。
        - 更新前的事件标题/摘要保留在时间线与既有文章里，不被抹除。
        """
        reliable_ids = {o.origin_id for o in origins if o.reliable}
        cands = [a for a in event.articles
                 if a.is_correction and a.origin_id in reliable_ids]
        if not cands:
            return
        latest = max(cands, key=lambda a: (a.published_at, a.article_id))
        title = _strip_correction_prefix(latest.title)
        summary = (latest.summary or "").strip()
        changed = bool(title and title != event.title) or bool(summary and summary != event.summary)
        if title:
            event.title = title
        if summary:
            event.summary = summary
        if changed:
            self.store.add_timeline(event.event_id, now, "correction",
                                    f"更正内容并入事件：{event.title[:60]}")

    def _finalize(self, event: EventState, now: float) -> Alert | None:
        origins = self._origins(event.articles)
        prev_status = event.status
        event.status = self._transition(event, origins)
        if event.status == STATUS_CORRECTED:
            self._apply_correction_content(event, origins, now)
        last_at = max((a.published_at for a in event.articles), default=event.first_seen)
        event.last_update = max(event.last_update, last_at, event.first_seen)
        settings = self._settings_provider()
        thr = self._effective_thresholds(settings)
        # 标签生成必须先于推送决策：无标签时后续全部退回旧版行为。
        self._ensure_tags(event)
        scores = self.scorer.score(event.title, [a.summary for a in event.articles],
                                   origins, event.first_seen, event.last_update, now)
        # 个性化相关度：标签偏好驱动 R（个人明确反馈不被旧版固定领域覆盖），
        # 仅在事件无任何个人标签匹配时回退旧版固定领域评分（冷启动/兼容）；
        # 只替换个人相关度 R，出圈度 H / 重要度 I / 核验状态不受偏好影响。
        if self.relevance is not None:
            legacy_enabled = bool(event.domain in settings.interests
                                  and settings.interests.get(event.domain))
            try:
                effective_r, r_components = self.relevance.compute(
                    event.tags, scores.R, legacy_enabled)
            except Exception:  # noqa: BLE001 - 偏好计算失败退回旧版 R
                log.exception("个性化相关度计算失败，退回旧版评分")
                effective_r, r_components = scores.R, {}
            scores.R = effective_r
            scores.components.update(r_components)
        event.scores_h, event.scores_i, event.scores_r = scores.H, scores.I, scores.R
        decision = self._decide(event, prev_status, origins, scores, thr, settings, now)
        event.fact_signature = scores.fact_numbers

        self.store.upsert_event(event)
        if event.status != prev_status:
            detail = f"状态 {STATUS_LABELS.get(prev_status, prev_status)} → {STATUS_LABELS.get(event.status, event.status)}"
            if event.status == STATUS_CORRECTED:
                detail += "（更正生效，保留时间线）"
            if event.status == STATUS_DISPUTED:
                detail += "（可靠来源冲突，不写成确定事实）"
            self.store.add_timeline(event.event_id, now, "status", detail)
        if decision.alert:
            # 评审通过 ≠ 已推送：只标记排队等待实际展示，绝不提前写
            # alerted / last_alert_*；实际展示成功由 UI/入口经
            # Store.mark_alert_presented 提交并写入 kind='alert' timeline。
            event.alert_pending = True
            self.store.upsert_event(event)
            stream_text = "、".join(STREAM_LABELS.get(s, s) for s in decision.streams) or "更新提醒"
            self.store.add_timeline(event.event_id, now, "alert_queued",
                                    f"进入推送队列，等待展示：{decision.reason_text}｜通道：{stream_text}")
            return self._build_alert(event, origins, decision)
        if decision.suppressed:
            log.info("事件 %s 未提醒：%s", event.event_id, decision.suppressed)
        return None

    # source_material（AI 概括素材）上限：只汇总已有 feed 内容，不抓网页正文。
    _MATERIAL_MAX_ITEMS = 6
    _MATERIAL_ITEM_SUMMARY_CHARS = 1200
    _MATERIAL_ITEM_TITLE_CHARS = 150
    _MATERIAL_MAX_CHARS = 8000

    @staticmethod
    def _reliable_articles(articles: list[Article]) -> list[Article]:
        """可靠 origin 的文章（S/A/B 且非地方来源）。"""
        return [a for a in articles
                if (a.origin_grade in RELIABLE_GRADES) and not a.origin_local]

    @classmethod
    def _pick_detail_url(cls, event: EventState) -> str:
        """为“查看详情”按钮选择一条报道链接。

        优先可靠 origin 的文章，再按 published_at/fetched_at 取较新的一篇；
        只接受 http/https，无有效链接返回空字符串，绝不伪造 URL。
        """
        valid = [a for a in event.articles
                 if isinstance(a.url, str) and a.url.startswith(("http://", "https://"))]
        if not valid:
            return ""
        pool = cls._reliable_articles(valid) or valid
        latest = max(pool, key=lambda a: (a.published_at, a.fetched_at, a.article_id))
        return latest.url

    @classmethod
    def _build_source_material(cls, event: EventState) -> str:
        """汇总最多 6 篇报道的公开标题/摘要，供后台 AI 概括使用。

        优先可靠 origin 的文章并按发布时间呈现；单篇标题/摘要截断，总上下文
        有硬上限，避免把无限长正文发给模型；只使用已有 feed 内容。
        """
        articles = [a for a in event.articles if (a.title or a.summary)]
        if not articles:
            return ""
        pool = cls._reliable_articles(articles) or articles
        chosen = sorted(pool, key=lambda a: (-(a.published_at), a.article_id))
        chosen = sorted(chosen[:cls._MATERIAL_MAX_ITEMS],
                        key=lambda a: (a.published_at, a.article_id))
        parts: list[str] = []
        total = 0
        for a in chosen:
            origin = a.origin_name or a.source_id
            title = (a.title or "")[:cls._MATERIAL_ITEM_TITLE_CHARS]
            summary = (a.summary or "")[:cls._MATERIAL_ITEM_SUMMARY_CHARS]
            block = (f"[来源 {origin}（source_id={a.source_id}）]\n"
                     f"标题：{title}\n摘要：{summary}").strip()
            remain = cls._MATERIAL_MAX_CHARS - total
            if len(block) > remain:
                if remain < 200:
                    break
                block = block[:remain]
            parts.append(block)
            total += len(block)
            if total >= cls._MATERIAL_MAX_CHARS:
                break
        return "\n\n".join(parts)[:cls._MATERIAL_MAX_CHARS]

    @classmethod
    def _build_alert(cls, event: EventState, origins: list[OriginInfo],
                     decision: Decision) -> Alert:
        reliable = [o for o in origins if o.reliable]
        names = [o.name for o in reliable] or [o.name for o in origins]
        summary = event.summary or (event.articles[0].summary if event.articles else "")
        return Alert(
            event_id=event.event_id,
            title=event.title[:90],
            summary=summary[:180],
            domain=event.domain,
            status=event.status,
            origin_count=len(reliable),
            origin_names=names[:3],
            reason_key=decision.reason_key,
            reason_text=decision.reason_text,
            streams=list(decision.streams),
            latest_at=event.last_update,
            demo=event.demo,
            detail_url=cls._pick_detail_url(event),
            source_material=cls._build_source_material(event),
            tags=list(event.tags),
        )
