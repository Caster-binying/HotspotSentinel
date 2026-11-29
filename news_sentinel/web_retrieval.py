"""DeepSeek 官方 Search/Fetch 联网补缺：真实候选检索、确定性排序与同事件判断。

边界（与实施指导一致）：
- 仅当 ModelConfig.provider == "deepseek" 且存在有效密钥时才发起请求；
  无配置、无密钥或其他服务商一律视为联网不可用，绝不假装搜索。
- 端点按 resolved base URL 构造并避免重复 /v1：
  Search = POST {base}/v1/tools/search；Fetch = POST {base}/v1/tools/fetch。
- Search 请求体固定 count=5、need_content=true；查询以用户标题为主，
  截断到 128 个 Unicode 字符。
- Fetch 请求体仅含 url；只接受有主机、无用户名密码的 http/https URL。
- 解析只接受真实字段：Search 的 results 数组保留 title/url/snippet/summary/
  content/site_name/date/authority，无效项丢弃；Fetch 解析 title/content，
  空内容不视为成功。模型输出的文字永远不能替代真实候选网页。
- 408/429/500/502/503/504 与网络错误最多重试一次；其他 4xx 不重试；
  必须有超时与响应大小上限；opener/sleeper 可注入供离线测试。
- 候选匹配完全确定性优先：规范化标题相同或包含匹配（>=0.90）直接接受；
  其余候选交给通用模型做一次结构化同事件判断（只允许返回候选序号，
  绝不接受模型生成的 URL）；模型明确判定“不是同一事件”时直接拒绝、
  禁止兜底；模型不可用或输出无效时仅允许高置信兜底
  （top >= 0.60 且领先第二名 >= 0.10），否则不自动匹配。
"""
from __future__ import annotations

import json
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .missed import title_similarity

log = logging.getLogger("news_sentinel.web_retrieval")

# DeepSeek 工具端点常量（端点构造见 WebRetriever._tool_url）。
SEARCH_MAX_RESULTS = 5
QUERY_MAX_CHARS = 128

# 确定性兜底门槛：最高相似度下限与对第二名的领先幅度。
WEB_MATCH_MIN_SCORE = 0.60
WEB_MATCH_MIN_LEAD = 0.10

# 包含匹配直接接受的分数下限（title_similarity 的包含匹配恒为 0.90，
# 完全相同为 1.0，因此 >= 0.90 等价于“规范化相同或高置信包含”）。
DIRECT_ACCEPT_SCORE = 0.90


class WebRetrievalError(Exception):
    """联网检索失败（网络/接口/解析等原因）；调用方必须降级而非中断提交。"""


class WebConfigError(WebRetrievalError):
    """联网能力不可用（无密钥/非 DeepSeek/非法 base_url）；不应发起网络请求。"""


class _PermanentRetrievalError(Exception):
    """不可重试错误（大小超限、非法端点、非法 URL 等）。"""


class _HTTPStatusError(Exception):
    """非 2xx 状态码包装（与真实 urllib HTTPError 统一重试语义）。"""

    def __init__(self, code: int):
        super().__init__(f"HTTP {code}")
        self.code = code


@dataclass
class WebSearchResult:
    """一条真实的搜索候选网页（字段全部来自接口响应，非模型生成）。"""

    title: str
    url: str
    snippet: str = ""
    summary: str = ""
    content: str = ""
    site_name: str = ""
    date: str = ""
    authority: float | None = None

    def text_for_tagging(self) -> str:
        """打标/匹配用的正文素材：content 优先，其次 summary/snippet。"""
        return self.content or self.summary or self.snippet or ""


@dataclass
class WebFetchResult:
    """一次 Fetch 的结果：ok=False 时 error 说明原因，绝不伪造内容。"""

    ok: bool
    url: str = ""
    title: str = ""
    content: str = ""
    error: str = ""


@dataclass
class CandidateDecision:
    """候选匹配决策（可审计）：accepted=False 时 candidate 为 None。"""

    accepted: bool
    candidate: WebSearchResult | None = None
    score: float = 0.0
    method: str = ""  # direct_fetch / title_exact / model / fallback / none
    reason: str = ""


def is_fetchable_url(url: str) -> bool:
    """仅允许有主机、无用户名密码的 http/https URL（Fetch 与候选校验共用）。"""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if parts.username is not None or parts.password is not None:
        return False
    return bool(parts.hostname)


def rank_candidates(user_title: str, results: list[WebSearchResult]) -> list[tuple[float, WebSearchResult]]:
    """按 title_similarity 对候选确定性排序：分数降序，同分按 URL 升序。"""
    scored = [(title_similarity(user_title, r.title), r) for r in results or []]
    scored.sort(key=lambda pair: (-pair[0], pair[1].url))
    return scored


class WebRetriever:
    """DeepSeek 官方 Search/Fetch 客户端（独立于通用 chat() 请求）。

    available() 为 False 时 search/fetch 直接抛 WebConfigError，绝不发请求。
    """

    RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})

    def __init__(self, config, timeout: float = 15.0, max_retries: int = 1,
                 backoff_seconds: float = 1.0,
                 max_response_bytes: int = 1024 * 1024,
                 opener=None, sleeper=time.sleep):
        self.config = config
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.backoff_seconds = backoff_seconds
        self.max_response_bytes = max_response_bytes
        self._opener = opener or urllib.request.urlopen
        self._sleeper = sleeper

    # ---- 能力判断 ----
    def available(self) -> bool:
        """仅 DeepSeek 预设且存在有效密钥（base_url 可解析）时可用。"""
        try:
            return self.unavailable_reason() == ""
        except Exception:  # noqa: BLE001 - 任何配置异常都视为不可用
            return False

    def unavailable_reason(self) -> str:
        """返回不可用原因；可用时返回空字符串（供界面解释，绝不包含 key）。"""
        cfg = self.config
        if cfg.provider != "deepseek":
            return "当前模型服务商不支持联网补缺（仅 DeepSeek 预设启用官方 Search/Fetch）"
        try:
            resolved = cfg.resolved()
            if not resolved.base_url:
                return "模型服务未配置 base_url"
        except Exception:  # noqa: BLE001
            return "模型服务配置非法"
        if not cfg.effective_key():
            return "未配置模型 API key"
        return ""

    def _tool_url(self, kind: str) -> str:
        """构造工具端点：统一按 resolved base URL 构造（默认 DeepSeek 预设
        的空 base_url 在此补全），base 以 /v1 结尾时不再追加 /v1。"""
        base = (self.config.resolved().base_url or "").strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise WebConfigError("模型 base_url 必须是 http/https 地址")
        if base.endswith("/v1"):
            return f"{base}/tools/{kind}"
        return f"{base}/v1/tools/{kind}"

    def _key(self) -> str:
        key = (self.config.effective_key() or "").strip()
        if not key:
            raise WebConfigError("模型 API key 未配置，联网补缺不可用")
        return key

    # ---- 对外操作 ----
    def _ensure_service_allowed(self) -> None:
        """公开方法入口的强制服务限制：不可用（非 DeepSeek/无密钥/配置非法）
        一律抛 WebConfigError，绝不发请求。"""
        reason = self.unavailable_reason()
        if reason:
            raise WebConfigError(reason)

    def search(self, query: str) -> list[WebSearchResult]:
        """一次 Search：count=5、need_content=true；返回真实候选（可能为空）。"""
        self._ensure_service_allowed()
        text = " ".join((query or "").split())[:QUERY_MAX_CHARS]
        if not text:
            raise WebConfigError("搜索查询为空")
        key = self._key()
        url = self._tool_url("search")
        body = {"query": text, "count": SEARCH_MAX_RESULTS, "need_content": True}
        data = self._send(self._build_request(url, body, key))
        return self._parse_search_results(data)

    def fetch(self, url: str) -> WebFetchResult:
        """一次 Fetch：请求体仅含 url；空内容不视为成功。"""
        self._ensure_service_allowed()
        target = (url or "").strip()
        if not is_fetchable_url(target):
            return WebFetchResult(ok=False, url=target,
                                  error="仅允许有主机、无用户名密码的 http/https URL")
        key = self._key()
        endpoint = self._tool_url("fetch")
        data = self._send(self._build_request(endpoint, {"url": target}, key))
        return self._parse_fetch_result(data, target)

    # ---- 传输 ----
    @staticmethod
    def _build_request(url: str, body: dict, key: str) -> urllib.request.Request:
        # key 仅进入 Authorization 头，绝不写入日志。
        return urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": "HotspotSentinel/0.2 (local personal news client)",
            },
            method="POST",
        )

    def _send(self, request: urllib.request.Request) -> bytes:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with self._opener(request, timeout=self.timeout) as resp:
                    code = self._status_code(resp)
                    if code is not None and not 200 <= code < 300:
                        raise _HTTPStatusError(code)
                    data = resp.read(self.max_response_bytes + 1)
                if len(data) > self.max_response_bytes:
                    raise _PermanentRetrievalError(
                        f"响应超过大小上限 {self.max_response_bytes} 字节")
                return data
            except _PermanentRetrievalError as exc:
                raise WebRetrievalError(str(exc)) from exc
            except (_HTTPStatusError, urllib.error.HTTPError) as exc:
                # 408/429/5xx 有限重试；其余非 2xx（含 401/403/404）不重试。
                if exc.code in self.RETRYABLE_HTTP_CODES:
                    last_exc = exc
                else:
                    raise WebRetrievalError(f"HTTP {exc.code}") from exc
            except (urllib.error.URLError, socket.timeout, TimeoutError,
                    OSError, ValueError) as exc:
                last_exc = exc
            if attempt < self.max_retries:
                self._sleeper(self.backoff_seconds)
        raise WebRetrievalError(f"重试 {self.max_retries} 次后仍失败: {last_exc}")

    @staticmethod
    def _status_code(resp) -> int | None:
        status = getattr(resp, "status", None)
        if isinstance(status, int):
            return status
        getcode = getattr(resp, "getcode", None)
        if callable(getcode):
            try:
                code = getcode()
            except Exception:  # noqa: BLE001
                return None
            return code if isinstance(code, int) else None
        return None

    # ---- 解析（严格：无效项丢弃，绝不伪造） ----
    @classmethod
    def _parse_search_results(cls, data: bytes) -> list[WebSearchResult]:
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise WebRetrievalError(f"Search 响应 JSON 解析失败: {exc}") from exc
        if not isinstance(payload, dict):
            raise WebRetrievalError("Search 响应结构异常：顶层不是 JSON 对象")
        items = payload.get("results")
        if items is None:
            items = []
        if not isinstance(items, list):
            raise WebRetrievalError("Search 响应结构异常：results 不是数组")
        results: list[WebSearchResult] = []
        for item in items[:SEARCH_MAX_RESULTS]:  # 最多保留 SEARCH_MAX_RESULTS 条
            result = cls._parse_search_item(item)
            if result is not None:
                results.append(result)
        return results

    @staticmethod
    def _parse_search_item(item) -> WebSearchResult | None:
        if not isinstance(item, dict):
            return None
        title = item.get("title")
        url = item.get("url")
        if not isinstance(title, str) or not title.strip():
            return None
        if not isinstance(url, str) or not is_fetchable_url(url.strip()):
            return None  # 非真实 http/https URL 的候选一律丢弃
        authority = item.get("authority")
        if isinstance(authority, bool) or not isinstance(authority, (int, float)):
            authority = None
        return WebSearchResult(
            title=title.strip(),
            url=url.strip(),
            snippet=item.get("snippet") if isinstance(item.get("snippet"), str) else "",
            summary=item.get("summary") if isinstance(item.get("summary"), str) else "",
            content=item.get("content") if isinstance(item.get("content"), str) else "",
            site_name=item.get("site_name") if isinstance(item.get("site_name"), str) else "",
            date=item.get("date") if isinstance(item.get("date"), str) else "",
            authority=authority,
        )

    @staticmethod
    def _parse_fetch_result(data: bytes, target: str) -> WebFetchResult:
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return WebFetchResult(ok=False, url=target,
                                  error=f"Fetch 响应 JSON 解析失败: {exc}")
        if not isinstance(payload, dict):
            return WebFetchResult(ok=False, url=target, error="Fetch 响应结构异常")
        title = payload.get("title")
        content = payload.get("content")
        title = title.strip() if isinstance(title, str) else ""
        content = content.strip() if isinstance(content, str) else ""
        if not content:
            return WebFetchResult(ok=False, url=target, error="Fetch 返回内容为空")
        return WebFetchResult(ok=True, url=target, title=title, content=content)


# ---- 候选语义判断（程序控制，模型只承担语义判断） ----

# 同事件判断的详细状态（judge_same_event_detailed 返回）。
JUDGE_ACCEPTED = "accepted"                # 模型判定同一事件且序号有效
JUDGE_NEGATIVE = "negative"                # 模型明确判定“不是同一事件”
JUDGE_MODEL_UNAVAILABLE = "model_unavailable"  # 模型不可用（未配置）
JUDGE_MODEL_ERROR = "model_error"          # 模型调用异常
JUDGE_INVALID_OUTPUT = "invalid_output"    # 输出无效（非 JSON/结构错误/序号越界）


@dataclass
class JudgeOutcome:
    """一次同事件判断的详细结果。

    status 决定兜底策略：仅 JUDGE_NEGATIVE 表示模型给出了有效否定
    （禁止任何兜底）；其余非 accepted 状态表示模型没有给出有效语义判断，
    调用方才允许按既有阈值做确定性兜底。
    """

    status: str
    index: int | None = None


def judge_same_event_detailed(model_client, user_title: str, user_summary: str,
                              candidates: list[WebSearchResult]) -> JudgeOutcome:
    """让通用模型做一次结构化同事件判断，返回详细状态（judge_same_event
    的兼容包装只保留“接受序号或 None”语义）。

    - 输入用户标题/概述与最多 5 个真实候选（只展示序号+标题+摘要片段，
      绝不展示 URL，模型无法“改写”候选地址，程序也绝不接受模型返回的
      任何 URL）；
    - 输出必须为 JSON：{"index": 序号, "same_event": 布尔}；
    - 校验：same_event 为真且 index 为范围内的整数 → JUDGE_ACCEPTED；
      same_event 为假 → JUDGE_NEGATIVE（模型明确否定，禁止兜底）；
      模型不可用/调用异常/输出无效/序号越界 → 对应失败状态（允许兜底）。
    """
    if model_client is None or not candidates:
        return JudgeOutcome(JUDGE_MODEL_UNAVAILABLE)
    try:
        if not model_client.is_configured():
            return JudgeOutcome(JUDGE_MODEL_UNAVAILABLE)
    except Exception:  # noqa: BLE001
        return JudgeOutcome(JUDGE_MODEL_UNAVAILABLE)
    shown = candidates[:SEARCH_MAX_RESULTS]
    lines = []
    for i, cand in enumerate(shown):
        excerpt = (cand.text_for_tagging() or cand.title)[:120]
        lines.append(f"{i}. 标题：{cand.title[:100]}\n   片段：{excerpt}")
    prompt = (
        "判断搜索候选中哪一条与用户提交的新闻属于同一新闻事件。"
        "只允许返回 JSON 对象：{\"index\": 候选序号(整数), \"same_event\": 是否同一事件(布尔)}；"
        "没有同一事件的候选时 index 用 -1 且 same_event 用 false。"
        "禁止编造或改写任何 URL。\n\n"
        f"用户标题：{user_title[:150]}\n"
        f"用户概述：{(user_summary or '（无）')[:200]}\n\n"
        "候选列表：\n" + "\n".join(lines)
    )
    try:
        content = model_client.chat([{"role": "user", "content": prompt}],
                                    json_mode=True, max_tokens=120, temperature=0.0)
    except Exception:  # noqa: BLE001 - 模型失败走确定性兜底
        log.info("同事件判断模型调用失败（走确定性兜底）")
        return JudgeOutcome(JUDGE_MODEL_ERROR)
    try:
        payload = json.loads(content)
    except (UnicodeDecodeError, ValueError):
        return JudgeOutcome(JUDGE_INVALID_OUTPUT)
    if not isinstance(payload, dict):
        return JudgeOutcome(JUDGE_INVALID_OUTPUT)
    same = payload.get("same_event")
    if same is False:
        return JudgeOutcome(JUDGE_NEGATIVE)
    index = payload.get("index")
    if same is not True:
        return JudgeOutcome(JUDGE_INVALID_OUTPUT)
    if isinstance(index, bool) or not isinstance(index, int):
        return JudgeOutcome(JUDGE_INVALID_OUTPUT)
    if not 0 <= index < len(shown):
        return JudgeOutcome(JUDGE_INVALID_OUTPUT)
    return JudgeOutcome(JUDGE_ACCEPTED, index)


def judge_same_event(model_client, user_title: str, user_summary: str,
                     candidates: list[WebSearchResult]) -> int | None:
    """兼容包装：仅当模型判定同一事件且序号有效时返回候选序号，否则 None。

    其他一切情况（模型不可用、输出无效、范围外、same_event 为假）返回 None；
    需要区分“明确否定”与“无效输出”时请改用 judge_same_event_detailed()。
    """
    outcome = judge_same_event_detailed(model_client, user_title, user_summary,
                                        candidates)
    return outcome.index if outcome.status == JUDGE_ACCEPTED else None


def decide_candidate(user_title: str, user_summary: str,
                     results: list[WebSearchResult],
                     model_client=None) -> CandidateDecision:
    """候选确定性排序 + 必要的模型同事件判断 + 高置信兜底（指导 3.3）。

    顺序：
    1. 无候选 → 不接受；
    2. 最高分 >= 0.90（规范化标题相同或包含匹配）→ 直接接受（确定性）；
    3. 模型可用 → 结构化判断一次，返回有效序号且 same_event → 接受；
       模型明确判定“不是同一事件”→ 直接拒绝，禁止任何兜底；
    4. 模型不可用、调用异常或输出无效 → 兜底仅当 top >= 0.60 且领先第二名
       >= 0.10；
    5. 否则明确拒绝（联网已执行但无可靠匹配）：拒绝原因同时说明模型判断
       为何不可用/失败（或明确否定）与确定性兜底置信不足，供界面透传。
    """
    ranked = rank_candidates(user_title, results)
    if not ranked:
        return CandidateDecision(False, reason="搜索未返回任何有效候选")
    top_score, top = ranked[0]
    if top_score >= DIRECT_ACCEPT_SCORE:
        return CandidateDecision(True, top, top_score, "title_exact",
                                 "规范化标题相同或高置信包含匹配")
    model_rejected = False
    model_consulted = False  # 模型被实际调用但未给出有效接受（失败/无效输出）
    if model_client is not None:
        try:
            usable = model_client.is_configured()
        except Exception:  # noqa: BLE001
            usable = False
        if usable:
            model_consulted = True
            outcome = judge_same_event_detailed(model_client, user_title,
                                                user_summary,
                                                [cand for _s, cand in ranked])
            if outcome.status == JUDGE_ACCEPTED and outcome.index is not None:
                cand = [cand for _s, cand in ranked][outcome.index]
                score = title_similarity(user_title, cand.title)
                return CandidateDecision(True, cand, score, "model",
                                         "模型判断为同一新闻事件")
            if outcome.status == JUDGE_NEGATIVE:
                model_rejected = True
    if not model_rejected and top_score >= WEB_MATCH_MIN_SCORE:
        lead = top_score - (ranked[1][0] if len(ranked) > 1 else 0.0)
        if lead >= WEB_MATCH_MIN_LEAD:
            return CandidateDecision(
                True, top, top_score, "fallback",
                "模型不可用或输出无效，采用高置信确定性兜底")
    if model_rejected:
        # 模型给出了有效否定：禁止任何兜底，拒绝原因只归因于否定本身。
        reason = "模型判断非同一事件"
    elif model_consulted:
        reason = ("模型判断不可用/失败（调用异常或输出无效），"
                  "且确定性兜底置信不足（需 top>=0.60 且领先>=0.10）")
    else:
        reason = ("模型判断不可用（未配置），"
                  "且确定性兜底置信不足（需 top>=0.60 且领先>=0.10）")
    return CandidateDecision(False, top, top_score, "none", reason)
