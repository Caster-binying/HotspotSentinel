"""DeepSeek Flash 新闻速览概括服务（审核通过后的推送卡片内容生成）。

- 仅 Python 标准库；OpenAI 兼容端点 https://api.deepseek.com/chat/completions，
  默认模型 deepseek-flash，非流式、低温度、关闭思考（thinking disabled）、
  强制 JSON 输出（response_format json_object）、限制输出 token、必须超时。
- API key 优先显式传入（构造参数/属性）。use_env_key=True（默认，供直接
  实例化的独立使用场景/旧测试）时其次回退 DEEPSEEK_API_KEY 环境变量；
  use_env_key=False（接入应用统一模型配置的 UI 路径）时只读显式 key，
  绝不读取任何环境变量——全应用 AI 配置以 settings.model 为唯一来源，
  切换服务商后不得把旧 DeepSeek 环境密钥带到其他服务商。无 key 时不发起
  任何网络请求，直接抛 SummaryConfigError 由上层降级。
- 请求带 Authorization Bearer / Content-Type / User-Agent，响应大小有上限，
  网络错误与 500/502/503/504 有限重试（默认 1 次；无论来自真实 HTTPError
  还是注入响应的 status/getcode，语义一致）；401/403 及其他非 2xx 不盲目重试。
- 提示词要求只依据材料概括、多来源冲突不裁决、输出严格 JSON
  {"title","summary"}（简体中文短标题 + 一段概述）；模型输出仍经程序清洗、
  结构校验与长度硬截断，空字段/非 JSON/无法安全解析的 Markdown 包裹视为失败。
- 只把公开新闻材料（source_material）发给 DeepSeek；API key 绝不进入提示词、
  缓存 key、缓存文件或日志，也不发送历史库、个人设置或其他本地数据。
- 成功结果缓存在本机 data/summary_cache.json（key = 模型名 + source_material
  SHA-256）；只缓存成功结果，线程锁 + 原子写入 + FIFO 容量上限，坏 JSON 安全
  回退空缓存。
- summarize_alert 用 dataclasses.replace 返回展示副本（只改 title/summary/
  summary_status），原 Alert 不变；event_id/detail_url/translation_status 等
  全部保留；失败抛 SummaryError 由上层回退，绝不丢提醒。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

from .feed import clean_text
from .models import Alert

log = logging.getLogger("news_sentinel.summarization")

DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = "deepseek-flash"
DEEPSEEK_API_KEY_ENV = "DEEPSEEK_API_KEY"
SUMMARY_USER_AGENT = "HotspotSentinel/0.1 (local personal news ticker; summary client)"

DEFAULT_TIMEOUT_SECONDS = 15.0
_MAX_RESPONSE_BYTES = 256 * 1024
_MAX_CACHE_ENTRIES = 2000
_MAX_MATERIAL_CHARS = 8000       # 与 Pipeline._MATERIAL_MAX_CHARS 一致的发送硬上限
_MAX_OUTPUT_TOKENS = 500
_TEMPERATURE = 0.2

# 卡片标题/概述硬上限（与 ui.show_card 布局匹配）。
TITLE_MAX_CHARS = 42
SUMMARY_MAX_CHARS = 130

# summary_status（Alert 展示副本字段）。
SUMMARY_STATUS_GENERATED = "generated"
SUMMARY_STATUS_FALLBACK = "fallback"

# 卡片小标识。
SUMMARY_BADGE_GENERATED = "AI 概述"
SUMMARY_BADGE_NO_KEY = "原摘要·未配置 AI"
SUMMARY_BADGE_UNAVAILABLE = "原摘要·AI 不可用"

_RETRYABLE_HTTP_CODES = frozenset({500, 502, 503, 504})

_FENCE_RE = re.compile(r"^```(?:json)?\s*(\{.*\})\s*```\s*$", re.DOTALL)

_SYSTEM_PROMPT = (
    "你是本地新闻速览助手。只依据用户提供的公开报道材料概括一条新闻事件，"
    "供桌面推送卡片速读。\n"
    "规则：\n"
    "1. 只使用材料中出现的事实，不使用外部知识；不得新增材料中没有的人物、"
    "数字、原因或结论。\n"
    "2. 材料可能包含多篇报道甚至多种语言；只合并各报道共同支持的事实，"
    "报道之间有冲突时如实保留不确定性，不得擅自裁决。\n"
    "3. 用简体中文输出。\n"
    "4. 只输出一个 JSON 对象：{\"title\": \"...\", \"summary\": \"...\"}；"
    "不要 Markdown、代码块、额外字段或任何说明文字。\n"
    "5. title 是事实性短标题，建议 18—32 个汉字，硬上限 42 个字符。\n"
    "6. summary 是一段 70—110 个汉字的内容概述，硬上限 130 个字符；说清楚"
    "谁/什么主体、发生了什么、关键地点/时间/影响（仅材料提到时才写）。"
)


class SummaryError(Exception):
    """概括失败（网络/接口/解析等原因）；调用方应回退展示摘要，不得伪造。"""


class SummaryConfigError(SummaryError):
    """未配置 API key 等配置问题；不发起网络请求，直接由上层降级。"""


class _PermanentSummaryError(Exception):
    """不可重试错误（大小超限、非法端点等）。"""


class _HTTPStatusError(Exception):
    """注入响应返回的非 2xx 状态码；与真实 urllib 的 HTTPError 统一处理。

    真实 urlopen 对非 2xx 直接抛 HTTPError（自带 .code）；注入响应只有
    status/getcode，这里包装成同构异常，两条路径共用一套重试语义。
    """

    def __init__(self, code: int):
        super().__init__(f"HTTP {code}")
        self.code = code


def is_openable_news_url(url: str) -> bool:
    """“查看详情”链接白名单：仅 http/https 可打开（拒绝 file/javascript 等）。"""
    return isinstance(url, str) and url.strip().startswith(("http://", "https://"))


class SummaryCache:
    """成功概括结果持久缓存：key = 模型名 + 素材 SHA-256；线程锁 + 原子写入。

    值为 {"title": ..., "summary": ...} 的 JSON 文本；坏 JSON 安全回退空缓存，
    只缓存成功结果，条目数有上限（FIFO 淘汰最旧）。
    """

    def __init__(self, path: str | Path, max_entries: int = _MAX_CACHE_ENTRIES):
        self.path = Path(path)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._data: dict = self._load()

    def _load(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def make_key(model: str, source_material: str) -> str:
        digest = hashlib.sha256(source_material.encode("utf-8")).hexdigest()
        return f"{model}|{digest}"

    def get(self, key: str) -> dict | None:
        with self._lock:
            raw = self._data.get(key)
        if not isinstance(raw, str) or not raw:
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def put(self, key: str, title: str, summary: str) -> None:
        payload = json.dumps({"title": title, "summary": summary},
                             ensure_ascii=False)
        with self._lock:
            while len(self._data) >= self.max_entries and key not in self._data:
                oldest = next(iter(self._data))
                del self._data[oldest]
            self._data[key] = payload
            self._save_locked()

    def _save_locked(self) -> None:
        """原子写入：先写临时文件再 os.replace；写盘失败只降级为内存缓存。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("概括缓存写入失败（仅保留内存缓存）: %s", exc)


class DeepSeekFlashSummarizer:
    """调用 DeepSeek Flash 生成中文短标题 + 内容概述。

    opener/sleeper/clock 可注入，便于离线确定性测试（与 AlertTranslator/FeedFetcher
    约定一致）。失败抛 SummaryError（无 key 为 SummaryConfigError），由上层
    （UI 后台线程）回退为翻译/原文摘要，提醒绝不因此消失。
    """

    def __init__(self, cache_path: str | Path, api_key: str = "",
                 timeout: float = DEFAULT_TIMEOUT_SECONDS, max_retries: int = 1,
                 backoff_seconds: float = 1.0,
                 max_response_bytes: int = _MAX_RESPONSE_BYTES,
                 opener=None, sleeper=time.sleep, clock=time.time,
                 user_agent: str = SUMMARY_USER_AGENT, api_url: str = DEEPSEEK_API_URL,
                 model: str = DEEPSEEK_MODEL,
                 max_cache_entries: int = _MAX_CACHE_ENTRIES,
                 deepseek_extras: bool = True,
                 use_env_key: bool = True):
        self.api_key = api_key or ""
        # 接入统一模型配置的路径（SentinelApp）必须传 use_env_key=False：
        # key 只由 _rebuild_model_services 注入，不再独立回退环境变量。
        self.use_env_key = bool(use_env_key)
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.backoff_seconds = backoff_seconds
        self.max_response_bytes = max_response_bytes
        self._opener = opener or urllib.request.urlopen
        self._sleeper = sleeper
        self._clock = clock
        self.user_agent = user_agent
        self.api_url = api_url
        self.model = model
        # 仅 DeepSeek 预设携带其专用参数（thinking 开关）；其他 OpenAI 兼容
        # 服务不发送任何单一服务商专用字段（模型接入层屏蔽服务商差异）。
        self.deepseek_extras = bool(deepseek_extras)
        self.cache = SummaryCache(cache_path, max_entries=max_cache_entries)

    def set_api_key(self, key: str) -> None:
        """更新本机 key（设置页保存后调用）；空字符串表示未配置。"""
        self.api_key = (key or "").strip()

    def _effective_key(self) -> str:
        """显式 key 优先；use_env_key=True 时其次 DEEPSEEK_API_KEY 环境变量。

        use_env_key=False（统一配置路径）绝不读取任何环境变量，
        避免 UI 切换服务商后旧 DeepSeek 环境密钥泄漏到其他服务商。
        """
        explicit = (self.api_key or "").strip()
        if explicit:
            return explicit
        if not self.use_env_key:
            return ""
        return (os.environ.get(DEEPSEEK_API_KEY_ENV) or "").strip()

    def is_configured(self) -> bool:
        return bool(self._effective_key())

    # ---- 请求与解析 ----
    def generate(self, source_material: str) -> dict:
        """依据公开新闻素材生成 {"title", "summary"}；成功结果写入缓存。

        无 key 不发请求直接抛 SummaryConfigError；命中缓存不联网。
        """
        material = (source_material or "").strip()[:_MAX_MATERIAL_CHARS]
        if not material:
            raise SummaryError("无可概括的新闻素材")
        key = (self._effective_key() or "").strip()
        if not key:
            # 未配置密钥：绝不发送网络请求，由上层走降级。
            if self.use_env_key:
                raise SummaryConfigError(
                    f"未配置 DeepSeek API key（设置页或环境变量 {DEEPSEEK_API_KEY_ENV}）")
            raise SummaryConfigError("未配置模型 API key（请在设置页统一配置 AI 服务）")
        cache_key = SummaryCache.make_key(self.model, material)
        cached = self.cache.get(cache_key)
        if cached is not None and self._valid_pair(cached):
            return {"title": cached["title"], "summary": cached["summary"]}
        content = self._request_completion(material, key)
        result = self._parse_model_output(content)
        self.cache.put(cache_key, result["title"], result["summary"])
        return result

    def _request_completion(self, material: str, key: str) -> str:
        if not self.api_url.startswith(("http://", "https://")):
            raise SummaryConfigError("仅允许 http/https 概括端点")
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user",
                 "content": "请根据以下公开报道材料概括该事件：\n\n" + material},
            ],
            "temperature": _TEMPERATURE,
            "stream": False,
            "max_tokens": _MAX_OUTPUT_TOKENS,
            # 官方 response_format json_object 保证 JSON 输出；
            # 系统提示已要求只输出 JSON，二者兼容。
            "response_format": {"type": "json_object"},
        }
        if self.deepseek_extras:
            # deepseek-flash 默认开启思考；卡片场景只需要快速非思考短概述。
            # 该字段为 DeepSeek 专用，其他兼容服务不发送。
            body["thinking"] = {"type": "disabled"}
        request = urllib.request.Request(
            self.api_url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": self.user_agent,
            },
            method="POST",
        )
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with self._opener(request, timeout=self.timeout) as resp:
                    code = self._status_code(resp)
                    if code is not None and not 200 <= code < 300:
                        raise _HTTPStatusError(code)
                    data = resp.read(self.max_response_bytes + 1)
                if len(data) > self.max_response_bytes:
                    raise _PermanentSummaryError(
                        f"响应超过大小上限 {self.max_response_bytes} 字节")
                return self._extract_content(data)
            except _PermanentSummaryError as exc:
                raise SummaryError(str(exc)) from exc
            except (_HTTPStatusError, urllib.error.HTTPError) as exc:
                # 真实 urllib 下非 2xx 抛 HTTPError，注入响应走 _HTTPStatusError；
                # 两条路径语义一致：500/502/503/504 有限重试，其余非 2xx
                # （401/403 及其他 4xx 等）不盲目重试。同一 request 复用，
                # 请求体与 Authorization 不变。
                if exc.code in _RETRYABLE_HTTP_CODES:
                    last_exc = exc
                else:
                    raise SummaryError(f"HTTP {exc.code}") from exc
            except (urllib.error.URLError, socket.timeout, TimeoutError,
                    OSError, ValueError) as exc:
                last_exc = exc
            if attempt < self.max_retries:
                self._sleeper(self.backoff_seconds)
        raise SummaryError(f"重试 {self.max_retries} 次后仍失败: {last_exc}")

    @staticmethod
    def _status_code(resp) -> int | None:
        """读取注入响应的状态码；缺失时交给上层 JSON 校验兜底。"""
        status = getattr(resp, "status", None)
        if isinstance(status, int):
            return status
        getcode = getattr(resp, "getcode", None)
        if callable(getcode):
            try:
                code = getcode()
            except Exception:  # noqa: BLE001 - 注入实现异常按未知状态处理
                return None
            return code if isinstance(code, int) else None
        return None

    def _extract_content(self, data: bytes) -> str:
        """从 chat/completions 响应中取 choices[0].message.content。"""
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise SummaryError(f"JSON 解析失败: {exc}") from exc
        if not isinstance(payload, dict):
            raise SummaryError("接口响应结构异常：顶层不是 JSON 对象")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise SummaryError("接口响应结构异常：缺少 choices")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise SummaryError("模型输出内容为空")
        return content

    @classmethod
    def _parse_model_output(cls, content: str) -> dict:
        """程序清洗模型输出：剥可安全识别的代码块包裹，校验结构与字段，硬截断。"""
        text = (content or "").strip()
        obj = None
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                obj = parsed
        except ValueError:
            mobj = _FENCE_RE.match(text)  # 仅剥“整体恰为一个 JSON 对象”的代码块
            if mobj:
                try:
                    parsed = json.loads(mobj.group(1))
                    if isinstance(parsed, dict):
                        obj = parsed
                except ValueError:
                    obj = None
        if obj is None:
            raise SummaryError("模型输出不是可解析的 JSON 对象")
        title = clean_text(str(obj.get("title") or ""))
        summary = clean_text(str(obj.get("summary") or ""))
        if not title or not summary:
            raise SummaryError("模型输出字段为空")
        if not cls._valid_pair({"title": title, "summary": summary}):
            raise SummaryError("模型输出字段类型异常")
        return {"title": title[:TITLE_MAX_CHARS], "summary": summary[:SUMMARY_MAX_CHARS]}

    @staticmethod
    def _valid_pair(value: dict) -> bool:
        return (isinstance(value, dict)
                and isinstance(value.get("title"), str) and bool(value["title"].strip())
                and isinstance(value.get("summary"), str) and bool(value["summary"].strip()))

    # ---- 整条提醒 ----
    def summarize_alert(self, alert: Alert) -> Alert:
        """返回 AI 概括后的展示副本；原 Alert 不变，其余字段全部保留。

        使用 alert.source_material 作为概括材料；失败抛 SummaryError，
        由上层（后台线程）回退为翻译/原文摘要并置 summary_status="fallback"。
        """
        material = (getattr(alert, "source_material", "") or "").strip()
        result = self.generate(material)
        return replace(alert,
                       title=result["title"],
                       summary=result["summary"],
                       summary_status=SUMMARY_STATUS_GENERATED)
