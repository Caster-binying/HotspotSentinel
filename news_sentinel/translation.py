"""英文新闻翻译服务（MyMemory 公共入口）+ 成功译文持久缓存。

- 仅 Python 标准库；请求仅 http/https，必须超时、响应大小上限、有限重试
  （默认最多 1 次重试）；User-Agent 标识 HotspotSentinel。
- 校验 HTTP 状态 / JSON 结构 / responseStatus / responseData.translatedText；
  翻译警告、空译文、结构异常一律视为失败，绝不伪造译文。
- 已含中文（或为空）的文本不调用网络，保持原文；当前外语媒体为英文，
  langpair 固定 en|zh-CN。
- 只缓存成功译文（key = langpair + 原文 SHA-256）；坏 JSON 安全回退空缓存；
  原子写入；线程锁保护；条目数有上限（FIFO 淘汰最旧），避免无限增长。
- translate_alert 用 dataclasses.replace 返回展示副本，原 Alert 不变；
  原始事件、文章与历史数据库保持原文，不改写流水线事件标题。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path

from .feed import clean_text
from .models import Alert

log = logging.getLogger("news_sentinel.translation")

TRANSLATION_API_URL = "https://api.mymemory.translated.net/get"
LANGPAIR = "en|zh-CN"
USER_AGENT = "HotspotSentinel/0.1 (local personal news ticker; translation client)"

STATUS_TRANSLATED = "translated"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_NOT_NEEDED = "not_needed"

# 卡片/控制台小标识：仅 translated/partial/failed 需要展示。
TRANSLATION_STATUS_LABELS = {
    STATUS_TRANSLATED: "中文译文",
    STATUS_PARTIAL: "部分原文",
    STATUS_FAILED: "翻译不可用·原文",
}

_MAX_TEXT_CHARS = 450           # 服务单次请求上限（当前标题 90 / 摘要 180，不会触及）
_MAX_RESPONSE_BYTES = 256 * 1024
_MAX_CACHE_ENTRIES = 2000


class TranslationError(Exception):
    """翻译失败（含原因）；调用方应回退显示原文，不得伪造译文。"""


class _PermanentError(Exception):
    """不可重试错误（大小超限、非法 URL、HTTP 4xx/非 2xx 等）。"""


def contains_chinese(text: str) -> bool:
    """文本是否已含中文字符（含中文则不联网翻译）。"""
    if not text:
        return False
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


class TranslationCache:
    """成功译文持久缓存：key = langpair + 原文 SHA-256；线程锁 + 原子写入。"""

    def __init__(self, path: str | Path, max_entries: int = _MAX_CACHE_ENTRIES):
        self.path = Path(path)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._data: dict = self._load()

    def _load(self) -> dict:
        """坏 JSON / 顶层不是对象时安全回退空缓存，绝不让加载崩溃。"""
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def make_key(langpair: str, text: str) -> str:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return f"{langpair}|{digest}"

    def get(self, key: str) -> str | None:
        with self._lock:
            value = self._data.get(key)
        return value if isinstance(value, str) and value else None

    def put(self, key: str, value: str) -> None:
        with self._lock:
            while len(self._data) >= self.max_entries and key not in self._data:
                oldest = next(iter(self._data))
                del self._data[oldest]
            self._data[key] = value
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
            log.warning("翻译缓存写入失败（仅保留内存缓存）: %s", exc)


class AlertTranslator:
    """把英文 Alert 标题/摘要翻译为中文，返回展示副本（原 Alert 不变）。

    opener/sleeper/clock 可注入，便于离线确定性测试（与 FeedFetcher 约定一致；
    clock 当前未参与请求逻辑，仅保留注入点）。失败抛 TranslationError，
    由 translate_alert 逐字段捕获并回退原文。
    """

    def __init__(self, cache_path: str | Path, timeout: float = 8.0,
                 max_retries: int = 1, backoff_seconds: float = 1.0,
                 max_response_bytes: int = _MAX_RESPONSE_BYTES,
                 opener=None, sleeper=time.sleep, clock=time.time,
                 user_agent: str = USER_AGENT, api_url: str = TRANSLATION_API_URL,
                 langpair: str = LANGPAIR,
                 max_cache_entries: int = _MAX_CACHE_ENTRIES):
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.backoff_seconds = backoff_seconds
        self.max_response_bytes = max_response_bytes
        self._opener = opener or urllib.request.urlopen
        self._sleeper = sleeper
        self._clock = clock
        self.user_agent = user_agent
        self.api_url = api_url
        self.langpair = langpair
        self.cache = TranslationCache(cache_path, max_entries=max_cache_entries)

    # ---- 单条文本 ----
    @staticmethod
    def _needs_translation(text: str) -> bool:
        """非空且不含中文才需要联网翻译。"""
        return bool(text) and not contains_chinese(text)

    def translate_text(self, text: str) -> str:
        """翻译单条文本（命中缓存则不联网）；失败抛 TranslationError。

        空文本或已含中文的文本不联网，原样返回。
        """
        if not self._needs_translation(text):
            return text
        key = TranslationCache.make_key(self.langpair, text)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        translated = self._request_translation(text)
        self.cache.put(key, translated)
        return translated

    def _request_translation(self, text: str) -> str:
        if len(text) > _MAX_TEXT_CHARS:
            text = text[:_MAX_TEXT_CHARS]
        if not self.api_url.startswith(("http://", "https://")):
            raise TranslationError("仅允许 http/https 翻译入口")
        url = f"{self.api_url}?" + urllib.parse.urlencode(
            {"q": text, "langpair": self.langpair})
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                request = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
                with self._opener(request, timeout=self.timeout) as resp:
                    code = self._status_code(resp)
                    if code is not None and not 200 <= code < 300:
                        raise _PermanentError(f"HTTP {code}")
                    data = resp.read(self.max_response_bytes + 1)
                if len(data) > self.max_response_bytes:
                    raise _PermanentError(
                        f"响应超过大小上限 {self.max_response_bytes} 字节")
                return self._parse_response(data)
            except _PermanentError as exc:
                raise TranslationError(str(exc)) from exc
            except urllib.error.HTTPError as exc:
                # 真实 urllib 下非 2xx 都走这里（配额/限流常见），重试无意义。
                raise TranslationError(f"HTTP {exc.code}") from exc
            except (urllib.error.URLError, socket.timeout, TimeoutError,
                    OSError, ValueError) as exc:
                last_exc = exc
            if attempt < self.max_retries:
                self._sleeper(self.backoff_seconds)
        raise TranslationError(f"重试 {self.max_retries} 次后仍失败: {last_exc}")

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

    def _parse_response(self, data: bytes) -> str:
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise TranslationError(f"JSON 解析失败: {exc}") from exc
        if not isinstance(payload, dict):
            raise TranslationError("接口响应结构异常：顶层不是 JSON 对象")
        status = payload.get("responseStatus")
        if isinstance(status, str) and status.strip().lstrip("+").isdigit():
            status = int(status)
        if status != 200:
            detail = str(payload.get("responseDetails") or "")[:120]
            raise TranslationError(f"responseStatus={status!r} {detail}".strip())
        rdata = payload.get("responseData")
        if not isinstance(rdata, dict):
            raise TranslationError("接口响应结构异常：缺少 responseData 对象")
        translated = clean_text(str(rdata.get("translatedText") or ""))
        if not translated:
            raise TranslationError("译文为空")
        return translated

    # ---- 整条提醒 ----
    def translate_alert(self, alert: Alert) -> Alert:
        """返回可展示的翻译副本；原 Alert 不变，event_id 等全部字段保留。

        标题与摘要分别翻译；两者均为空/中文时不联网（not_needed）。
        任一字段失败回退该字段原文，全部失败为 failed，部分成功为 partial。
        """
        title = alert.title or ""
        summary = alert.summary or ""
        needed = [name for name, text in (("title", title), ("summary", summary))
                  if self._needs_translation(text)]
        if not needed:
            return replace(alert, translation_status=STATUS_NOT_NEEDED)
        out = {"title": title, "summary": summary}
        ok = 0
        for name in needed:
            try:
                out[name] = self.translate_text(title if name == "title" else summary)
                ok += 1
            except TranslationError as exc:
                log.info("字段 %s 翻译失败，保留原文：%s", name, exc)
        if ok == len(needed):
            status = STATUS_TRANSLATED
        elif ok == 0:
            status = STATUS_FAILED
        else:
            status = STATUS_PARTIAL
        return replace(alert, title=out["title"], summary=out["summary"],
                       translation_status=status)
