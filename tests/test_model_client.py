"""通用模型接入层测试：请求格式（仅 DeepSeek 预设关闭思考，其他服务商
无专用参数）、key 解析顺序、模型列表 / 对话探测、无配置降级、重试策略、
响应大小上限与空输出 finish_reason 可诊断性。

全部离线（fake opener 注入），不访问网络；API key 只用虚构占位值。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from news_sentinel.model_client import (MODEL_API_KEY_ENV, MODEL_PRESETS,
                                        ModelClient, ModelConfig, ModelConfigError,
                                        ModelError, ModelHTTPError)


class _FakeResp:
    def __init__(self, payload: bytes, status: int = 200):
        self._payload = payload
        self._status = status

    def read(self, n=-1):
        return self._payload if n < 0 else self._payload[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def getcode(self):
        return self._status


def chat_body(content: str, status: int = 200) -> bytes:
    payload = {"choices": [{"index": 0, "message": {"role": "assistant", "content": content}}]}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def make_client(config: ModelConfig, payloads: list | None = None,
                seen: list | None = None, max_retries: int = 1):
    """payloads 元素可以是 bytes（HTTP 200）或 (bytes, status) 元组。"""
    payloads = payloads or [chat_body("正常")]
    calls = {"n": 0}

    def opener(request, timeout=None):
        if seen is not None:
            seen.append(request)
        idx = min(calls["n"], len(payloads) - 1)
        calls["n"] += 1
        item = payloads[idx]
        payload, status = item if isinstance(item, tuple) else (item, 200)
        return _FakeResp(payload, status=status)

    return ModelClient(config, opener=opener, sleeper=lambda _s: None,
                       max_retries=max_retries)


class ModelConfigTests(unittest.TestCase):
    def test_deepseek_preset_urls(self):
        cfg = ModelConfig(provider="deepseek").resolved()
        self.assertEqual(cfg.chat_url(), "https://api.deepseek.com/chat/completions")
        self.assertEqual(cfg.models_url(), "https://api.deepseek.com/models")
        self.assertEqual(cfg.model, MODEL_PRESETS["deepseek"]["model"])

    def test_custom_requires_base_url(self):
        cfg = ModelConfig(provider="custom").resolved()
        with self.assertRaises(ModelConfigError):
            cfg.chat_url()
        self.assertFalse(cfg.is_configured())

    def test_unknown_provider_falls_back(self):
        cfg = ModelConfig(provider="nope").resolved()
        self.assertEqual(cfg.chat_url(), "https://api.deepseek.com/chat/completions")

    def test_rejects_non_http_base_url(self):
        cfg = ModelConfig(provider="custom", base_url="file:///x").resolved()
        with self.assertRaises(ModelConfigError):
            cfg.chat_url()


class KeyResolutionTests(unittest.TestCase):
    def test_generic_env_beats_preset_env_and_saved(self):
        cfg = ModelConfig(provider="deepseek", api_key="saved-key")
        with mock.patch.dict(os.environ, {MODEL_API_KEY_ENV: "generic",
                                          "DEEPSEEK_API_KEY": "preset"}):
            self.assertEqual(cfg.effective_key(), "generic")
        with mock.patch.dict(os.environ, {MODEL_API_KEY_ENV: "",
                                          "DEEPSEEK_API_KEY": "preset"}):
            self.assertEqual(cfg.effective_key(), "preset")
        with mock.patch.dict(os.environ, {MODEL_API_KEY_ENV: "",
                                          "DEEPSEEK_API_KEY": ""}):
            self.assertEqual(cfg.effective_key(), "saved-key")

    def test_openai_preset_env(self):
        cfg = ModelConfig(provider="openai")
        with mock.patch.dict(os.environ, {MODEL_API_KEY_ENV: "", "OPENAI_API_KEY": "oa"}):
            self.assertEqual(cfg.effective_key(), "oa")

    def test_is_configured_needs_key(self):
        cfg = ModelConfig(provider="deepseek", api_key="")
        with mock.patch.dict(os.environ, {MODEL_API_KEY_ENV: "", "DEEPSEEK_API_KEY": ""}):
            client = ModelClient(cfg)
            self.assertFalse(client.is_configured())
        with mock.patch.dict(os.environ, {MODEL_API_KEY_ENV: "env-key"}):
            self.assertTrue(ModelClient(cfg).is_configured())


class ChatTests(unittest.TestCase):
    def test_deepseek_request_disables_thinking(self):
        seen: list = []
        client = make_client(ModelConfig(provider="deepseek", api_key="k"), seen=seen)
        out = client.chat([{"role": "user", "content": "hi"}], json_mode=True,
                          max_tokens=123, temperature=0.1)
        self.assertEqual(out, "正常")
        request = seen[0]
        self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer k")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["model"], MODEL_PRESETS["deepseek"]["model"])
        self.assertEqual(body["messages"], [{"role": "user", "content": "hi"}])
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertFalse(body["stream"])
        self.assertEqual(body["max_tokens"], 123)
        self.assertEqual(body["thinking"], {"type": "disabled"},
                         "DeepSeek 预设必须为短结构化任务显式关闭思考")

    def test_openai_request_has_no_vendor_params(self):
        seen: list = []
        client = make_client(ModelConfig(provider="openai",
                                         base_url="https://api.openai.com/v1",
                                         model="gpt-4o-mini", api_key="k"),
                             seen=seen)
        client.chat([{"role": "user", "content": "hi"}], json_mode=True)
        body = json.loads(seen[0].data.decode("utf-8"))
        self.assertEqual(body["model"], "gpt-4o-mini")
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertNotIn("thinking", body,
                         "OpenAI 请求体不得携带 DeepSeek 专用 thinking 参数")

    def test_custom_request_has_no_vendor_params(self):
        seen: list = []
        client = make_client(ModelConfig(provider="custom",
                                         base_url="https://llm.example.com/v1",
                                         model="m1", api_key="k"),
                             seen=seen)
        client.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(seen[0].full_url, "https://llm.example.com/v1/chat/completions")
        body = json.loads(seen[0].data.decode("utf-8"))
        self.assertNotIn("thinking", body, "custom 服务请求体必须保持通用参数")
        self.assertNotIn("response_format", body)

    def test_no_json_mode_omits_response_format(self):
        seen: list = []
        client = make_client(ModelConfig(provider="deepseek", api_key="k"), seen=seen)
        client.chat([{"role": "user", "content": "hi"}])
        body = json.loads(seen[0].data.decode("utf-8"))
        self.assertNotIn("response_format", body)

    def test_unconfigured_never_sends_request(self):
        seen: list = []
        client = make_client(ModelConfig(provider="custom"), seen=seen)
        with self.assertRaises(ModelConfigError):
            client.chat([{"role": "user", "content": "hi"}])
        with self.assertRaises(ModelConfigError):
            client.list_models()
        self.assertEqual(seen, [], "未配置绝不能发起网络请求")

    def test_http_401_no_retry(self):
        seen: list = []
        payload = json.dumps({"error": {"message": "bad key"}}).encode("utf-8")
        client = make_client(ModelConfig(provider="deepseek", api_key="bad"),
                             payloads=[(payload, 401)], seen=seen)
        with self.assertRaises(ModelError) as ctx:
            client.chat([{"role": "user", "content": "hi"}])
        self.assertIn("401", str(ctx.exception))
        self.assertEqual(len(seen), 1, "401 不盲目重试")

    def test_http_503_retries_then_succeeds(self):
        seen: list = []
        bad = json.dumps({"error": {}}).encode("utf-8")
        client = make_client(ModelConfig(provider="deepseek", api_key="k"),
                             payloads=[(bad, 503), chat_body("恢复了")], seen=seen)
        out = client.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(out, "恢复了")
        self.assertEqual(len(seen), 2)

    def test_response_size_cap(self):
        big = b"x" * (300 * 1024)
        client = make_client(ModelConfig(provider="deepseek", api_key="k"),
                             payloads=[big])
        with self.assertRaises(ModelError):
            client.chat([{"role": "user", "content": "hi"}])

    def test_empty_content_is_error(self):
        client = make_client(ModelConfig(provider="deepseek", api_key="k"),
                             payloads=[json.dumps({"choices": [{"message": {"content": ""}}]}).encode()])
        with self.assertRaises(ModelError):
            client.chat([{"role": "user", "content": "hi"}])


class ResponseFormatFallbackTests(unittest.TestCase):
    """json_mode 首次 400/422 自动移除 response_format 降级重试一次。"""

    def _run_fallback(self, status: int) -> tuple[str, list]:
        seen: list = []
        bad = json.dumps({"error": {"message": "response_format is not supported"}}).encode("utf-8")
        client = make_client(ModelConfig(provider="deepseek", api_key="k"),
                             payloads=[(bad, status), chat_body('{"ok": true}')],
                             seen=seen, max_retries=0)
        out = client.chat([{"role": "user", "content": "hi"}], json_mode=True)
        return out, seen

    def test_http_400_downgrades_once(self):
        out, seen = self._run_fallback(400)
        self.assertEqual(out, '{"ok": true}')
        self.assertEqual(len(seen), 2, "恰好一次降级重试（共两个请求）")
        first_body = json.loads(seen[0].data.decode("utf-8"))
        second_body = json.loads(seen[1].data.decode("utf-8"))
        self.assertEqual(first_body["response_format"], {"type": "json_object"},
                         "第一个请求携带 response_format")
        self.assertNotIn("response_format", second_body, "降级请求移除 response_format")
        self.assertEqual(first_body["model"], second_body["model"])
        self.assertEqual(first_body["messages"], second_body["messages"],
                         "降级重试使用相同 model/messages/参数")
        self.assertEqual(first_body["max_tokens"], second_body["max_tokens"])

    def test_http_422_downgrades_once(self):
        out, seen = self._run_fallback(422)
        self.assertEqual(out, '{"ok": true}')
        self.assertEqual(len(seen), 2)
        self.assertNotIn("response_format", json.loads(seen[1].data.decode("utf-8")))

    def test_fallback_inherits_deepseek_thinking_disabled(self):
        """json_mode 400/422 降级请求继承 thinking 设置，仅移除 response_format。"""
        seen: list = []
        bad = json.dumps({"error": {"message": "response_format is not supported"}}).encode("utf-8")
        client = make_client(ModelConfig(provider="deepseek", api_key="k"),
                             payloads=[(bad, 422), chat_body('{"ok": true}')],
                             seen=seen, max_retries=0)
        client.chat([{"role": "user", "content": "hi"}], json_mode=True)
        first_body = json.loads(seen[0].data.decode("utf-8"))
        second_body = json.loads(seen[1].data.decode("utf-8"))
        self.assertEqual(first_body["thinking"], {"type": "disabled"})
        self.assertEqual(second_body["thinking"], {"type": "disabled"},
                         "降级请求必须继承 DeepSeek thinking 设置")
        self.assertNotIn("response_format", second_body)

    def test_second_failure_raises_normally(self):
        seen: list = []
        bad = json.dumps({"error": {}}).encode("utf-8")
        client = make_client(ModelConfig(provider="deepseek", api_key="k"),
                             payloads=[(bad, 400), (bad, 400)], seen=seen, max_retries=0)
        with self.assertRaises(ModelHTTPError) as ctx:
            client.chat([{"role": "user", "content": "hi"}], json_mode=True)
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(len(seen), 2, "仅降级一次，第二次失败正常抛错")

    def test_json_mode_401_not_downgraded(self):
        seen: list = []
        bad = json.dumps({"error": {"message": "bad key"}}).encode("utf-8")
        client = make_client(ModelConfig(provider="deepseek", api_key="bad"),
                             payloads=[(bad, 401)], seen=seen, max_retries=0)
        with self.assertRaises(ModelHTTPError) as ctx:
            client.chat([{"role": "user", "content": "hi"}], json_mode=True)
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(len(seen), 1, "401/403 不降级")
        self.assertIsInstance(ctx.exception, ModelError, "ModelHTTPError 兼容 ModelError")

    def test_non_json_mode_400_no_extra_retry(self):
        seen: list = []
        bad = json.dumps({"error": {}}).encode("utf-8")
        client = make_client(ModelConfig(provider="deepseek", api_key="k"),
                             payloads=[(bad, 400)], seen=seen, max_retries=0)
        with self.assertRaises(ModelHTTPError):
            client.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(len(seen), 1, "json_mode=False 的 400 不额外重试")


class EmptyContentReasonTests(unittest.TestCase):
    """空输出可诊断：错误信息包含 finish_reason（修复 2），不含敏感内容。"""

    def _client_with_payload(self, payload: dict) -> ModelClient:
        return make_client(ModelConfig(provider="deepseek", api_key="secret-key"),
                           payloads=[json.dumps(payload).encode("utf-8")])

    def test_empty_content_with_length_reason_is_readable(self):
        payload = {"choices": [{"message": {"content": ""},
                                "finish_reason": "length"}]}
        client = self._client_with_payload(payload)
        with self.assertRaises(ModelError) as ctx:
            client.chat([{"role": "user", "content": "hi"}])
        msg = str(ctx.exception)
        self.assertIn("length", msg)
        self.assertIn("输出长度", msg,
                      "finish_reason=length 必须给出“输出长度耗尽/可能未留下正文”的可读提示")
        self.assertNotIn("secret-key", msg, "错误信息绝不能包含 API key")

    def test_empty_content_with_other_finish_reason_reports_value(self):
        payload = {"choices": [{"message": {"content": "  "},
                                "finish_reason": "content_filter"}]}
        client = self._client_with_payload(payload)
        with self.assertRaises(ModelError) as ctx:
            client.chat([{"role": "user", "content": "hi"}])
        self.assertIn("content_filter", str(ctx.exception))

    def test_empty_content_without_finish_reason_keeps_message(self):
        payload = {"choices": [{"message": {"content": ""}}]}
        client = self._client_with_payload(payload)
        with self.assertRaises(ModelError) as ctx:
            client.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(str(ctx.exception), "模型输出内容为空")

    def test_nonempty_content_unaffected_by_finish_reason(self):
        payload = {"choices": [{"message": {"content": "正常"},
                                "finish_reason": "stop"}]}
        client = self._client_with_payload(payload)
        self.assertEqual(client.chat([{"role": "user", "content": "hi"}]), "正常")


class DetectionTests(unittest.TestCase):
    def test_list_models_parses_ids(self):
        seen: list = []
        payload = json.dumps({"data": [{"id": "m-a"}, {"id": "m-b"}, {"id": ""}]}).encode()
        client = make_client(ModelConfig(provider="deepseek", api_key="k"),
                             payloads=[payload], seen=seen)
        ids = client.list_models()
        self.assertEqual(ids, ["m-a", "m-b"])
        self.assertTrue(seen[0].full_url.endswith("/models"))
        self.assertEqual(seen[0].get_header("Authorization"), "Bearer k")

    def test_ping_returns_short_reply(self):
        client = make_client(ModelConfig(provider="deepseek", api_key="k"),
                             payloads=[chat_body("正常")])
        self.assertEqual(client.ping(), "正常")


if __name__ == "__main__":
    unittest.main()
