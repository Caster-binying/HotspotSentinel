"""联网补缺服务级离线测试（指导第七部分第 2–6 项）：

- 本地命中绝不联网；联网不可用（未配置/非 DeepSeek）时绝不假装联网并
  明确降级为原始输入记录；
- 直接 URL 找回（一次 Fetch）、搜索后模型同事件匹配（一次 Search）、
  高置信确定性兜底、低置信拒绝、搜索失败降级；
- 联网找回事件：pending 待核验、H/I/R 零值、动态来源 grade=None、
  真实 URL 可被 push_submission_match 检索推送复用；
- 加权幂等：首次提交只加权一次；重复提交不联网不加重；早前失败的重复
  提交在能力恢复后重试补缺，复用提交 ID、不新增记录、不改既有标签、
  不重复加权；
- 提交审计字段（resolved_* / site_name / match_method / source_id）保存
  与重载；旧库无损迁移且前 10 列语义不变。

全部网络由 fake retriever 替代，数据库均在临时目录/:memory:。
"""
from __future__ import annotations

import json
import queue
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from news_sentinel.missed import (STAGE_COLLECTED_ALERTED, STAGE_NOT_COLLECTED,
                                  STAGE_RECOVERED_ONLINE,
                                  WEB_STATUS_FAILED, WEB_STATUS_NO_MATCH,
                                  WEB_STATUS_UNAVAILABLE, MissedSubmissionService)
from news_sentinel.models import Decision, EventState, STATUS_PENDING, STREAM_INTEREST
from news_sentinel.preferences import PRIOR_SUBMISSION, PreferenceService, ProfileStore
from news_sentinel.sources import (DynamicSourceStore, SourceRegistry,
                                   default_registry_dict, web_source_id_for_url)
from news_sentinel.storage import Store
from news_sentinel.ui import AlertSerialGate, SentinelApp
from news_sentinel.web_retrieval import (WebConfigError, WebFetchResult,
                                         WebRetrievalError, WebSearchResult)
from tests.helpers import FakeClock, make_pipeline

ENV_CLEAN = {"SENTINEL_MODEL_API_KEY": "", "DEEPSEEK_API_KEY": ""}

USER_URL = "https://news.example.com/a/1"
USER_TITLE = "Exotic quantum radar field test completed"


class _FakeTagger:
    def __init__(self, tags=None, error=None):
        self.tags = tags if tags is not None else ["量子计算"]
        self.error = error
        self.calls: list[str] = []

    def tag_texts(self, title, texts):
        self.calls.append(title)
        if self.error is not None:
            raise self.error
        return list(self.tags)


class _FakeRetriever:
    def __init__(self, available=True, fetch_result=None, search_results=None,
                 fetch_error=None, search_error=None):
        self._available = available
        self._fetch_result = fetch_result
        self._search_results = search_results or []
        self._fetch_error = fetch_error
        self._search_error = search_error
        self.fetch_calls: list[str] = []
        self.search_calls: list[str] = []

    def unavailable_reason(self):
        return "" if self._available else "未配置模型 API key"

    def fetch(self, url):
        self.fetch_calls.append(url)
        if self._fetch_error is not None:
            raise self._fetch_error
        return self._fetch_result

    def search(self, query):
        self.search_calls.append(query)
        if self._search_error is not None:
            raise self._search_error
        return self._search_results


class _FakeJudgeClient:
    def __init__(self, payload):
        self.payload = payload

    def is_configured(self):
        return True

    def chat(self, messages, **kwargs):
        return json.dumps(self.payload, ensure_ascii=False)


class LocalFirstTests(unittest.TestCase):
    """本地命中绝不联网；联网不可用时绝不假装联网（指导第 2 项）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.prefs = PreferenceService(
            ProfileStore(Path(self.tmp.name) / "p.json"),
            feedback_source=self.store.feedback_rows,
            submissions_source=self.store.submission_rows)
        self.store.upsert_event(EventState(event_id="ev-local",
                                           title="Quantum breakthrough announced",
                                           status="verified", alerted=True))

    def test_local_url_hit_never_touches_network(self):
        from tests.helpers import make_article
        art = make_article("s_official", "https://x.com/q1",
                           "Quantum breakthrough announced")
        self.store.insert_article(art)
        self.store.attach_event(art.article_id, "ev-local")
        retriever = _FakeRetriever()
        service = MissedSubmissionService(self.store, retriever=retriever)
        result = service.submit("https://x.com/q1", "Quantum breakthrough announced", "")
        self.assertEqual(result["stage"], STAGE_COLLECTED_ALERTED)
        self.assertEqual(result["match_kind"], "local")
        self.assertEqual(retriever.fetch_calls, [])
        self.assertEqual(retriever.search_calls, [])

    def test_local_title_hit_never_touches_network(self):
        retriever = _FakeRetriever()
        service = MissedSubmissionService(self.store, retriever=retriever)
        result = service.submit("", "Quantum breakthrough announced", "")
        self.assertTrue(result["collected"])
        self.assertEqual(retriever.search_calls, [])
        self.assertEqual(retriever.fetch_calls, [])

    def test_unavailable_retriever_keeps_submission_with_explicit_reason(self):
        retriever = _FakeRetriever(available=False)
        service = MissedSubmissionService(self.store, retriever=retriever,
                                          tagger=_FakeTagger())
        result = service.submit("", "完全不同的全新标题内容", "")
        self.assertEqual(result["stage"], STAGE_NOT_COLLECTED)
        self.assertEqual(result["web_status"], WEB_STATUS_UNAVAILABLE)
        self.assertIn("联网补缺不可用", result["detail"])
        self.assertEqual(len(self.store.submission_rows()), 1, "提交样本必须保留")
        self.assertEqual(retriever.search_calls, [])

    def test_no_retriever_means_local_only(self):
        service = MissedSubmissionService(self.store, tagger=_FakeTagger())
        result = service.submit("", "完全不同的全新标题内容", "")
        self.assertEqual(result["stage"], STAGE_NOT_COLLECTED)
        self.assertIn("联网补缺不可用", result["detail"])

    def test_env_key_makes_real_retriever_available(self):
        from news_sentinel.model_client import ModelConfig
        from news_sentinel.web_retrieval import WebRetriever
        with mock.patch.dict("os.environ", {"DEEPSEEK_API_KEY": "env-key",
                                            "SENTINEL_MODEL_API_KEY": ""}):
            retriever = WebRetriever(ModelConfig(provider="deepseek", api_key=""))
            self.assertTrue(retriever.available())


class DirectUrlRecoveryTests(unittest.TestCase):
    """有 URL 时一次 Fetch 直接找回（用户明确指定的原文）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.prefs = PreferenceService(
            ProfileStore(Path(self.tmp.name) / "p.json"),
            feedback_source=self.store.feedback_rows,
            submissions_source=self.store.submission_rows)
        self.registry = SourceRegistry(default_registry_dict())
        self.dyn = DynamicSourceStore(Path(self.tmp.name) / "discovered_sources.json")
        self.tagger = _FakeTagger()

    def _service(self, retriever, model_client=None):
        return MissedSubmissionService(self.store, preference=self.prefs,
                                       tagger=self.tagger, retriever=retriever,
                                       model_client=model_client,
                                       registry=self.registry,
                                       dynamic_sources=self.dyn)

    def test_fetch_success_recovers_directly(self):
        fetch = WebFetchResult(ok=True, url=USER_URL, title=USER_TITLE,
                               content="An exotic quantum radar prototype completed "
                                       "field tests yesterday with record results.")
        retriever = _FakeRetriever(fetch_result=fetch)
        result = self._service(retriever).submit(USER_URL, USER_TITLE, "")
        self.assertEqual(result["stage"], STAGE_RECOVERED_ONLINE)
        self.assertEqual(result["match_kind"], "online")
        self.assertEqual(result["web_status"], "recovered")
        self.assertEqual(result["match_method"], "direct_fetch")
        self.assertEqual(retriever.fetch_calls, [USER_URL])
        self.assertEqual(retriever.search_calls, [], "Fetch 成功后不得再 Search")

    def test_recovered_event_pending_with_zero_scores(self):
        fetch = WebFetchResult(ok=True, url=USER_URL, title=USER_TITLE,
                               content="正文内容")
        result = self._service(_FakeRetriever(fetch_result=fetch)).submit(
            USER_URL, USER_TITLE, "")
        events = {e.event_id: e for e in self.store.load_events()}
        event = events[result["matched_event_id"]]
        self.assertEqual(event.status, STATUS_PENDING, "找回事件必须待核验")
        self.assertEqual((event.scores_h, event.scores_i, event.scores_r),
                         (0.0, 0.0, 0.0), "评分不得被伪造")
        self.assertEqual(len(event.articles), 1)
        art = event.articles[0]
        self.assertEqual(art.url, USER_URL)
        self.assertEqual(art.origin_grade, None, "找回文章归属未分级来源")
        self.assertFalse(art.origin_local)

    def test_dynamic_source_ungraded_and_persisted(self):
        fetch = WebFetchResult(ok=True, url=USER_URL, title=USER_TITLE, content="正文")
        result = self._service(_FakeRetriever(fetch_result=fetch)).submit(
            USER_URL, USER_TITLE, "")
        source_id = web_source_id_for_url(USER_URL)
        self.assertEqual(result["source_id"], source_id)
        self.assertTrue(source_id.startswith("web_"))
        src = self.registry.get(source_id)
        self.assertIsNotNone(src)
        self.assertIsNone(src.grade, "动态来源不得提升可信等级")
        self.assertEqual(src.feed_status, "discovered_unverified")
        self.assertFalse(src.feed_configured)
        # 独立持久化，可重启恢复
        reloaded = DynamicSourceStore(Path(self.tmp.name) / "discovered_sources.json").load()
        self.assertEqual([s.source_id for s in reloaded], [source_id])
        self.assertIsNone(reloaded[0].grade)

    def test_audit_fields_saved_and_reloaded(self):
        fetch = WebFetchResult(ok=True, url=USER_URL, title=USER_TITLE, content="正文")
        result = self._service(_FakeRetriever(fetch_result=fetch)).submit(
            USER_URL, USER_TITLE, "")
        row = self.store.get_submission(result["submission_id"])
        self.assertEqual(row[10], USER_URL)          # resolved_url
        self.assertEqual(row[11], USER_TITLE)        # resolved_title
        self.assertIn("正文", row[12])               # resolved_summary
        self.assertEqual(row[13], "news.example.com")  # site_name
        self.assertEqual(row[14], "direct_fetch")    # match_method
        self.assertEqual(row[15], result["source_id"])
        self.assertTrue(row[5], "找回后 collected=True")
        self.assertEqual(row[6], STAGE_RECOVERED_ONLINE)
        self.assertEqual(row[9], result["matched_event_id"])

    def test_single_boost_on_first_submission(self):
        fetch = WebFetchResult(ok=True, url=USER_URL, title=USER_TITLE, content="正文")
        tagger = _FakeTagger(tags=["量子计算", "雷达"])
        service = MissedSubmissionService(self.store, preference=self.prefs,
                                          tagger=tagger,
                                          retriever=_FakeRetriever(fetch_result=fetch),
                                          registry=self.registry,
                                          dynamic_sources=self.dyn)
        service.submit(USER_URL, USER_TITLE, "")
        weights = self.prefs.weights()
        self.assertAlmostEqual(weights["量子计算"], PRIOR_SUBMISSION * 1.60,
                               msg="首次联网找回只加权一次（首轮 1.44）")
        self.assertEqual(tagger.calls, [USER_TITLE], "对找回的真实标题打标")

    def test_fetch_failure_falls_back_to_one_title_search(self):
        fetch = WebFetchResult(ok=False, url=USER_URL, error="HTTP 500")
        retriever = _FakeRetriever(
            fetch_result=fetch,
            search_results=[WebSearchResult(title=USER_TITLE, url=USER_URL)])
        result = self._service(retriever).submit(USER_URL, USER_TITLE, "")
        self.assertEqual(result["stage"], STAGE_RECOVERED_ONLINE)
        self.assertEqual(len(retriever.fetch_calls), 1)
        self.assertEqual(len(retriever.search_calls), 1, "Fetch 失败后允许一次标题 Search")
        self.assertNotEqual(result["match_method"], "direct_fetch")

    def test_fetch_budget_never_exceeded(self):
        fetch = WebFetchResult(ok=False, url=USER_URL, error="HTTP 404")
        retriever = _FakeRetriever(fetch_result=fetch, search_results=[])
        result = self._service(retriever).submit(USER_URL, USER_TITLE, "")
        self.assertEqual(result["stage"], STAGE_NOT_COLLECTED)
        self.assertEqual(result["web_status"], WEB_STATUS_NO_MATCH)
        self.assertEqual(len(retriever.fetch_calls), 1)
        self.assertEqual(len(retriever.search_calls), 1, "总预算一次 Fetch + 一次 Search")

    # ---- 打标失败原因区分（修复 4）：tag_error 随找回结果返回 ----
    def test_recovered_tag_error_reported_event_still_ingested(self):
        fetch = WebFetchResult(ok=True, url=USER_URL, title=USER_TITLE,
                               content="正文")
        service = MissedSubmissionService(self.store, preference=self.prefs,
                                          tagger=_FakeTagger(error=RuntimeError("tag model down")),
                                          retriever=_FakeRetriever(fetch_result=fetch),
                                          registry=self.registry,
                                          dynamic_sources=self.dyn)
        result = service.submit(USER_URL, USER_TITLE, "")
        self.assertEqual(result["stage"], STAGE_RECOVERED_ONLINE)
        self.assertEqual(result["tags"], [])
        self.assertEqual(result["boosted_tags"], 0)
        self.assertIn("tag model down", result["tag_error"],
                      "打标抛错时 tag_error 必须携带简短的异常说明")
        self.assertLessEqual(len(result["tag_error"]), 120)
        self.assertTrue(self.store.load_events(), "打标失败不得阻止找回事件入库")

    def test_recovered_without_tagger_reports_unconfigured(self):
        fetch = WebFetchResult(ok=True, url=USER_URL, title=USER_TITLE,
                               content="正文")
        service = MissedSubmissionService(self.store, preference=self.prefs,
                                          tagger=None,
                                          retriever=_FakeRetriever(fetch_result=fetch),
                                          registry=self.registry,
                                          dynamic_sources=self.dyn)
        result = service.submit(USER_URL, USER_TITLE, "")
        self.assertEqual(result["stage"], STAGE_RECOVERED_ONLINE)
        self.assertEqual(result["tags"], [])
        self.assertIn("未配置", result["tag_error"])


class SearchMatchTests(unittest.TestCase):
    """无 URL 时一次标题 Search + 模型/兜底匹配。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.prefs = PreferenceService(
            ProfileStore(Path(self.tmp.name) / "p.json"),
            feedback_source=self.store.feedback_rows,
            submissions_source=self.store.submission_rows)
        self.registry = SourceRegistry(default_registry_dict())
        self.dyn = DynamicSourceStore(Path(self.tmp.name) / "discovered_sources.json")
        self.user_title = ("Researchers report quantum breakthrough "
                           "in error correction")
        self.cands = [WebSearchResult(title="Quantum breakthrough announced",
                                      url="https://c.example.com/1", summary="摘要一"),
                      WebSearchResult(title="完全无关的烹饪食谱", url="https://d.example.com/2")]

    def _service(self, retriever, model_client=None, tagger=None):
        return MissedSubmissionService(self.store, preference=self.prefs,
                                       tagger=tagger if tagger is not None else _FakeTagger(),
                                       retriever=retriever, model_client=model_client,
                                       registry=self.registry, dynamic_sources=self.dyn)

    def test_search_query_is_user_title(self):
        retriever = _FakeRetriever(search_results=[])
        self._service(retriever).submit("", self.user_title, "")
        self.assertEqual(retriever.search_calls, [self.user_title])
        self.assertEqual(retriever.fetch_calls, [])

    def test_model_same_event_match(self):
        retriever = _FakeRetriever(search_results=self.cands)
        judge = _FakeJudgeClient({"index": 0, "same_event": True})
        result = self._service(retriever, model_client=judge).submit(
            "", self.user_title, "")
        self.assertEqual(result["stage"], STAGE_RECOVERED_ONLINE)
        self.assertEqual(result["match_method"], "model")
        self.assertEqual(result["resolved_url"], "https://c.example.com/1")

    def test_model_rejection_means_no_match(self):
        retriever = _FakeRetriever(search_results=self.cands)
        judge = _FakeJudgeClient({"index": 0, "same_event": False})
        result = self._service(retriever, model_client=judge).submit(
            "", self.user_title, "")
        self.assertEqual(result["stage"], STAGE_NOT_COLLECTED)
        self.assertEqual(result["web_status"], WEB_STATUS_NO_MATCH)
        self.assertIn("未找到可靠匹配", result["detail"])

    def test_high_confidence_fallback_without_model(self):
        top = WebSearchResult(title="Quantum breakthrough: error correction milestone",
                              url="https://e.example.com/1")
        second = WebSearchResult(title="完全无关的烹饪食谱", url="https://f.example.com/2")
        user_title = "Quantum breakthrough in error correction"
        retriever = _FakeRetriever(search_results=[top, second])
        result = self._service(retriever, model_client=None).submit(
            "", user_title, "")
        self.assertEqual(result["stage"], STAGE_RECOVERED_ONLINE)
        self.assertEqual(result["match_method"], "fallback")
        self.assertEqual(result["resolved_url"], "https://e.example.com/1")

    def test_low_confidence_rejected(self):
        retriever = _FakeRetriever(search_results=self.cands)
        result = self._service(retriever, model_client=None).submit(
            "", self.user_title, "")
        self.assertEqual(result["stage"], STAGE_NOT_COLLECTED)
        self.assertEqual(result["web_status"], WEB_STATUS_NO_MATCH)
        self.assertEqual(len(self.store.submission_rows()), 1)
        self.assertEqual(len(retriever.search_calls), 1)

    def test_search_failure_degrades_gracefully(self):
        retriever = _FakeRetriever(search_error=WebRetrievalError("网络不可达"))
        tagger = _FakeTagger()
        result = self._service(retriever, tagger=tagger).submit(
            "", self.user_title, "")
        self.assertEqual(result["stage"], STAGE_NOT_COLLECTED)
        self.assertEqual(result["web_status"], WEB_STATUS_FAILED)
        self.assertIn("联网补缺失败", result["detail"])
        self.assertEqual(len(self.store.submission_rows()), 1, "失败不得丢提交")
        self.assertEqual(tagger.calls, [self.user_title], "降级为原始输入打标")

    def test_search_failure_with_unconfigured_model_keeps_submission(self):
        retriever = _FakeRetriever(search_error=WebConfigError("key missing"))
        result = self._service(retriever).submit("", self.user_title, "")
        self.assertEqual(result["stage"], STAGE_NOT_COLLECTED)
        self.assertEqual(result["web_status"], WEB_STATUS_FAILED)

    # ---- 无匹配原因透传（修复 3）：web_reason 必须进入界面可见的 detail ----
    def test_no_match_reason_surfaced_in_detail(self):
        retriever = _FakeRetriever(search_results=self.cands)
        result = self._service(retriever, model_client=None).submit(
            "", self.user_title, "")
        self.assertEqual(result["web_status"], WEB_STATUS_NO_MATCH)
        self.assertTrue(result["web_reason"], "无匹配必须给出具体 web_reason")
        self.assertIn(result["web_reason"], result["detail"],
                      "具体原因必须原样出现在明细文案中")
        self.assertIn("未找到可靠匹配", result["detail"])

    def test_model_failure_reason_surfaced_in_detail(self):
        """模型调用异常且兜底置信不足：detail 同时说明两种原因。"""

        class _BrokenJudge:
            def is_configured(self):
                return True

            def chat(self, messages, **kwargs):
                raise RuntimeError("model down")

        retriever = _FakeRetriever(search_results=self.cands)
        result = self._service(retriever, model_client=_BrokenJudge()).submit(
            "", self.user_title, "")
        self.assertEqual(result["web_status"], WEB_STATUS_NO_MATCH)
        self.assertIn("模型判断不可用/失败", result["detail"],
                      "不得只显示兜底置信不足")
        self.assertIn("置信不足", result["detail"])

    def test_model_negative_reason_kept_without_fallback_wording(self):
        retriever = _FakeRetriever(search_results=self.cands)
        judge = _FakeJudgeClient({"index": 0, "same_event": False})
        result = self._service(retriever, model_client=judge).submit(
            "", self.user_title, "")
        self.assertEqual(result["web_status"], WEB_STATUS_NO_MATCH)
        self.assertIn("模型判断非同一事件", result["detail"])
        self.assertNotIn("置信不足", result["detail"],
                         "模型明确否定不得改用兜底置信不足措辞")


class DuplicateAndRetryTests(unittest.TestCase):
    """重复提交幂等 + 早前失败提交的联网恢复（指导 3.5、第 5 项）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.prefs = PreferenceService(
            ProfileStore(Path(self.tmp.name) / "p.json"),
            feedback_source=self.store.feedback_rows,
            submissions_source=self.store.submission_rows)
        self.registry = SourceRegistry(default_registry_dict())
        self.dyn = DynamicSourceStore(Path(self.tmp.name) / "discovered_sources.json")
        self.tagger = _FakeTagger(tags=["量子计算"])
        self.fetch = WebFetchResult(ok=True, url=USER_URL, title=USER_TITLE,
                                    content="正文")

    def test_duplicate_with_match_never_retrieves(self):
        retriever = _FakeRetriever()
        service = MissedSubmissionService(self.store, preference=self.prefs,
                                          tagger=self.tagger, retriever=retriever,
                                          registry=self.registry,
                                          dynamic_sources=self.dyn)
        self.store.upsert_event(EventState(event_id="ev-x",
                                           title=USER_TITLE, alerted=True))
        first = service.submit(USER_URL, USER_TITLE, "")
        self.assertEqual(first["match_kind"], "local")
        second = service.submit(USER_URL, USER_TITLE, "")
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["boosted_tags"], 0)
        self.assertEqual(retriever.fetch_calls, [], "已有匹配的重复提交不得联网")

    def test_previously_failed_duplicate_recovers_with_same_id(self):
        offline = _FakeRetriever(available=False)
        service = MissedSubmissionService(self.store, preference=self.prefs,
                                          tagger=self.tagger, retriever=offline,
                                          registry=self.registry,
                                          dynamic_sources=self.dyn)
        first = service.submit(USER_URL, USER_TITLE, "")
        self.assertEqual(first["stage"], STAGE_NOT_COLLECTED)
        first_id = first["submission_id"]
        rows = self.store.submission_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][8], ["量子计算"], "首次提交的标签已落库")
        weight_before = self.prefs.weights()["量子计算"]

        online = _FakeRetriever(fetch_result=self.fetch)
        service2 = MissedSubmissionService(self.store, preference=self.prefs,
                                           tagger=self.tagger, retriever=online,
                                           registry=self.registry,
                                           dynamic_sources=self.dyn)
        second = service2.submit(USER_URL, USER_TITLE, "")
        self.assertEqual(second["stage"], STAGE_RECOVERED_ONLINE)
        self.assertTrue(second["duplicate"], "恢复成功的仍是重复提交")
        self.assertEqual(second["submission_id"], first_id, "必须复用原提交 ID")
        self.assertEqual(len(self.store.submission_rows()), 1, "不得新增提交记录")
        self.assertEqual(online.fetch_calls, [USER_URL])
        self.assertEqual(self.tagger.calls, [USER_TITLE], "恢复不得再次打标")
        self.assertEqual(self.prefs.weights()["量子计算"], weight_before,
                         "恢复不得重复加权")
        row = self.store.get_submission(first_id)
        self.assertEqual(row[6], STAGE_RECOVERED_ONLINE)
        self.assertEqual(row[8], ["量子计算"], "既有标签不得改变")
        self.assertEqual(row[10], USER_URL)

    def test_failed_retry_keeps_original_state_and_reports(self):
        offline = _FakeRetriever(available=False)
        service = MissedSubmissionService(self.store, preference=self.prefs,
                                          tagger=self.tagger, retriever=offline,
                                          registry=self.registry,
                                          dynamic_sources=self.dyn)
        first = service.submit(USER_URL, USER_TITLE, "")
        fetch_fail = WebFetchResult(ok=False, url=USER_URL, error="HTTP 500")
        search_error = _FakeRetriever(fetch_result=fetch_fail,
                                      search_error=WebRetrievalError("仍然失败"))
        service2 = MissedSubmissionService(self.store, preference=self.prefs,
                                           tagger=self.tagger, retriever=search_error,
                                           registry=self.registry,
                                           dynamic_sources=self.dyn)
        second = service2.submit(USER_URL, USER_TITLE, "")
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["stage"], STAGE_NOT_COLLECTED, "失败重试不改既有状态")
        self.assertEqual(second["web_status"], WEB_STATUS_FAILED)
        rows = self.store.submission_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][6], STAGE_NOT_COLLECTED)
        self.assertEqual(rows[0][10], "", "失败重试不得写入审计字段")

    def test_retry_unavailable_reports_clearly(self):
        service = MissedSubmissionService(self.store, preference=self.prefs,
                                          tagger=self.tagger,
                                          retriever=_FakeRetriever(available=False),
                                          registry=self.registry,
                                          dynamic_sources=self.dyn)
        first = service.submit(USER_URL, USER_TITLE, "")
        second = service.submit(USER_URL, USER_TITLE, "")
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["web_status"], WEB_STATUS_UNAVAILABLE)


class _PassthroughTranslator:
    """推送路径 fake：翻译原样返回，只记录调用。"""

    def __init__(self):
        self.calls = []

    def translate_alert(self, alert):
        self.calls.append(alert)
        return alert


class _PassthroughSummarizer:
    """推送路径 fake：概括原样返回，只记录调用。"""

    def __init__(self):
        self.calls = []

    def is_configured(self):
        return True

    def summarize_alert(self, alert):
        self.calls.append(alert)
        return alert


class _FakePushThread:
    """捕获 threading.Thread 目标，不真正启动（与 test_submission_push 一致）。"""

    captured: dict = {}

    def __init__(self, target=None, args=(), **kw):
        _FakePushThread.captured["target"] = target
        _FakePushThread.captured["args"] = args
        self.daemon = True

    def start(self):
        _FakePushThread.captured["started"] = True


class RecoveredEventTagTests(unittest.TestCase):
    """联网找回事件的标签持久化（审查缺陷 4）：

    - 首次找回：入库事件标签非空且与生成标签一致，submission 加权只一次；
    - 推送路径（push_submission_match → Alert.tags）能看到这些标签；
    - 重复恢复：既有提交标签写入事件，标签回写不得重复加权。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.prefs = PreferenceService(
            ProfileStore(Path(self.tmp.name) / "p.json"),
            feedback_source=self.store.feedback_rows,
            submissions_source=self.store.submission_rows)
        self.registry = SourceRegistry(default_registry_dict())
        self.dyn = DynamicSourceStore(Path(self.tmp.name) / "discovered_sources.json")
        self.fetch = WebFetchResult(ok=True, url=USER_URL, title=USER_TITLE,
                                    content="正文内容")

    def _service(self, retriever, tagger):
        return MissedSubmissionService(self.store, preference=self.prefs,
                                       tagger=tagger, retriever=retriever,
                                       registry=self.registry,
                                       dynamic_sources=self.dyn)

    def _event_tags(self, event_id):
        for ev in self.store.load_events():
            if ev.event_id == event_id:
                return list(ev.tags)
        return None

    def test_first_recovery_persists_generated_tags(self):
        tagger = _FakeTagger(tags=["量子计算", "雷达"])
        result = self._service(_FakeRetriever(fetch_result=self.fetch), tagger).submit(
            USER_URL, USER_TITLE, "")
        self.assertEqual(result["stage"], STAGE_RECOVERED_ONLINE)
        self.assertEqual(result["boosted_tags"], 2, "首次找回仍只加权一次")
        tags = self._event_tags(result["matched_event_id"])
        self.assertTrue(tags, "找回入库事件标签不得为空")
        self.assertEqual(tags, result["tags"], "事件标签必须与本次生成标签一致")
        row = self.store.get_submission(result["submission_id"])
        self.assertEqual(list(row[8]), tags, "提交记录与事件标签一致")

    def test_push_path_sees_recovered_event_tags(self):
        """push_submission_match 构造的 Alert 必须携带找回事件的标签。"""
        tagger = _FakeTagger(tags=["量子计算"])
        result = self._service(_FakeRetriever(fetch_result=self.fetch), tagger).submit(
            USER_URL, USER_TITLE, "")
        translator = _PassthroughTranslator()
        summarizer = _PassthroughSummarizer()
        app = SentinelApp.__new__(SentinelApp)
        app.store = self.store
        app.pipeline = make_pipeline(self.store, FakeClock())
        app.history_win = None
        app.alert_gate = AlertSerialGate()
        app.ui_queue = queue.Queue()
        app.translator = translator
        app.summarizer = summarizer
        _FakePushThread.captured = {}
        try:
            with mock.patch("news_sentinel.ui.threading.Thread", _FakePushThread):
                self.assertTrue(app.push_submission_match(
                    result["matched_event_id"], result["match_score"]))
        finally:
            self.assertTrue(_FakePushThread.captured.get("started"))
            _FakePushThread.captured["target"](*_FakePushThread.captured["args"])
        messages = list(app.ui_queue.queue)
        self.assertEqual(len(messages), 1)
        kind, _serial, alert = messages[0]
        self.assertEqual(kind, "alert_ready")
        self.assertEqual(alert.event_id, result["matched_event_id"])
        self.assertEqual(alert.tags, ["量子计算"],
                         "推送路径必须看到回写后的找回事件标签")
        self.assertEqual(translator.calls, [alert])

    def test_duplicate_recovery_persists_existing_submission_tags(self):
        """重复恢复：既有提交标签写入事件；回写不改变提交标签、不重复加权。"""
        tagger = _FakeTagger(tags=["量子计算"])
        offline = _FakeRetriever(available=False)
        first = self._service(offline, tagger).submit(USER_URL, USER_TITLE, "")
        self.assertEqual(first["stage"], STAGE_NOT_COLLECTED)
        weight_before = self.prefs.weights()["量子计算"]

        online = _FakeRetriever(fetch_result=self.fetch)
        second = self._service(online, tagger).submit(USER_URL, USER_TITLE, "")
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["stage"], STAGE_RECOVERED_ONLINE)
        self.assertEqual(second["boosted_tags"], 0, "重复恢复不得再次加权")
        tags = self._event_tags(second["matched_event_id"])
        self.assertEqual(tags, ["量子计算"], "重复恢复必须把既有提交标签写入事件")
        row = self.store.get_submission(first["submission_id"])
        self.assertEqual(list(row[8]), ["量子计算"], "既有提交标签不得改变")
        self.assertEqual(self.prefs.weights()["量子计算"], weight_before,
                         "标签回写不得重复加权")


class SubmissionMigrationTests(unittest.TestCase):
    """旧库无损迁移：前 10 列语义不变，新列追加（指导第 6 项）。"""

    OLD_SCHEMA = (
        "CREATE TABLE submissions (submission_id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " url TEXT DEFAULT '', title TEXT NOT NULL, summary TEXT DEFAULT '',"
        " submitted_at REAL DEFAULT 0, collected INTEGER DEFAULT 0,"
        " stage TEXT DEFAULT '', detail TEXT DEFAULT '', tags TEXT DEFAULT '[]',"
        " matched_event_id TEXT DEFAULT '');"
    )

    def test_old_db_migration_preserves_first_ten_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(self.OLD_SCHEMA)
            conn.execute(
                "INSERT INTO submissions (url, title, summary, submitted_at, collected,"
                " stage, detail, tags, matched_event_id) VALUES (?,?,?,?,?,?,?,?,?)",
                ("https://old.example.com/x", "旧库标题", "旧摘要", 123.0, 1,
                 "collected_alerted", "旧明细", '["旧标签"]', "ev-old"))
            conn.commit()
            conn.close()
            store = Store(db_path)
            self.addCleanup(store.close)
            rows = store.submission_rows()
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(len(row), 16, "前 10 列 + 6 个新审计列")
            self.assertEqual(
                row[:10],
                (1, "https://old.example.com/x", "旧库标题", "旧摘要", 123.0, True,
                 "collected_alerted", "旧明细", ["旧标签"], "ev-old"))
            self.assertEqual(row[10:], ("", "", "", "", "", ""))
            # 新列可写且重载一致（先关闭全部连接，避免 Windows 句柄占用）
            store.set_submission_resolution(1, "https://n.example.com/1", "找回",
                                            "摘要", "n.example.com", "direct_fetch",
                                            "web_n.example.com")
            store.close()
            reloaded_store = Store(db_path)
            try:
                row2 = reloaded_store.get_submission(1)
            finally:
                reloaded_store.close()
            self.assertEqual(row2[10], "https://n.example.com/1")
            self.assertEqual(row2[14], "direct_fetch")
            self.assertEqual(row2[:10], row[:10], "写入审计字段不得影响前 10 列")

    def test_submission_rows_extended_compute_weights_safe(self):
        """preferences.compute_weights 只读 row[8]：扩展元组保持兼容。"""
        from news_sentinel.preferences import (LIKE_STRONG_FACTOR, PRIOR_SUBMISSION,
                                               clamp_weight, compute_weights)
        from news_sentinel.preferences import InterestProfile
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "s.db")
            self.addCleanup(store.close)
            store.add_submission("", "标题", "", 1.0)
            store.set_submission_analysis(1, False, STAGE_NOT_COLLECTED, "明细",
                                          ["标签甲"], "")
            store.set_submission_resolution(1, "https://n.example.com/1", "找回",
                                            "摘要", "n.example.com", "model",
                                            "web_n.example.com")
            rows = store.submission_rows()
            weights = compute_weights(InterestProfile(), [], rows)
            self.assertAlmostEqual(weights["标签甲"],
                                   clamp_weight(PRIOR_SUBMISSION * LIKE_STRONG_FACTOR))
            self.assertEqual(rows[0][14], "model")
            store.close()


if __name__ == "__main__":
    unittest.main()
