"""联网检索模块离线测试（指导第七部分第 1、2、3 项相关）：

- Search/Fetch 端点构造（/v1 去重）、请求体（count=5、need_content=true、
  查询 128 字符截断）、Bearer 认证；
- 响应严格解析：无效候选（缺标题/非 http URL/非 dict）丢弃；
- 无密钥/非 DeepSeek 零请求（available()=False 时绝不发请求）；
- 大小上限与有限重试：408/429/5xx 与网络错误重试一次，其余 4xx 不重试；
- Fetch 仅接受有主机、无用户名密码的 http/https URL；空内容不视为成功；
- 候选确定性排序与同事件判断：包含匹配直接接受、模型序号校验（越界/
  same_event=false 拒绝）、高置信确定性兜底、低置信拒绝。

全部网络由 fake opener / fake retriever 替代，绝不真实联网。
"""
from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from news_sentinel.model_client import ModelConfig
from news_sentinel.web_retrieval import (DIRECT_ACCEPT_SCORE, JUDGE_ACCEPTED,
                                         JUDGE_INVALID_OUTPUT, JUDGE_NEGATIVE,
                                         QUERY_MAX_CHARS, SEARCH_MAX_RESULTS,
                                         WEB_MATCH_MIN_LEAD, WEB_MATCH_MIN_SCORE,
                                         CandidateDecision, WebConfigError,
                                         WebFetchResult, WebRetrievalError,
                                         WebRetriever, WebSearchResult,
                                         decide_candidate, is_fetchable_url,
                                         judge_same_event,
                                         judge_same_event_detailed,
                                         rank_candidates)

ENV_CLEAN = {"SENTINEL_MODEL_API_KEY": "", "DEEPSEEK_API_KEY": ""}


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def read(self, n=-1):
        return self._payload if n < 0 else self._payload[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _deepseek_cfg(**overrides) -> ModelConfig:
    data = {"provider": "deepseek", "base_url": "https://api.example.com",
            "model": "deepseek-flash", "api_key": "test-key"}
    data.update(overrides)
    return ModelConfig(provider=data["provider"], base_url=data["base_url"],
                       model=data["model"], api_key=data["api_key"])


class EndpointAndBodyTests(unittest.TestCase):
    """Search/Fetch 端点与请求体契约。"""

    def test_search_url_avoids_duplicate_v1(self):
        with mock.patch.dict("os.environ", ENV_CLEAN):
            plain = WebRetriever(_deepseek_cfg(), opener=lambda r, timeout=None: _Resp(b"{}"))
            v1 = WebRetriever(_deepseek_cfg(base_url="https://api.example.com/v1/"),
                              opener=lambda r, timeout=None: _Resp(b"{}"))
            self.assertEqual(plain._tool_url("search"), "https://api.example.com/v1/tools/search")
            self.assertEqual(v1._tool_url("search"), "https://api.example.com/v1/tools/search")
            self.assertEqual(plain._tool_url("fetch"), "https://api.example.com/v1/tools/fetch")

    def test_default_deepseek_base_url_resolves_for_tool_urls(self):
        """默认 DeepSeek 预设（base_url 留空）与 available() 判定一致（缺陷 1）。"""
        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(ModelConfig(provider="deepseek", api_key="k"),
                                  opener=lambda r, timeout=None: _Resp(b"{}"))
            self.assertTrue(client.available(),
                            "默认 base_url 应按预设解析为可用")
            self.assertEqual(client._tool_url("search"),
                             "https://api.deepseek.com/v1/tools/search")
            self.assertEqual(client._tool_url("fetch"),
                             "https://api.deepseek.com/v1/tools/fetch")

    def test_default_base_url_search_goes_to_deepseek_endpoint(self):
        """默认 base_url 下 search 请求实际发往 DeepSeek 官方工具端点。"""
        seen = []

        def opener(request, timeout=None):
            seen.append(request)
            return _Resp(json.dumps({"results": []}).encode())

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(ModelConfig(provider="deepseek", api_key="k"),
                                  opener=opener, sleeper=lambda _s: None)
            client.search("标题")
        self.assertEqual(seen[0].full_url, "https://api.deepseek.com/v1/tools/search")

    def test_search_request_body_and_auth(self):
        seen = []

        def opener(request, timeout=None):
            seen.append(request)
            return _Resp(json.dumps({"results": []}).encode())

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(), opener=opener, sleeper=lambda _s: None)
            client.search("  量子突破新闻标题  ")
        self.assertEqual(len(seen), 1)
        req = seen[0]
        self.assertEqual(req.full_url, "https://api.example.com/v1/tools/search")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer test-key")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["query"], "量子突破新闻标题")
        self.assertEqual(body["count"], SEARCH_MAX_RESULTS)
        self.assertIs(body["need_content"], True)

    def test_query_truncated_to_128_unicode_chars(self):
        seen = []

        def opener(request, timeout=None):
            seen.append(request)
            return _Resp(json.dumps({"results": []}).encode())

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(), opener=opener, sleeper=lambda _s: None)
            client.search("量" * 300)
        body = json.loads(seen[0].data.decode("utf-8"))
        self.assertEqual(len(body["query"]), QUERY_MAX_CHARS)

    def test_fetch_body_contains_only_url(self):
        seen = []

        def opener(request, timeout=None):
            seen.append(request)
            return _Resp(json.dumps({"title": "T", "content": "正文"}).encode())

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(), opener=opener, sleeper=lambda _s: None)
            result = client.fetch("https://example.com/a/1")
        self.assertTrue(result.ok)
        self.assertEqual(result.title, "T")
        self.assertEqual(json.loads(seen[0].data.decode("utf-8")), {"url": "https://example.com/a/1"})

    def test_empty_query_rejected_without_request(self):
        seen = []

        def opener(request, timeout=None):
            seen.append(request)
            return _Resp(b"{}")

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(), opener=opener)
            with self.assertRaises(WebConfigError):
                client.search("   ")
        self.assertEqual(seen, [])


class CapabilityTests(unittest.TestCase):
    """无密钥/非 DeepSeek 时可用性为假且绝不发请求（指导第 2 项）。"""

    def test_no_key_zero_requests(self):
        seen = []

        def opener(request, timeout=None):
            seen.append(request)
            return _Resp(b"{}")

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(api_key=""), opener=opener,
                                  sleeper=lambda _s: None)
            self.assertFalse(client.available())
            self.assertIn("key", client.unavailable_reason())
            with self.assertRaises(WebConfigError):
                client.search("标题")
            with self.assertRaises(WebConfigError):
                client.fetch("https://x/1")
        self.assertEqual(seen, [], "无密钥不得发起任何网络请求")

    def test_non_deepseek_unavailable(self):
        seen = []

        def opener(request, timeout=None):
            seen.append(request)
            return _Resp(b"{}")

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(ModelConfig(provider="openai", api_key="k"),
                                  opener=opener, sleeper=lambda _s: None)
            self.assertFalse(client.available())
            self.assertIn("DeepSeek", client.unavailable_reason())
            with self.assertRaises(WebConfigError):
                client.search("标题")
        self.assertEqual(seen, [], "非 DeepSeek 不得假装联网")

    def test_public_search_fetch_enforce_non_deepseek_zero_requests(self):
        """直接调用公开 search/fetch：非 DeepSeek（即使有 key 和合法 base_url）
        也必须抛 WebConfigError 且零请求（缺陷 2）。"""
        seen = []

        def opener(request, timeout=None):
            seen.append(request)
            return _Resp(b"{}")

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(ModelConfig(provider="openai",
                                              base_url="https://api.openai.com/v1",
                                              api_key="k"),
                                  opener=opener, sleeper=lambda _s: None)
            with self.assertRaises(WebConfigError):
                client.search("标题")
            with self.assertRaises(WebConfigError):
                client.fetch("https://x/1")
        self.assertEqual(seen, [], "非 DeepSeek 直接调用公开方法也不得发请求")

    def test_public_search_fetch_enforce_missing_key_zero_requests(self):
        """直接调用公开 search/fetch：无密钥必须抛 WebConfigError 且零请求。"""
        seen = []

        def opener(request, timeout=None):
            seen.append(request)
            return _Resp(b"{}")

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(api_key=""), opener=opener,
                                  sleeper=lambda _s: None)
            with self.assertRaises(WebConfigError):
                client.search("标题")
            with self.assertRaises(WebConfigError):
                client.fetch("https://x/1")
        self.assertEqual(seen, [], "无密钥直接调用公开方法也不得发请求")

    def test_env_key_enables_capability(self):
        with mock.patch.dict("os.environ", {"DEEPSEEK_API_KEY": "env-key",
                                            "SENTINEL_MODEL_API_KEY": ""}):
            client = WebRetriever(_deepseek_cfg(api_key=""),
                                  opener=lambda r, timeout=None: _Resp(b"{}"))
            self.assertTrue(client.available())
            self.assertEqual(client.unavailable_reason(), "")


class ParsingTests(unittest.TestCase):
    """Search/Fetch 响应严格解析：无效项丢弃、空内容不视为成功。"""

    def test_search_drops_invalid_items(self):
        body = json.dumps({"results": [
            {"title": "有效", "url": "https://a.example.com/1", "snippet": "s",
             "summary": "sum", "content": "c", "site_name": "A",
             "date": "2026-01-15", "authority": 7},
            {"title": "无URL", "url": "   "},
            {"url": "https://b.example.com/2"},
            "not-a-dict",
            {"title": "非http", "url": "javascript:alert(1)"},
            {"title": "带用户名", "url": "https://user:pw@c.example.com/3"},
            None,
        ], "other": "ignored"}, ensure_ascii=False).encode("utf-8")

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(),
                                  opener=lambda r, timeout=None: _Resp(body),
                                  sleeper=lambda _s: None)
            results = client.search("q")
        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item.title, "有效")
        self.assertEqual(item.url, "https://a.example.com/1")
        self.assertEqual(item.site_name, "A")
        self.assertEqual(item.authority, 7)

    def test_search_structural_errors(self):
        with mock.patch.dict("os.environ", ENV_CLEAN):
            bad_json = WebRetriever(_deepseek_cfg(),
                                    opener=lambda r, timeout=None: _Resp(b"not-json"),
                                    sleeper=lambda _s: None)
            with self.assertRaises(WebRetrievalError):
                bad_json.search("q")
            bad_shape = WebRetriever(_deepseek_cfg(),
                                     opener=lambda r, timeout=None: _Resp(b'{"results": 3}'),
                                     sleeper=lambda _s: None)
            with self.assertRaises(WebRetrievalError):
                bad_shape.search("q")
            missing = WebRetriever(_deepseek_cfg(),
                                   opener=lambda r, timeout=None: _Resp(b'{"foo": []}'),
                                   sleeper=lambda _s: None)
            self.assertEqual(missing.search("q"), [])

    def test_search_results_truncated_to_max(self):
        """响应超过 SEARCH_MAX_RESULTS 条真实候选时必须截断（缺陷 5）。"""
        items = [{"title": f"结果{i}", "url": f"https://s{i}.example.com/{i}"}
                 for i in range(8)]
        body = json.dumps({"results": items}, ensure_ascii=False).encode("utf-8")
        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(),
                                  opener=lambda r, timeout=None: _Resp(body),
                                  sleeper=lambda _s: None)
            results = client.search("q")
        self.assertEqual(len(results), SEARCH_MAX_RESULTS,
                         "最多保留 SEARCH_MAX_RESULTS 条候选")
        self.assertEqual([r.url for r in results],
                         [f"https://s{i}.example.com/{i}"
                          for i in range(SEARCH_MAX_RESULTS)],
                         "必须按响应顺序保留前 SEARCH_MAX_RESULTS 条")

    def test_fetch_empty_content_not_success(self):
        cases = [b'{"title": "t", "content": ""}',
                 b'{"title": "t"}',
                 b'{"content": "   "}',
                 b"not-json"]
        for payload in cases:
            with mock.patch.dict("os.environ", ENV_CLEAN):
                client = WebRetriever(_deepseek_cfg(),
                                      opener=lambda r, timeout=None, p=payload: _Resp(p),
                                      sleeper=lambda _s: None)
                result = client.fetch("https://x/1")
            self.assertFalse(result.ok, f"空内容/坏响应不得成功: {payload!r}")

    def test_fetch_rejects_non_http_and_userinfo_urls(self):
        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(),
                                  opener=lambda r, t=None: self.fail("不应发请求"),
                                  sleeper=lambda _s: None)
            for bad in ("ftp://x/1", "https://user:pw@x.com/1", "file:///c:/x",
                        "javascript:alert(1)", "", "https://"):
                with self.subTest(url=bad):
                    result = client.fetch(bad)
                    self.assertFalse(result.ok)
                    self.assertTrue(result.error, "URL 校验失败应给出可读原因")

    def test_is_fetchable_url_rules(self):
        self.assertTrue(is_fetchable_url("https://example.com/a"))
        self.assertTrue(is_fetchable_url("http://example.com:8080/a"))
        self.assertFalse(is_fetchable_url("https://user@example.com/a"))
        self.assertFalse(is_fetchable_url("https://u:p@example.com/a"))
        self.assertFalse(is_fetchable_url("ftp://example.com"))
        self.assertFalse(is_fetchable_url(""))
        self.assertFalse(is_fetchable_url("https://"))


class RetryAndSizeCapTests(unittest.TestCase):
    """超时/大小上限/有限重试（指导第 1 项）。"""

    def test_retryable_status_retries_once(self):
        attempts = []

        def opener(request, timeout=None):
            attempts.append(1)
            if len(attempts) == 1:
                raise urllib.error.HTTPError(request.full_url, 503, "boom", None, None)
            return _Resp(json.dumps({"results": []}).encode())

        sleeps = []
        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(), opener=opener, sleeper=sleeps.append)
            client.search("q")
        self.assertEqual(len(attempts), 2, "503 应重试一次（共 2 次尝试）")
        self.assertEqual(sleeps, [client.backoff_seconds])

    def test_non_retryable_4xx_no_retry(self):
        for code in (400, 401, 403, 404, 422):
            attempts = []

            def opener(request, timeout=None, code=code):
                attempts.append(1)
                raise urllib.error.HTTPError(request.full_url, code, "no", None, None)

            with mock.patch.dict("os.environ", ENV_CLEAN):
                client = WebRetriever(_deepseek_cfg(), opener=opener,
                                      sleeper=lambda _s: None)
                with self.assertRaises(WebRetrievalError):
                    client.search("q")
            self.assertEqual(len(attempts), 1, f"HTTP {code} 不得重试")

    def test_408_and_429_are_retryable(self):
        for code in (408, 429):
            attempts = []

            def opener(request, timeout=None, code=code):
                attempts.append(1)
                raise urllib.error.HTTPError(request.full_url, code, "slow", None, None)

            with mock.patch.dict("os.environ", ENV_CLEAN):
                client = WebRetriever(_deepseek_cfg(), opener=opener,
                                      sleeper=lambda _s: None)
                with self.assertRaises(WebRetrievalError):
                    client.search("q")
            self.assertEqual(len(attempts), 2, f"HTTP {code} 应重试一次")

    def test_network_error_retried_once_then_raises(self):
        attempts = []

        def opener(request, timeout=None):
            attempts.append(1)
            raise TimeoutError("simulated timeout")

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(), opener=opener,
                                  sleeper=lambda _s: None)
            with self.assertRaises(WebRetrievalError):
                client.search("q")
        self.assertEqual(len(attempts), 2)

    def test_size_cap_single_attempt_no_retry(self):
        big = json.dumps({"results": [{"title": "t", "url": "https://a/1",
                                       "content": "x" * 500_000}]}).encode()
        attempts = []

        def opener(request, timeout=None):
            attempts.append(1)
            return _Resp(big)

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(), max_response_bytes=100_000,
                                  opener=opener, sleeper=lambda _s: None)
            with self.assertRaises(WebRetrievalError):
                client.search("q")
        self.assertEqual(len(attempts), 1, "大小超限应一次性失败、不重试")

    def test_timeout_passed_to_opener(self):
        seen = []

        def opener(request, timeout=None):
            seen.append(timeout)
            return _Resp(json.dumps({"results": []}).encode())

        with mock.patch.dict("os.environ", ENV_CLEAN):
            client = WebRetriever(_deepseek_cfg(), timeout=3.25,
                                  opener=opener, sleeper=lambda _s: None)
            client.search("q")
        self.assertEqual(seen, [3.25])


class CandidateDecisionTests(unittest.TestCase):
    """候选确定性排序与同事件判断（指导 3.3）。"""

    def setUp(self):
        # 相似度带（确定性）：A=0.90（包含）、B≈0.39、C≈0.44、E=0
        self.exact = [WebSearchResult(title="Quantum breakthrough announced today",
                                      url="https://a/1"),
                      WebSearchResult(title="Unrelated cooking recipe", url="https://b/2")]
        self.fuzzy = [WebSearchResult(title="Quantum breakthrough announced",
                                      url="https://c/1"),
                      WebSearchResult(title="Lab team reports quantum milestone update",
                                      url="https://d/2")]
        self.fuzzy_user_title = ("Researchers report quantum breakthrough "
                                 "in error correction")

    def test_constants(self):
        self.assertEqual(DIRECT_ACCEPT_SCORE, 0.90)
        self.assertEqual(WEB_MATCH_MIN_SCORE, 0.60)
        self.assertEqual(WEB_MATCH_MIN_LEAD, 0.10)
        self.assertEqual(SEARCH_MAX_RESULTS, 5)
        self.assertEqual(QUERY_MAX_CHARS, 128)

    def test_rank_deterministic(self):
        ranked = rank_candidates(self.fuzzy_user_title, list(reversed(self.fuzzy)))
        self.assertEqual([c.url for _s, c in ranked], ["https://c/1", "https://d/2"])
        self.assertGreaterEqual(ranked[0][0], 0.30)
        self.assertLess(ranked[0][0], DIRECT_ACCEPT_SCORE)

    def test_containment_accepted_without_model(self):
        decision = decide_candidate("Quantum breakthrough announced", "",
                                    self.exact, model_client=None)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.method, "title_exact")
        self.assertEqual(decision.candidate.url, "https://a/1")

    def test_model_accepts_real_candidate_index(self):
        judge = _JudgeClient({"index": 0, "same_event": True})
        decision = decide_candidate(self.fuzzy_user_title, "", self.fuzzy,
                                    model_client=judge)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.method, "model")
        self.assertEqual(decision.candidate.url, "https://c/1")
        # 输入里没有出现任何 URL：模型无法“改写”候选地址
        prompt = judge.last_messages[-1]["content"]
        self.assertNotIn("https://", prompt)

    def test_model_same_event_false_rejected(self):
        decision = decide_candidate(self.fuzzy_user_title, "", self.fuzzy,
                                    model_client=_JudgeClient({"index": 0,
                                                               "same_event": False}))
        self.assertFalse(decision.accepted)

    def test_model_out_of_range_index_rejected(self):
        decision = decide_candidate(self.fuzzy_user_title, "", self.fuzzy,
                                    model_client=_JudgeClient({"index": 9,
                                                               "same_event": True}))
        self.assertFalse(decision.accepted)

    def test_model_invalid_output_falls_back_then_rejects(self):
        decision = decide_candidate(self.fuzzy_user_title, "", self.fuzzy,
                                    model_client=_JudgeClient("not-json"))
        self.assertFalse(decision.accepted, "top<0.60 时无效输出只能拒绝")

    def test_model_failure_uses_deterministic_fallback(self):
        class _Broken:
            def is_configured(self):
                return True

            def chat(self, messages, **kwargs):
                raise RuntimeError("model down")

        decision = decide_candidate(self.fuzzy_user_title, "", self.fuzzy,
                                    model_client=_Broken())
        self.assertFalse(decision.accepted, "兜底需 top>=0.60，此处 top≈0.39 应拒绝")

    def test_high_confidence_fallback_accepted(self):
        # 构造 top 在 [0.60, 0.90) 且领先第二名 >= 0.10 的确定性组合
        top = WebSearchResult(title="Quantum breakthrough: error correction milestone",
                              url="https://e/1")
        second = WebSearchResult(title="Completely unrelated recipe collection",
                                 url="https://f/2")
        user_title = "Quantum breakthrough in error correction"
        score_top = rank_candidates(user_title, [top, second])[0][0]
        self.assertGreaterEqual(score_top, WEB_MATCH_MIN_SCORE,
                                "测试构造前提不成立，请调整标题")
        self.assertLess(score_top, DIRECT_ACCEPT_SCORE)
        decision = decide_candidate(user_title, "", [top, second], model_client=None)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.method, "fallback")

    def test_close_scores_rejected_by_lead_requirement(self):
        # top 与第二名分数接近（领先 < 0.10）：即使都过 0.60 也不得自动接受
        top = WebSearchResult(title="Quantum breakthrough: error correction milestone",
                              url="https://e/1")
        second = WebSearchResult(title="Quantum breakthrough in error control results",
                                 url="https://f/2")
        user_title = "Quantum breakthrough in error correction"
        ranked = rank_candidates(user_title, [top, second])
        self.assertGreaterEqual(ranked[0][0], WEB_MATCH_MIN_SCORE)
        self.assertLess(ranked[0][0] - ranked[1][0], WEB_MATCH_MIN_LEAD,
                        "测试构造前提不成立：两候选分数应接近")
        decision = decide_candidate(user_title, "", [top, second], model_client=None)
        self.assertFalse(decision.accepted, "领先不足 0.10 时兜底不得接受")

    def _fallback_pair(self):
        """构造 top 在 [0.60, 0.90) 且领先第二名 >= 0.10 的确定性候选组合。"""
        top = WebSearchResult(title="Quantum breakthrough: error correction milestone",
                              url="https://e/1")
        second = WebSearchResult(title="Completely unrelated recipe collection",
                                 url="https://f/2")
        user_title = "Quantum breakthrough in error correction"
        ranked = rank_candidates(user_title, [top, second])
        self.assertGreaterEqual(ranked[0][0], WEB_MATCH_MIN_SCORE,
                                "测试构造前提不成立，请调整标题")
        self.assertLess(ranked[0][0], DIRECT_ACCEPT_SCORE)
        self.assertGreaterEqual(ranked[0][0] - ranked[1][0], WEB_MATCH_MIN_LEAD,
                                "测试构造前提不成立：领先幅度应满足兜底阈值")
        return user_title, [top, second]

    def test_model_explicit_negative_blocks_high_confidence_fallback(self):
        """模型明确判定“不是同一事件”后，即使分数满足兜底阈值也必须拒绝（缺陷 3）。"""
        user_title, cands = self._fallback_pair()
        judge = _JudgeClient({"index": 0, "same_event": False})
        decision = decide_candidate(user_title, "", cands, model_client=judge)
        self.assertFalse(decision.accepted, "模型有效否定不得再走高置信兜底")
        self.assertEqual(decision.method, "none")

    def test_model_exception_allows_deterministic_fallback(self):
        """模型调用异常时保留既有确定性高置信兜底（缺陷 3 的另一侧）。"""
        user_title, cands = self._fallback_pair()
        decision = decide_candidate(user_title, "", cands,
                                    model_client=_BrokenChatClient())
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.method, "fallback")

    def test_model_invalid_output_allows_deterministic_fallback(self):
        """模型输出无效（非 JSON）时保留既有确定性高置信兜底。"""
        user_title, cands = self._fallback_pair()
        decision = decide_candidate(user_title, "", cands,
                                    model_client=_JudgeClient("not-json"))
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.method, "fallback")

    def test_judge_detailed_distinguishes_negative_from_invalid(self):
        """详细判断辅助函数区分“明确否定”与“输出无效”；兼容包装行为不变。"""
        cands = [WebSearchResult(title="A quantum headline", url="https://a/1")]
        negative = judge_same_event_detailed(
            _JudgeClient({"index": -1, "same_event": False}), "用户标题", "", cands)
        self.assertEqual(negative.status, JUDGE_NEGATIVE)
        self.assertIsNone(negative.index)
        invalid = judge_same_event_detailed(
            _JudgeClient({"index": True, "same_event": True}), "用户标题", "", cands)
        self.assertEqual(invalid.status, JUDGE_INVALID_OUTPUT)
        accepted = judge_same_event_detailed(
            _JudgeClient({"index": 0, "same_event": True}), "用户标题", "", cands)
        self.assertEqual(accepted.status, JUDGE_ACCEPTED)
        self.assertEqual(accepted.index, 0)
        self.assertIsNone(judge_same_event(
            _JudgeClient({"index": 0, "same_event": False}), "用户标题", "", cands),
            "兼容包装对明确否定仍返回 None")
        self.assertEqual(judge_same_event(
            _JudgeClient({"index": 0, "same_event": True}), "用户标题", "", cands), 0)

    def test_empty_results_rejected(self):
        decision = decide_candidate("任何标题", "", [], model_client=None)
        self.assertFalse(decision.accepted)
        self.assertIsInstance(decision, CandidateDecision)

    def test_unconfigured_model_skips_judgment(self):
        client = ModelConfig(provider="deepseek", api_key="")
        fake = _UnconfiguredClient(client)
        decision = decide_candidate(self.fuzzy_user_title, "", self.fuzzy,
                                    model_client=fake)
        self.assertFalse(fake.chat_called, "模型不可用时不得发起判断请求")
        self.assertFalse(decision.accepted)

    # ---- 拒绝原因可诊断（修复 3）：模型失败/无效 + 兜底置信不足同时说明 ----
    def test_model_failure_reason_names_both_causes(self):
        decision = decide_candidate(self.fuzzy_user_title, "", self.fuzzy,
                                    model_client=_BrokenChatClient())
        self.assertFalse(decision.accepted)
        self.assertIn("模型判断不可用/失败", decision.reason,
                      "模型调用异常时不得只显示兜底置信不足")
        self.assertIn("置信不足", decision.reason)

    def test_model_invalid_output_reason_names_both_causes(self):
        decision = decide_candidate(self.fuzzy_user_title, "", self.fuzzy,
                                    model_client=_JudgeClient("not-json"))
        self.assertFalse(decision.accepted)
        self.assertIn("模型判断不可用/失败", decision.reason)
        self.assertIn("置信不足", decision.reason)

    def test_model_negative_reason_stays_exact(self):
        """模型明确否定：原因仍只归因于否定本身，绝不恢复兜底措辞。"""
        decision = decide_candidate(self.fuzzy_user_title, "", self.fuzzy,
                                    model_client=_JudgeClient({"index": 0,
                                                               "same_event": False}))
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "模型判断非同一事件")
        self.assertNotIn("置信不足", decision.reason)

    def test_unconfigured_model_reason_names_unavailable(self):
        decision = decide_candidate(self.fuzzy_user_title, "", self.fuzzy,
                                    model_client=None)
        self.assertFalse(decision.accepted)
        self.assertIn("模型判断不可用", decision.reason)
        self.assertIn("置信不足", decision.reason)


class _JudgeClient:
    """可编程同事件判断 fake：返回固定 JSON（或非法输出）。"""

    def __init__(self, payload):
        self.payload = payload
        self.last_messages = None

    def is_configured(self):
        return True

    def chat(self, messages, **kwargs):
        self.last_messages = list(messages)
        if isinstance(self.payload, str):
            return self.payload
        return json.dumps(self.payload, ensure_ascii=False)


class _BrokenChatClient:
    """is_configured 为真但 chat 每次抛异常：模拟模型调用失败。"""

    def is_configured(self):
        return True

    def chat(self, messages, **kwargs):
        raise RuntimeError("model down")


class _UnconfiguredClient:
    def __init__(self, config):
        self.config = config
        self.chat_called = False

    def is_configured(self):
        return False

    def chat(self, messages, **kwargs):
        self.chat_called = True
        return "{}"


if __name__ == "__main__":
    unittest.main()
