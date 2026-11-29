"""通用模型接入层：统一 OpenAI 兼容 chat/completions 服务的调用方式。

设计原则（与个性化改造指导文档一致）：
- DeepSeek 只是默认预设之一，不是产品数据格式或推荐逻辑的一部分；
  用户可更换任何 OpenAI 兼容服务，标签、偏好与历史数据不受影响。
- 请求体默认只使用通用参数（model/messages/temperature/stream/max_tokens，
  以及可选的 response_format json_object）。唯一例外：DeepSeek 预设为短
  结构化任务显式关闭思考（thinking={"type": "disabled"}）——deepseek-flash
  默认开启思考，很小的 max_tokens 会被思考耗尽导致 message.content 为空；
  其他服务商（含 custom）请求体不含任何服务商专用字段，业务模块因此
  不依赖服务商差异。
- json_mode 请求首次收到 HTTP 400/422 时，视为服务不支持 response_format：
  自动移除该参数并降级重试一次（仅一次；401/403 等其他状态不降级）；
  降级请求继承其余全部参数（含 DeepSeek 的 thinking 设置）。
- API key 解析顺序：环境变量 SENTINEL_MODEL_API_KEY（通用覆盖）→
  服务商预设环境变量（DeepSeek 预设为 DEEPSEEK_API_KEY，OpenAI 预设为
  OPENAI_API_KEY）→ 本机保存值；key 绝不写入日志。
- 网络错误与 500/502/503/504 有限重试（默认 1 次）；401/403 及其他非 2xx
  不盲目重试。opener/sleeper/clock 可注入，便于离线确定性测试。
- list_models()/ping() 提供设置页“模型检测与选择”能力；检测失败只返回
  错误信息，不改任何配置。
"""
from __future__ import annotations

import json
import logging
import os
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

log = logging.getLogger("news_sentinel.model_client")

# 通用 key 覆盖环境变量：设置后优先于预设环境变量与本机保存值。
MODEL_API_KEY_ENV = "SENTINEL_MODEL_API_KEY"

MODEL_PRESETS: dict[str, dict] = {
    "deepseek": {
        "label": "DeepSeek（默认预设）",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
        "key_env": "DEEPSEEK_API_KEY",
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "key_env": "OPENAI_API_KEY",
    },
    "custom": {
        "label": "自定义 OpenAI 兼容服务",
        "base_url": "",
        "model": "",
        "key_env": "",
    },
}
DEFAULT_PROVIDER = "deepseek"

DEFAULT_TIMEOUT_SECONDS = 15.0
_MAX_RESPONSE_BYTES = 256 * 1024
_RETRYABLE_HTTP_CODES = frozenset({500, 502, 503, 504})


class ModelError(Exception):
    """模型调用失败（网络/接口/解析等原因）。"""


class ModelHTTPError(ModelError):
    """非 2xx HTTP 状态错误；保存 status 供调用方按状态码处理
    （如 json_mode 下 400/422 自动移除 response_format 降级重试）。
    作为 ModelError 子类，既有 except ModelError 兼容性不变。"""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = int(status)


class ModelConfigError(ModelError):
    """配置缺失或非法（如未填 base_url / key）；不应发起网络请求。"""


class _PermanentModelError(Exception):
    """不可重试错误（大小超限、非法端点等）。"""


class _HTTPStatusError(Exception):
    """非 2xx 状态码包装（与真实 urllib HTTPError 统一重试语义）。"""

    def __init__(self, code: int):
        super().__init__(f"HTTP {code}")
        self.code = code


@dataclass
class ModelConfig:
    """所选模型服务的本机配置；随 settings.json 保存，与偏好数据解耦。"""

    provider: str = DEFAULT_PROVIDER
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    timeout: float = DEFAULT_TIMEOUT_SECONDS

    def resolved(self) -> "ModelConfig":
        """按预设补全空缺字段；custom 预设要求显式 base_url。"""
        preset = MODEL_PRESETS.get(self.provider, MODEL_PRESETS[DEFAULT_PROVIDER])
        base = (self.base_url or "").strip() or preset["base_url"]
        model = (self.model or "").strip() or preset["model"]
        return ModelConfig(provider=self.provider, base_url=base, model=model,
                           api_key=(self.api_key or "").strip(), timeout=self.timeout)

    def is_configured(self) -> bool:
        cfg = self.resolved()
        return bool(cfg.base_url and cfg.model)

    def chat_url(self) -> str:
        base = (self.base_url or "").strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ModelConfigError("模型 base_url 必须是 http/https 地址")
        return base + "/chat/completions"

    def models_url(self) -> str:
        base = (self.base_url or "").strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ModelConfigError("模型 base_url 必须是 http/https 地址")
        return base + "/models"

    def effective_key(self) -> str:
        """环境变量优先的 key 解析：通用覆盖 → 预设环境变量 → 本机保存值。"""
        generic = (os.environ.get(MODEL_API_KEY_ENV) or "").strip()
        if generic:
            return generic
        preset = MODEL_PRESETS.get(self.provider) or {}
        preset_env = preset.get("key_env") or ""
        if preset_env:
            preset_key = (os.environ.get(preset_env) or "").strip()
            if preset_key:
                return preset_key
        return (self.api_key or "").strip()

    @classmethod
    def from_dict(cls, data) -> "ModelConfig":
        cfg = cls()
        if not isinstance(data, dict):
            return cfg
        provider = str(data.get("provider", DEFAULT_PROVIDER)).strip()
        cfg.provider = provider if provider in MODEL_PRESETS else DEFAULT_PROVIDER
        cfg.base_url = str(data.get("base_url", "") or "").strip()
        cfg.model = str(data.get("model", "") or "").strip()
        key = data.get("api_key", "")
        cfg.api_key = key.strip() if isinstance(key, str) else ""
        timeout = data.get("timeout")
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
            cfg.timeout = float(timeout)
        return cfg

    def to_dict(self) -> dict:
        return {"provider": self.provider, "base_url": self.base_url,
                "model": self.model, "api_key": self.api_key,
                "timeout": self.timeout}


class ModelClient:
    """OpenAI 兼容服务的统一客户端：chat / list_models / ping。

    json_mode=True 时请求 response_format json_object（OpenAI 兼容通用参数；
    不支持该参数的服务由上层把 json_mode 关掉或在解析侧兜底）。
    仅 DeepSeek 预设附加 thinking={"type": "disabled"}（短结构化任务关闭
    思考）；其他服务商请求体保持通用参数，不含服务商专用字段。
    """

    def __init__(self, config: ModelConfig,
                 timeout: float = DEFAULT_TIMEOUT_SECONDS, max_retries: int = 1,
                 backoff_seconds: float = 1.0,
                 max_response_bytes: int = _MAX_RESPONSE_BYTES,
                 opener=None, sleeper=time.sleep, clock=time.time):
        self.config = config
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.backoff_seconds = backoff_seconds
        self.max_response_bytes = max_response_bytes
        self._opener = opener or urllib.request.urlopen
        self._sleeper = sleeper
        self._clock = clock

    # ---- 配置 ----
    def update_config(self, config: ModelConfig) -> None:
        self.config = config

    def is_configured(self) -> bool:
        try:
            return self.config.resolved().is_configured() and bool(self.config.effective_key())
        except ModelError:
            return False

    # ---- 对话补全 ----
    def chat(self, messages: list[dict], *, json_mode: bool = False,
             max_tokens: int = 500, temperature: float = 0.2) -> str:
        """发送对话补全请求，返回 choices[0].message.content 文本。

        未配置 base_url/model/key 时抛 ModelConfigError，不发起网络请求。
        json_mode=True 首次收到 HTTP 400/422 时，视为该服务不支持
        response_format：用相同 model/messages/参数重建请求（移除
        response_format）再发送一次并解析第二次响应；仅降级一次，
        401/403 等其他状态不降级，json_mode=False 的 400 不额外重试，
        第二次失败正常抛错。
        """
        cfg = self.config.resolved()
        key = cfg.effective_key()
        if not (cfg.base_url and cfg.model):
            raise ModelConfigError("模型服务未配置：请在设置中选择服务商并填写模型")
        if not key:
            raise ModelConfigError("模型 API key 未配置")
        url = cfg.chat_url()  # 非法 base_url 在此抛 ModelConfigError
        body = {
            "model": cfg.model,
            "messages": list(messages),
            "temperature": temperature,
            "stream": False,
            "max_tokens": max(8, int(max_tokens)),
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if cfg.provider == "deepseek":
            # deepseek-flash 默认开启思考；本层承担的同事件判断/打标等任务
            # 输出预算很小（max_tokens<=300），思考会耗尽预算使 content 为空。
            # 仅 DeepSeek 预设关闭思考；json_mode 400/422 降级请求继承该设置，
            # 其他服务商（含 custom）请求体不含该字段。
            body["thinking"] = {"type": "disabled"}
        try:
            data = self._send(self._build_request(url, body, key))
        except ModelHTTPError as exc:
            if not (json_mode and exc.status in (400, 422)):
                raise
            log.info("服务返回 HTTP %d（疑似不支持 response_format），"
                     "移除该参数降级重试一次", exc.status)
            fallback_body = {k: v for k, v in body.items() if k != "response_format"}
            data = self._send(self._build_request(url, fallback_body, key))
        return self._extract_content(data)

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

    # ---- 检测 ----
    def list_models(self) -> list[str]:
        """GET /models 列出服务端可用模型 id；失败抛 ModelError。"""
        cfg = self.config.resolved()
        key = cfg.effective_key()
        if not (cfg.base_url and cfg.model or cfg.base_url):
            raise ModelConfigError("模型服务未配置 base_url")
        if not key:
            raise ModelConfigError("模型 API key 未配置")
        url = cfg.models_url()
        request = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {key}",
                          "User-Agent": "HotspotSentinel/0.2"}, method="GET")
        data = self._send(request)
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ModelError(f"模型列表 JSON 解析失败: {exc}") from exc
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise ModelError("模型列表响应结构异常")
        ids = []
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip():
                ids.append(item["id"].strip())
        return ids

    def ping(self) -> str:
        """最小对话探测（模型检测第二步）；返回模型回复短文本。"""
        return self.chat(
            [{"role": "user", "content": "请只回复两个字：正常"}],
            max_tokens=16, temperature=0.0)

    # ---- 传输与解析 ----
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
                    raise _PermanentModelError(
                        f"响应超过大小上限 {self.max_response_bytes} 字节")
                return data
            except _PermanentModelError as exc:
                raise ModelError(str(exc)) from exc
            except (_HTTPStatusError, urllib.error.HTTPError) as exc:
                # 与概括服务一致：500/502/503/504 有限重试，其余非 2xx 不重试
                # （抛 ModelHTTPError，供 json_mode 降级等按状态码处理）。
                if exc.code in _RETRYABLE_HTTP_CODES:
                    last_exc = exc
                else:
                    raise ModelHTTPError(exc.code) from exc
            except (urllib.error.URLError, socket.timeout, TimeoutError,
                    OSError, ValueError) as exc:
                last_exc = exc
            if attempt < self.max_retries:
                self._sleeper(self.backoff_seconds)
        raise ModelError(f"重试 {self.max_retries} 次后仍失败: {last_exc}")

    @staticmethod
    def _status_code(resp) -> int | None:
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

    @staticmethod
    def _extract_content(data: bytes) -> str:
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ModelError(f"JSON 解析失败: {exc}") from exc
        if not isinstance(payload, dict):
            raise ModelError("接口响应结构异常：顶层不是 JSON 对象")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ModelError("接口响应结构异常：缺少 choices")
        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            # 空输出必须可诊断：读取 finish_reason 判断是否输出长度耗尽
            # （思考占满预算时 content 为空但 finish_reason=length）。
            # 只暴露简短的 finish_reason 值，不回显完整响应或任何敏感内容。
            finish = first.get("finish_reason")
            finish = finish.strip()[:40] if isinstance(finish, str) else ""
            if finish == "length":
                raise ModelError(
                    "模型输出内容为空：输出长度（max_tokens）已耗尽，"
                    "可能未留下正文（finish_reason=length）")
            if finish:
                raise ModelError(f"模型输出内容为空（finish_reason={finish}）")
            raise ModelError("模型输出内容为空")
        return content
