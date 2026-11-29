"""漏推管理：用户手动提交“想要但系统没有推送”的新闻。

双重意义（与个性化改造指导文档一致）：
1. 较强的正反馈：提交新闻的全部标签获得较强权重提升；
2. 漏推样本：记录该新闻处于哪个环节（未采集 / 已采集未提醒等）及原因，
   供后续基于真实使用反馈调整。

边界：
- 提交必须具有非空标题（URL-only 不能假装具备新闻语义；链接仅辅助定位）；
- 提交幂等：写库与打标之前按规范化 URL（或无 URL 时的规范化标题）查重，
  重复提交直接返回既有记录且不重复加权（duplicate=True）；
- 手动提交的新闻只作为兴趣样本，不获得额外可信度，不参与核验状态计算；
- 每次有效提交（含重复提交）都做本地模糊检索：在既有事件标题与事件内文章
  标题中找最相似项，达到门槛即由界面立即推送该已有事件（纯本地检索，
  不联网搜索、不抓网页、不虚构新闻）；
- 单次漏推不得自动改变全局阈值或绕过信源规则（本模块只做记录、本地检索
  与标签反馈）。

联网补缺（本轮新增，固定顺序见指导 3.1）：
- 本地命中绝不联网；仅本地未命中且联网可用（DeepSeek 预设 + 有效密钥）时，
  用一次 Fetch（用户 URL）+ 至多一次 Search（标题）找回真实网页；
- 候选确定性排序，必要时由通用模型做一次结构化同事件判断（只接受真实候选
  序号，绝不接受模型生成的 URL）；模型不可用/输出无效时仅允许高置信兜底
  （top >= 0.60 且领先 >= 0.10），否则明确“联网后仍未可靠匹配”；
- 找回网页入库为 pending 待核验事件：动态来源 grade=None、H/I/R 零值，
  绝不调用常规流程把单次提交转化为可靠来源；
- 对找回的真实标题/内容打标，标签进入 submission 角色且只加权一次；
  标签同时回写找回事件并持久化（事件已有标签时不覆盖、不再加权），
  保证本地检索推送路径能看到这些标签；
- 联网失败/不可用一律降级为原始输入打标与样本记录，绝不丢提交；
- 重复提交已有匹配则不联网不加重；早先未匹配的重复提交可在能力恢复后
  重试补缺：复用提交 ID、不新增提交、不改既有标签、不重复加权。
"""
from __future__ import annotations

import difflib
import logging
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .clustering import tokenize
from .feed import parse_date
from .models import (Article, EventState, STATUS_PENDING, sha1_id)
from .sources import (make_web_source, normalize_site_domain,
                      web_source_id_for_url)

log = logging.getLogger("news_sentinel.missed")

# 漏推环节标记（stage）。
STAGE_COLLECTED_ALERTED = "collected_alerted"      # 已采集且该事件曾推送提醒
STAGE_COLLECTED_UNALERTED = "collected_unalerted"  # 已采集并入事件，但未达推送门槛
STAGE_NOT_COLLECTED = "not_collected"              # 未采集（来源范围外/采集失败等）
STAGE_RECOVERED_ONLINE = "recovered_online"        # 联网找回（待核验）

STAGE_LABELS = {
    STAGE_COLLECTED_ALERTED: "已采集且已推送过提醒",
    STAGE_COLLECTED_UNALERTED: "已采集并入事件，但未达到推送门槛",
    STAGE_NOT_COLLECTED: "未采集（可能在来源与 feed 范围之外）",
    STAGE_RECOVERED_ONLINE: "联网找回（待核验）",
}

# 联网补缺结果状态（web_status，供界面区分展示）。
WEB_STATUS_RECOVERED = "recovered"            # 联网找回成功
WEB_STATUS_NO_MATCH = "no_reliable_match"     # 联网已执行但无可靠匹配
WEB_STATUS_UNAVAILABLE = "unavailable"        # 联网能力不可用（未配置/非 DeepSeek）
WEB_STATUS_FAILED = "failed"                  # 联网检索失败（降级保留原始提交）

# 幂等去重时移除的跟踪参数：utm_* 前缀与常见点击追踪参数。
_TRACKING_PARAM_EXACT = frozenset({"spm", "fbclid", "gclid"})

# 联网找回正文入库上限：与既有文章摘要上限一致（不虚构超长正文）。
_RECOVERED_SUMMARY_MAX_CHARS = 2000

# 打标异常保存进 tag_error 的最大长度（简短可读，不含请求头或密钥）。
_TAG_ERROR_MAX_CHARS = 120


def _safe_tag_error(exc: Exception) -> str:
    """把打标异常转成简短、可读、不含密钥的错误说明（仅异常消息，截断）。"""
    text = " ".join(str(exc).split())
    if not text:
        text = type(exc).__name__
    return text[:_TAG_ERROR_MAX_CHARS]


def normalize_url(url: str) -> str:
    """URL 规范化（漏推幂等去重依据）：

    scheme/hostname 小写、去 fragment、去默认 80/443 端口、空 path 归一为
    “/”、移除 utm_* / spm / fbclid / gclid 跟踪参数并按剩余 query 排序。
    无法解析或非 http(s) 的输入按同样流程尽力规范化；空输入返回空字符串。
    """
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return " ".join(raw.split()).casefold()
    scheme = parts.scheme.lower()
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, _, hostport = netloc.rpartition("@")
        hostport = hostport.lower()
        netloc = f"{userinfo}@{hostport}"
    else:
        netloc = netloc.lower()
    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]
    path = parts.path or "/"
    query_items = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                   if not _is_tracking_param(k)]
    query_items.sort()
    return urlunsplit((scheme, netloc, path, urlencode(query_items), ""))


def _is_tracking_param(name: str) -> bool:
    lowered = name.strip().lower()
    return lowered.startswith("utm_") or lowered in _TRACKING_PARAM_EXACT


def normalize_title(title: str) -> str:
    """无 URL 时的去重依据：压缩连续空白并 casefold。"""
    return " ".join((title or "").split()).casefold()


# 模糊检索最佳匹配门槛：分数达到该值才视为“足够相似”，允许推送既有事件。
# 不使用聚类的 48 小时时间窗：这里检索的是全部历史事件。
BEST_MATCH_THRESHOLD = 0.30

# 包含匹配（一方规范化字符串包含另一方且较短方长度 >= 4）的确定性分数下限，
# 保留原前缀/包含匹配能力。
_CONTAINMENT_SCORE = 0.90


def title_similarity(left: str, right: str) -> float:
    """标题相似度（确定性，供漏推提交模糊检索与测试；只用标准库）。

    - 规范化沿用 normalize_title（压缩空白 + casefold）；空文本为 0；
    - 规范化后完全相同为 1.0；
    - 一方包含另一方且较短方长度 >= 4：至少 0.90（保留原前缀/包含匹配）；
    - 其余情况要求两边 token（clustering.tokenize：英文词/数字/中文 bigram）
      至少共享 2 个，否则为 0；共享时取 max(token_jaccard, 序列相似度*0.75)。
    """
    left_norm = normalize_title(left)
    right_norm = normalize_title(right)
    if not left_norm or not right_norm:
        return 0.0
    if left_norm == right_norm:
        return 1.0
    shorter, longer = sorted((left_norm, right_norm), key=len)
    if len(shorter) >= 4 and shorter in longer:
        return _CONTAINMENT_SCORE
    left_tokens = tokenize(left_norm)
    right_tokens = tokenize(right_norm)
    shared = left_tokens & right_tokens
    if len(shared) < 2:
        return 0.0
    token_jaccard = len(shared) / len(left_tokens | right_tokens)
    sequence = difflib.SequenceMatcher(None, left_norm, right_norm).ratio()
    return max(token_jaccard, sequence * 0.75)


class MissedSubmissionService:
    """手动提交 + 规则化漏推分析 + 标签强反馈 + 本地未命中后的联网补缺。

    依赖注入：store（查找已收录文章/事件）、tagger（可选，未配置模型时为
    None，提交仍记录样本但不产生标签反馈）、preference（可选）、retriever
    （可选 WebRetriever；None 表示不联网）、model_client（可选，同事件判断
    用通用模型；None 时仅确定性兜底）、registry/dynamic_sources（可选，找回
    后登记未分级动态来源；缺省只计算来源 ID 不登记）。
    """

    def __init__(self, store, preference=None, tagger=None, retriever=None,
                 model_client=None, registry=None, dynamic_sources=None,
                 clock=time.time):
        self.store = store
        self.preference = preference
        self.tagger = tagger
        self.retriever = retriever
        self.model_client = model_client
        self.registry = registry
        self.dynamic_sources = dynamic_sources
        self._clock = clock

    # ---- 对外入口 ----
    def submit(self, url: str, title: str, summary: str) -> dict:
        """提交一条新闻并完成分析；返回结果摘要（供界面展示）。

        固定顺序：校验 → 幂等检查 → 本地 URL/标题匹配 → 本地未命中且联网
        可用时联网补缺（一次 Fetch + 至多一次 Search）→ 找回入库/明确降级。
        """
        title = (title or "").strip()
        url = (url or "").strip()
        summary = (summary or "").strip()
        if not title:
            raise ValueError("请填写新闻标题；链接可辅助定位，但不能替代标题")
        duplicate = self._find_duplicate(url, title)
        if duplicate is not None:
            return self._handle_duplicate(duplicate)
        submission_id = self.store.add_submission(url, title, summary, self._clock())
        collected, stage, detail, matched_event_id, match_score = self._analyze(url, title)
        if not collected:
            web = self._recover_online(submission_id, url, title, summary,
                                       reuse_submission=False)
            if web.get("recovered"):
                return web["result"]
            # 联网不可用 / 失败 / 无可靠匹配：明确说明并降级为原始提交记录。
            detail = self._merge_web_detail(detail, web)
        else:
            web = None
        tags, tag_error = self._tag_with_error(
            title or url, [summary] if summary else [],
            "补投新闻打标失败（仅记录样本）")
        self.store.set_submission_analysis(submission_id, collected, stage, detail,
                                           tags, matched_event_id)
        boosted = 0
        if tags and self.preference is not None:
            self.preference.add_tags(tags, role="submission")
            boosted = len(tags)
        result = {"submission_id": submission_id, "collected": collected, "stage": stage,
                  "stage_label": STAGE_LABELS.get(stage, stage), "detail": detail,
                  "matched_event_id": matched_event_id, "match_score": match_score,
                  "tags": tags, "boosted_tags": boosted,
                  "duplicate": False, "match_kind": "local"}
        if web:
            result["web_status"] = str(web.get("web_status") or "")
            result["web_reason"] = str(web.get("web_reason") or "")
        if tag_error:
            result["tag_error"] = tag_error
        return result

    # ---- 打标（区分未生成标签的具体原因） ----
    def _tag_with_error(self, title: str, texts: list[str],
                        log_context: str) -> tuple[list[str], str]:
        """打标并把“标签为空”的具体原因带回给界面（tag_error）。

        区分三种情况：tagger 未配置 / tagger 抛错（异常消息经 _safe_tag_error
        截断为简短说明，不含请求头或密钥）/ 模型返回空标签。
        返回 (tags, tag_error)；tag_error 非空表示本次未生成标签及其原因，
        日志记录同样的安全错误信息，绝不记录请求头或密钥。
        """
        if self.tagger is None:
            return [], "打标器未配置（模型未启用），仅记录样本"
        try:
            tags = self.tagger.tag_texts(title, texts)
        except Exception as exc:  # noqa: BLE001 - 打标失败不丢提交/找回结果
            reason = _safe_tag_error(exc)
            log.info("%s: %s", log_context, reason)
            return [], reason
        if not tags:
            return [], "模型未返回有效标签"
        return list(tags), ""

    # ---- 幂等与重复恢复 ----
    def _find_duplicate(self, url: str, title: str) -> dict | None:
        """写库前的幂等检查：返回既有记录完整摘要（含审计字段）或 None。

        - 双方都有 URL：按规范化 URL 比较；
        - 双方都无 URL：按规范化标题（压缩空白 + casefold）比较；
        - 一方有 URL 一方没有：不视为重复。
        """
        norm_url = normalize_url(url)
        norm_title = normalize_title(title)
        for row in self.store.submission_rows():
            row_url = (row[1] or "").strip()
            row_norm_url = normalize_url(row_url)
            if norm_url and row_norm_url:
                is_dup = norm_url == row_norm_url
            elif not norm_url and not row_norm_url:
                is_dup = normalize_title(row[2] or "") == norm_title
            else:
                is_dup = False
            if is_dup:
                return self._row_to_dict(row)
        return None

    @staticmethod
    def _row_to_dict(row: tuple) -> dict:
        return {"submission_id": int(row[0]), "url": str(row[1] or ""),
                "title": str(row[2] or ""), "summary": str(row[3] or ""),
                "collected": bool(row[5]), "stage": str(row[6] or ""),
                "detail": str(row[7] or ""), "tags": list(row[8]),
                "matched_event_id": str(row[9] or ""),
                "resolved_url": str(row[10] or ""), "resolved_title": str(row[11] or ""),
                "resolved_summary": str(row[12] or ""), "site_name": str(row[13] or ""),
                "match_method": str(row[14] or ""), "source_id": str(row[15] or "")}

    def _handle_duplicate(self, duplicate: dict) -> dict:
        """重复提交：已有匹配不联网不加重；未匹配的旧提交可重试联网补缺。"""
        result = dict(duplicate)
        result["stage_label"] = STAGE_LABELS.get(result.get("stage", ""),
                                                 result.get("stage", ""))
        result["duplicate"] = True
        result["boosted_tags"] = 0
        result["match_score"] = None  # 重复记录未保存分数，不迁移数据库结构
        result["match_kind"] = "duplicate"
        if result.get("matched_event_id"):
            result["web_status"] = ""
            return result
        # 早先未匹配成功的重复提交：能力恢复后重试补缺（复用提交 ID）。
        web = self._recover_online(int(result["submission_id"]),
                                   result.get("url", ""), result.get("title", ""),
                                   result.get("summary", ""),
                                   reuse_submission=True)
        if web.get("recovered"):
            recovered = web["result"]
            recovered["duplicate"] = True  # 仍是重复提交：不新增记录
            recovered["match_kind"] = "online"
            return recovered
        result["web_status"] = str(web.get("web_status") or "")
        result["web_reason"] = str(web.get("web_reason") or "")
        return result

    # ---- 本地分析（与旧版一致） ----
    def _analyze(self, url: str, title: str) -> tuple[bool, str, str, str, float]:
        """规则化漏推分析：定位新闻处于采集/聚类/推送的哪个环节。

        URL 精确命中优先（match_score=1.0）；未命中再对既有事件标题与事件内
        文章标题做模糊检索，全局取分数最高事件，同分按 event_id 排序保持
        确定性；低于门槛视为未采集（明确“未推送”）。
        """
        matched_event_id = self.store.find_event_id_by_url(url) if url else None
        match_score = 1.0 if matched_event_id else 0.0
        if matched_event_id is None:
            matched_event_id, match_score = self._best_fuzzy_match(title)
        if matched_event_id is None:
            return (False, STAGE_NOT_COLLECTED,
                    "未找到足够相似的已收录新闻，未推送。该新闻可能来自未接入来源、"
                    "feed 抓取失败，或聚类未能与既有事件合并。", "", 0.0)
        event = None
        for ev in self.store.load_events():
            if ev.event_id == matched_event_id:
                event = ev
                break
        if event is None:
            return (True, STAGE_COLLECTED_UNALERTED,
                    "文章已收录，但所属事件记录缺失（异常状态，仅记录）。",
                    matched_event_id, match_score)
        if event.alerted:
            return (True, STAGE_COLLECTED_ALERTED,
                    f"该新闻已并入事件「{event.title[:40]}」且曾推送提醒。",
                    matched_event_id, match_score)
        detail = (f"该新闻已并入事件「{event.title[:40]}」，但尚未推送："
                  f"H={event.scores_h:.0f} I={event.scores_i:.0f} R={event.scores_r:.0f}｜"
                  f"状态={event.status}｜免打扰={'是' if event.muted else '否'}"
                  "；单次漏推不自动改变全局阈值。")
        return (True, STAGE_COLLECTED_UNALERTED, detail, matched_event_id, match_score)

    def _best_fuzzy_match(self, title: str) -> tuple[str | None, float]:
        """URL 未命中时的本地模糊检索：在既有事件标题与事件内每篇文章标题中
        找最相似项（不联网、不抓网页）。

        每条事件分别取其事件标题与全部文章标题的最佳分数；全局选分数最高的
        事件；按 event_id 排序后遍历、仅严格更高才替换，保证同分确定性。
        低于 BEST_MATCH_THRESHOLD 视为无匹配。
        """
        if not normalize_title(title):
            return None, 0.0
        best_id = None
        best_score = 0.0
        for ev in sorted(self.store.load_events(), key=lambda e: e.event_id):
            score = title_similarity(title, ev.title)
            for art in ev.articles:
                score = max(score, title_similarity(title, art.title))
            if score > best_score:
                best_score = score
                best_id = ev.event_id
        if best_id is None or best_score < BEST_MATCH_THRESHOLD:
            return None, 0.0
        return best_id, best_score

    # ---- 联网补缺（指导 3.2–3.5） ----
    def _web_retrieval(self):
        # 延迟导入避免与 web_retrieval（依赖本模块的 title_similarity）形成环。
        from . import web_retrieval as wr
        return wr

    def _recover_online(self, submission_id: int, url: str, title: str,
                        summary: str, reuse_submission: bool) -> dict:
        """本地未命中后的联网补缺。预算严格为一次 Fetch + 至多一次 Search。

        返回 {"recovered": True, "result": ...} 或
        {"web_status": ..., "web_reason": ...}；任何异常都降级为状态说明，
        绝不让整条提交失败。
        """
        wr = self._web_retrieval()
        reason = (self.retriever.unavailable_reason() if self.retriever is not None
                  else "本实例未接入联网检索模块")
        if reason:
            return {"web_status": WEB_STATUS_UNAVAILABLE, "web_reason": reason}
        now = self._clock()
        candidate = None
        match_method = ""
        match_score = 0.0
        if url:
            # 用户提供 URL：先一次 Fetch 读取该 URL（用户明确指定的原文）。
            try:
                fetched = self.retriever.fetch(url)
            except wr.WebRetrievalError as exc:
                fetched = wr.WebFetchResult(ok=False, url=url, error=str(exc))
            if fetched.ok:
                candidate = wr.WebSearchResult(
                    title=fetched.title or title, url=url,
                    content=fetched.content, site_name=normalize_site_domain(url))
                match_method = "direct_fetch"
                match_score = 1.0
        if candidate is None:
            # 无 URL 或 Fetch 未得到可用内容：至多一次标题 Search。
            try:
                results = self.retriever.search(title)
            except wr.WebRetrievalError as exc:
                log.info("联网补缺搜索失败（保留原始提交）: %s", type(exc).__name__)
                return {"web_status": WEB_STATUS_FAILED,
                        "web_reason": f"联网搜索失败：{exc}"}
            decision = wr.decide_candidate(title, summary, results,
                                           model_client=self.model_client)
            if not decision.accepted or decision.candidate is None:
                return {"web_status": WEB_STATUS_NO_MATCH,
                        "web_reason": decision.reason or "候选均不可靠"}
            candidate = decision.candidate
            match_method = decision.method or "title_search"
            match_score = float(decision.score)
        return self._ingest_recovered(submission_id, candidate, match_method,
                                      match_score, reuse_submission, now)

    def _ingest_recovered(self, submission_id: int, candidate, match_method: str,
                          match_score: float, reuse_submission: bool,
                          now: float) -> dict:
        """真实网页入库：未分级动态来源 + pending 待核验事件 + 一次性正反馈。"""
        resolved_url = candidate.url
        resolved_title = (candidate.title or "").strip()[:500]
        resolved_summary = (candidate.text_for_tagging() or "").strip()[:_RECOVERED_SUMMARY_MAX_CHARS]
        site_name = ((candidate.site_name or "").strip()
                     or normalize_site_domain(resolved_url))
        source_id = web_source_id_for_url(resolved_url)
        if not source_id:
            return {"web_status": WEB_STATUS_FAILED,
                    "web_reason": "无法从候选 URL 解析域名"}
        self._ensure_dynamic_source(resolved_url, site_name, now)
        event_id = self._store_recovered_event(resolved_url, resolved_title,
                                               resolved_summary, site_name,
                                               source_id, candidate.date, now)
        if event_id is None:
            return {"web_status": WEB_STATUS_FAILED,
                    "web_reason": "找回网页入库失败"}
        # 打标与正反馈：首次提交对真实标题/内容打标并只加权一次；
        # 重复恢复（reuse）不改既有标签、不重复加权。
        tags: list[str] = []
        boosted = 0
        tag_error = ""
        if reuse_submission:
            row = self.store.get_submission(submission_id)
            tags = list(row[8]) if row else []
        else:
            texts = [resolved_summary] if resolved_summary else []
            tags, tag_error = self._tag_with_error(
                resolved_title, texts, "联网找回打标失败（事件仍入库）")
            if tags and self.preference is not None:
                self.preference.add_tags(tags, role="submission")
                boosted = len(tags)
        # 标签回写：首次找回写入生成标签，重复恢复写入既有提交标签；
        # 只写事件状态，不触发任何加权。
        self._persist_event_tags(event_id, tags)
        detail = (f"联网找回：原文来自「{site_name}」，已按待核验入库"
                  f"（动态来源未分级，不改变核验规则）。")
        self.store.set_submission_analysis(submission_id, True, STAGE_RECOVERED_ONLINE,
                                           detail, tags, event_id)
        self.store.set_submission_resolution(submission_id, resolved_url,
                                             resolved_title, resolved_summary,
                                             site_name, match_method, source_id)
        result = {"submission_id": int(submission_id), "collected": True,
                  "stage": STAGE_RECOVERED_ONLINE,
                  "stage_label": STAGE_LABELS[STAGE_RECOVERED_ONLINE],
                  "detail": detail, "matched_event_id": event_id,
                  "match_score": match_score if match_score > 0 else None,
                  "tags": tags, "boosted_tags": boosted,
                  "duplicate": bool(reuse_submission),
                  "match_kind": "online", "web_status": WEB_STATUS_RECOVERED,
                  "web_reason": "",
                  "resolved_url": resolved_url, "resolved_title": resolved_title,
                  "resolved_summary": resolved_summary, "site_name": site_name,
                  "match_method": match_method, "source_id": source_id}
        if tag_error:
            result["tag_error"] = tag_error
        return {"recovered": True, "result": result}

    def _ensure_dynamic_source(self, url: str, site_name: str, now: float) -> None:
        """建立或复用 web_ 前缀动态来源（grade=None），并持久化到独立文件。

        registry/dynamic_sources 缺省时仅由调用方按 ID 归档，不登记。
        """
        if self.registry is None or self.dynamic_sources is None:
            return
        source_id = web_source_id_for_url(url)
        existing = self.registry.get(source_id)
        if existing is not None:
            self.dynamic_sources.upsert_source(existing)
            return
        try:
            src = make_web_source(url, site_name=site_name, discovered_at=now)
        except ValueError:
            return
        if self.registry.add_dynamic(src):
            self.dynamic_sources.upsert_source(src)

    def _persist_event_tags(self, event_id: str, tags: list[str]) -> None:
        """把已生成/既有提交标签回写找回事件并持久化（缺陷修复）。

        - 仅当事件当前没有标签时写入（幂等：重复恢复不覆盖、不加权）；
        - 只写事件状态，不触发 preference 加权；推送路径
          push_submission_match 经 load_events() 读取事件即可看到这些标签。
        """
        if not tags:
            return
        try:
            for ev in self.store.load_events():
                if ev.event_id == event_id:
                    if ev.tags:
                        return  # 事件已有标签：不覆盖、不重复处理
                    ev.tags = list(tags)
                    self.store.upsert_event(ev)
                    return
        except Exception:  # noqa: BLE001 - 回写失败不影响找回结果
            log.exception("找回事件标签回写失败（event_id=%s）", event_id)

    def _store_recovered_event(self, resolved_url: str, resolved_title: str,
                               resolved_summary: str, site_name: str,
                               source_id: str, date_text: str,
                               now: float) -> str | None:
        """找回网页入库：pending 待核验事件、零评分、未分级 origin；URL 幂等。"""
        try:
            existing = self.store.find_event_id_by_url(resolved_url)
            if existing:
                return existing
            published = parse_date(date_text or "", now)
            art = Article(
                article_id=sha1_id("ar", resolved_url), source_id=source_id,
                url=resolved_url, title=resolved_title, summary=resolved_summary,
                published_at=published, fetched_at=now,
                origin_id=source_id, origin_name=site_name or source_id,
                origin_grade=None, origin_local=False,
                origin_country="", origin_language="", origin_circle="",
                demo=False, language="")
            if not self.store.insert_article(art):
                # 并发下他处刚插入同一 URL：直接复用既有事件。
                return self.store.find_event_id_by_url(resolved_url)
            event = EventState(
                event_id=sha1_id("ev", resolved_url), title=resolved_title,
                summary=resolved_summary, status=STATUS_PENDING,
                first_seen=published or now, last_update=now,
                demo=False, scores_h=0.0, scores_i=0.0, scores_r=0.0)
            event.articles.append(art)
            self.store.upsert_event(event)
            self.store.attach_event(art.article_id, event.event_id)
            self.store.add_timeline(event.event_id, now, "event",
                                    f"联网找回待核验事件：{resolved_title[:60]}"
                                    f"（来源：{site_name or source_id}，未分级）")
            return event.event_id
        except Exception:  # noqa: BLE001 - 入库失败降级，不丢原始提交
            log.exception("联网找回事件入库失败（url=%s）", resolved_url)
            return None

    @staticmethod
    def _merge_web_detail(detail: str, web: dict) -> str:
        """把联网结果状态并入未采集明细（界面与审计都能看到明确原因）。"""
        status = str(web.get("web_status") or "")
        reason = str(web.get("web_reason") or "")
        if status == WEB_STATUS_UNAVAILABLE:
            suffix = f"联网补缺不可用（{reason or '未配置'}）；已保留本次提交。"
        elif status == WEB_STATUS_NO_MATCH:
            # 无可靠匹配时必须把具体原因（如“模型判断不可用/失败…”）透传，
            # 界面与审计不再只看到笼统的“未找到可靠匹配”。
            if reason:
                suffix = (f"联网补缺已执行，但未找到可靠匹配（{reason}）；"
                          "已保留本次提交。")
            else:
                suffix = "联网补缺已执行，但未找到可靠匹配；已保留本次提交。"
        elif status == WEB_STATUS_FAILED:
            suffix = f"联网补缺失败（{reason or '原因未知'}）；已按原始输入保留提交。"
        else:
            return detail
        return detail + suffix
