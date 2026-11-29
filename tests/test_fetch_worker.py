"""FetchWorker 回归测试：首次错峰 due 必须写回 next_due，到期后实际调用 fetcher。

历史缺陷：首次计算的 due 未写回 next_due[src.source_id]，下一轮又重新生成一个
未来时间，所有来源被永久跳过（source_status / articles 恒为零）。

约定：全部使用临时目录与假 fetcher，不访问网络；旧缺陷下本测试在 join 超时内
有限失败，而不是挂死。
"""
from __future__ import annotations

import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from news_sentinel.feed import FetchResult
from news_sentinel.models import ProcessResult
from news_sentinel.sources import SourceRegistry
from news_sentinel.storage import SettingsStore
from news_sentinel.ui import FetchWorker, drain_queue
from tests.helpers import make_article, make_settings

# 首次到期约在 1s 后（worker 单轮等待下限为 max(1.0, poll_seconds)），2s 足够完成
# 首次采集并退出；旧缺陷下线程不会退出，join 到期后测试有限失败。
JOIN_TIMEOUT = 2.0


def single_feed_registry() -> dict:
    """单一 feed 来源的确定性注册表（fake fetcher 不真正访问该 URL）。"""
    return {
        "version": 1,
        "sources": [
            {"source_id": "feed_one", "name": "Test Feed One", "grade": "S",
             "country": "ZZ", "language": "en", "circle": "general",
             "feed": {"url": "https://example.test/rss.xml", "available": None,
                      "status": "configured_unverified"}},
        ],
        "local_media": [],
    }


class RecordingFetcher:
    """假 fetcher：记录调用并在调用时置位 stop_event，让 worker 首次采集后自行退出。"""

    def __init__(self, stop_event: threading.Event):
        self.stop_event = stop_event
        self.calls: list[str] = []

    def fetch_source(self, src) -> FetchResult:
        self.calls.append(src.source_id)
        self.stop_event.set()
        return FetchResult(src.source_id, True, articles=[], status_text="0 条")


class FetchWorkerFirstDueTests(unittest.TestCase):
    def test_first_due_registered_then_fetcher_called_when_due(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            # Settings.from_dict 会把 poll_seconds 钳位到最小 1（storage._safe_int），
            # 写 0.01 反而会回退默认 5；等待下限 max(1.0, poll_seconds)=1.0s，
            # 故写入可加载的最小值 1 以获得最快的真实轮询。
            SettingsStore(settings_path).save(make_settings(poll_seconds=1))
            registry = SourceRegistry.from_dict(single_feed_registry())
            outq: queue.Queue = queue.Queue()
            stop_event = threading.Event()
            fetcher = RecordingFetcher(stop_event)
            worker = FetchWorker(registry, settings_path, outq, stop_event,
                                 fetcher=fetcher)

            def cleanup():
                # 无论断言是否失败，都保证不遗留后台线程。
                stop_event.set()
                worker.join(JOIN_TIMEOUT)
            self.addCleanup(cleanup)

            with patch("news_sentinel.ui.random.uniform", return_value=0.01):
                worker.start()
                worker.join(JOIN_TIMEOUT)

            self.assertFalse(worker.is_alive(),
                             "首次注册 due 后到期应完成采集并退出；线程挂死说明 due 未写回")
            self.assertEqual(fetcher.calls, ["feed_one"],
                             "到期后必须实际调用 fetcher 恰好一次")

            messages = []
            while True:
                try:
                    messages.append(outq.get_nowait())
                except queue.Empty:
                    break
            status = [msg for msg in messages
                      if msg[0] == "source_status" and msg[1] == "feed_one"]
            self.assertEqual(len(status), 1, "队列应收到该来源的 source_status 消息")
            self.assertTrue(status[0][2], "成功采集应上报 ok=True 的 source_status")


class ArticleFetcher:
    """假 fetcher：返回一篇 fake Article，并在调用时置位 stop_event 让 worker 退出。"""

    def __init__(self, stop_event: threading.Event, article):
        self.stop_event = stop_event
        self.article = article
        self.calls: list[str] = []

    def fetch_source(self, src) -> FetchResult:
        self.calls.append(src.source_id)
        self.stop_event.set()
        return FetchResult(src.source_id, True, articles=[self.article], status_text="1 条")


class FakeWorkerPipeline:
    """假流水线：记录 process 收到的批次，返回空的 ProcessResult。"""

    def __init__(self):
        self.batches: list[list] = []

    def process(self, articles) -> ProcessResult:
        self.batches.append(list(articles))
        return ProcessResult()


class FakeWorkerStore:
    """假 Store：仅记录 close 是否被调用（worker 退出时必须关闭）。"""

    def __init__(self):
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FetchWorkerPipelineTests(unittest.TestCase):
    def test_pipeline_factory_runs_in_worker_thread_and_emits_pipeline_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            SettingsStore(settings_path).save(make_settings(poll_seconds=1))
            registry = SourceRegistry.from_dict(single_feed_registry())
            outq: queue.Queue = queue.Queue()
            stop_event = threading.Event()
            article = make_article("feed_one", "https://example.test/a/1", "Fake worker article")
            fetcher = ArticleFetcher(stop_event, article)
            pipeline = FakeWorkerPipeline()
            store = FakeWorkerStore()
            factory_info: dict = {"calls": 0, "thread_ident": None}

            def pipeline_factory():
                factory_info["calls"] += 1
                factory_info["thread_ident"] = threading.get_ident()
                return pipeline, store

            worker = FetchWorker(registry, settings_path, outq, stop_event,
                                 fetcher=fetcher, pipeline_factory=pipeline_factory)

            def cleanup():
                stop_event.set()
                worker.join(JOIN_TIMEOUT)
            self.addCleanup(cleanup)

            with patch("news_sentinel.ui.random.uniform", return_value=0.01):
                worker.start()
                worker.join(JOIN_TIMEOUT)

            self.assertFalse(worker.is_alive(), "worker 应在首次采集后自行退出")
            self.assertEqual(factory_info["calls"], 1, "工厂应恰好在 run() 内调用一次")
            self.assertEqual(factory_info["thread_ident"], worker.ident,
                             "工厂必须在工作线程内调用（SQLite 连接不可跨线程创建）")
            self.assertEqual(pipeline.batches, [[article]],
                             "fake pipeline.process 应收到 fetcher 返回的文章批次")
            self.assertTrue(store.closed, "worker 退出时必须关闭 worker_store")

            messages = []
            while True:
                try:
                    messages.append(outq.get_nowait())
                except queue.Empty:
                    break
            self.assertFalse([msg for msg in messages if msg[0] == "articles"],
                             "pipeline 模式下不得再入队 articles 消息")
            results = [msg for msg in messages if msg[0] == "pipeline_result"]
            self.assertEqual(len(results), 1, "队列应收到一条 pipeline_result 消息")
            self.assertIsInstance(results[0][1], ProcessResult)
            status = [msg for msg in messages
                      if msg[0] == "source_status" and msg[1] == "feed_one"]
            self.assertEqual(len(status), 1, "source_status 仍应照常上报")


class DrainQueueTests(unittest.TestCase):
    """_poll 的单轮限量消费逻辑（纯 queue，无 GUI、无网络）。"""

    def test_drain_queue_takes_at_most_limit_per_round(self):
        q: queue.Queue = queue.Queue()
        for i in range(30):
            q.put(i)
        batch = drain_queue(q, 20)
        self.assertEqual(len(batch), 20, "单轮最多取 limit 条")
        self.assertEqual(batch[0], 0)
        self.assertEqual(batch[-1], 19)
        rest = drain_queue(q, 20)
        self.assertEqual(len(rest), 10, "剩余消息留待下一轮，不被丢弃")
        self.assertEqual(drain_queue(q, 20), [])
        self.assertEqual(drain_queue(q, 0), [], "limit<=0 应取零条且不阻塞")
        self.assertEqual(drain_queue(q, -1), [])

    def test_drain_queue_on_empty_queue_returns_empty(self):
        q: queue.Queue = queue.Queue()
        self.assertEqual(drain_queue(q, 20), [])


if __name__ == "__main__":
    unittest.main()
