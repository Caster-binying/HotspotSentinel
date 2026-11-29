"""存储与设置测试：SQLite 往返、settings JSON 往返、非法值安全处理、来源配置同步。

全部使用临时目录与固定时钟，不访问网络。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from news_sentinel.models import Article
from news_sentinel.sources import default_registry_dict
from news_sentinel.storage import (Dnd, Settings, SettingsStore, Store,
                                   default_settings_dict, json_load_or, json_write)

PROJECT_ROOT = Path(__file__).resolve().parents[1]

from tests.helpers import BASE_TIME, FakeClock, make_article, make_pipeline, make_settings


class StoreRoundtripTests(unittest.TestCase):
    def test_article_and_event_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            with Store(db) as store:
                art = Article(article_id="ar-x", source_id="wire", url="https://x.example/1",
                              title="t", published_at=1.0, fetched_at=1.0, origin_id="wire",
                              origin_name="Wire", origin_grade="A")
                self.assertTrue(store.insert_article(art))
                self.assertFalse(store.insert_article(art), "URL 唯一约束必须去重")
                from news_sentinel.models import EventState
                ev = EventState(event_id="ev-x", title="t", alerted=True, last_alert_at=123.0,
                                fact_signature=("12", "6.5"), last_streams=["general"])
                store.upsert_event(ev)
                store.add_timeline("ev-x", 1.0, "event", "创建")
                store.set_source_status("wire", True, "2 条", 99.0)

            with Store(db) as store2:
                events = {e.event_id: e for e in store2.load_events()}
                self.assertIn("ev-x", events)
                loaded = events["ev-x"]
                self.assertTrue(loaded.alerted)
                self.assertEqual(loaded.last_alert_at, 123.0)
                self.assertEqual(loaded.fact_signature, ("12", "6.5"))
                self.assertEqual(loaded.last_streams, ["general"])
                self.assertEqual(store2.article_count(), 1)
                self.assertEqual(store2.load_timeline("ev-x"), [(1.0, "event", "创建")])
                statuses = store2.source_statuses()
                self.assertIn("wire", statuses)
                self.assertTrue(statuses["wire"][0])

    def test_set_event_muted_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            with Store(db) as store:
                from news_sentinel.models import EventState
                store.upsert_event(EventState(event_id="ev-m", title="m"))
                store.set_event_muted("ev-m", True)
            with Store(db) as store2:
                self.assertTrue(store2.load_events()[0].muted)

    def test_alert_pending_roundtrip(self):
        """alert_pending 经 upsert/load 往返保持（排队状态随库持久化）。"""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            with Store(db) as store:
                from news_sentinel.models import EventState
                store.upsert_event(EventState(event_id="ev-q", title="queued",
                                              alert_pending=True))
                store.upsert_event(EventState(event_id="ev-n", title="normal"))
            with Store(db) as store2:
                events = {e.event_id: e for e in store2.load_events()}
                self.assertTrue(events["ev-q"].alert_pending)
                self.assertFalse(events["ev-q"].alerted)
                self.assertIsNone(events["ev-q"].last_alert_at)
                self.assertFalse(events["ev-n"].alert_pending)

    def test_old_events_table_without_alert_pending_migrates(self):
        """旧 events 表（无 alert_pending 列）无损迁移：默认 0，旧数据保持原样。"""
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                "CREATE TABLE articles (article_id TEXT PRIMARY KEY, source_id TEXT NOT NULL,"
                " url TEXT NOT NULL UNIQUE, title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',"
                " published_at REAL NOT NULL DEFAULT 0, fetched_at REAL NOT NULL DEFAULT 0,"
                " origin_id TEXT, attribution TEXT, origin_name TEXT, origin_grade TEXT,"
                " origin_local INTEGER NOT NULL DEFAULT 0, origin_country TEXT DEFAULT '',"
                " origin_language TEXT DEFAULT '', origin_circle TEXT DEFAULT '',"
                " is_correction INTEGER NOT NULL DEFAULT 0, contradict INTEGER NOT NULL DEFAULT 0,"
                " demo INTEGER NOT NULL DEFAULT 0, language TEXT DEFAULT '', event_id TEXT);"
                "CREATE TABLE events (event_id TEXT PRIMARY KEY, title TEXT NOT NULL,"
                " summary TEXT DEFAULT '', domain TEXT DEFAULT 'general',"
                " status TEXT DEFAULT 'pending', first_seen REAL DEFAULT 0,"
                " last_update REAL DEFAULT 0, muted INTEGER DEFAULT 0,"
                " alerted INTEGER DEFAULT 0, last_alert_at REAL,"
                " last_alert_reason TEXT, last_streams TEXT DEFAULT '[]',"
                " fact_signature TEXT DEFAULT '[]', demo INTEGER DEFAULT 0,"
                " scores_h REAL DEFAULT 0, scores_i REAL DEFAULT 0, scores_r REAL DEFAULT 0);"
                "CREATE TABLE timeline (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " event_id TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL,"
                " detail TEXT DEFAULT '');"
                "CREATE TABLE source_status (source_id TEXT PRIMARY KEY, last_fetch_at REAL,"
                " ok INTEGER, detail TEXT DEFAULT '', last_success_at REAL);"
                "CREATE TABLE feedback (event_id TEXT PRIMARY KEY, value INTEGER NOT NULL,"
                " source TEXT DEFAULT '', event_tags TEXT DEFAULT '[]',"
                " created_at REAL DEFAULT 0, updated_at REAL DEFAULT 0);"
                "CREATE TABLE submissions (submission_id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " url TEXT DEFAULT '', title TEXT NOT NULL, summary TEXT DEFAULT '',"
                " submitted_at REAL DEFAULT 0, collected INTEGER DEFAULT 0,"
                " stage TEXT DEFAULT '', detail TEXT DEFAULT '', tags TEXT DEFAULT '[]',"
                " matched_event_id TEXT DEFAULT '');")
            conn.execute(
                "INSERT INTO events (event_id, title, alerted, last_alert_at,"
                " last_alert_reason, last_streams) VALUES ('ev-old', '旧事件', 1,"
                " 1700.0, 'first', '[\"general\"]')")
            conn.commit()
            conn.close()
            with Store(db_path) as store:
                events = {e.event_id: e for e in store.load_events()}
                ev = events["ev-old"]
                # 旧库历史 alerted=True 不可反推，保持原样；新列默认 0。
                self.assertTrue(ev.alerted)
                self.assertFalse(ev.alert_pending)
                self.assertEqual(ev.last_alert_at, 1700.0)
                # clear_alert_pending 只清排队标记，不动旧 alerted 历史。
                self.assertEqual(store.clear_alert_pending(), 0)
                events = {e.event_id: e for e in store.load_events()}
                self.assertTrue(events["ev-old"].alerted)
                # 新写入事件带 alert_pending 也能在该库正常往返。
                from news_sentinel.models import EventState
                store.upsert_event(EventState(event_id="ev-new", title="新事件",
                                              alert_pending=True))
            with Store(db_path) as store2:
                events = {e.event_id: e for e in store2.load_events()}
                self.assertTrue(events["ev-new"].alert_pending)
                self.assertTrue(events["ev-old"].alerted)

    def test_mark_alert_pending_and_missing_event(self):
        """mark_alert_pending 仅置 1 并返回事件是否存在。"""
        with tempfile.TemporaryDirectory() as tmp:
            from news_sentinel.models import EventState
            with Store(Path(tmp) / "t.db") as store:
                store.upsert_event(EventState(event_id="ev-a", title="a"))
                self.assertTrue(store.mark_alert_pending("ev-a"))
                self.assertTrue(store.load_events()[0].alert_pending)
                self.assertFalse(store.mark_alert_pending("ev-missing"),
                                 "事件不存在必须返回 False 且不写入")
                self.assertEqual(store.clear_alert_pending(), 1)
                self.assertFalse(store.load_events()[0].alert_pending)

    def test_mark_alert_presented_atomic_state_and_timeline(self):
        """mark_alert_presented 同事务写已推送字段 + kind='alert' timeline。"""
        with tempfile.TemporaryDirectory() as tmp:
            from news_sentinel.models import EventState
            with Store(Path(tmp) / "t.db") as store:
                store.upsert_event(EventState(event_id="ev-p", title="p",
                                              alert_pending=True))
                ok = store.mark_alert_presented(
                    "ev-p", "first", "首次达到推送条件", ["general", "interest"], 3000.0)
                self.assertTrue(ok)
                ev = store.load_events()[0]
                self.assertTrue(ev.alerted)
                self.assertFalse(ev.alert_pending)
                self.assertEqual(ev.last_alert_at, 3000.0)
                self.assertEqual(ev.last_alert_reason, "first")
                self.assertEqual(ev.last_streams, ["general", "interest"])
                timeline = store.load_timeline("ev-p")
                self.assertEqual([(k, d) for _ts, k, d in timeline],
                                 [("alert", "提醒：首次达到推送条件｜通道：全民热点、兴趣(R)")])
                # 不存在的事件：不写任何内容，返回 False。
                self.assertFalse(store.mark_alert_presented(
                    "ev-missing", "first", "首次", [], 4000.0))
                # 空通道降级文案。
                store.upsert_event(EventState(event_id="ev-s", title="s"))
                self.assertTrue(store.mark_alert_presented(
                    "ev-s", "corrected", "更正：原报道已被更正", [], 5000.0))
                timeline = store.load_timeline("ev-s")
                self.assertIn("更新提醒", timeline[0][2])
                self.assertIn("更正：原报道已被更正", timeline[0][2])

    def test_clear_alert_pending_keeps_old_alerted_history(self):
        """clear_alert_pending 只清排队标记：旧 alerted=True 历史一律保持原样。"""
        with tempfile.TemporaryDirectory() as tmp:
            from news_sentinel.models import EventState
            with Store(Path(tmp) / "t.db") as store:
                store.upsert_event(EventState(event_id="ev-h", title="历史已推送",
                                              alerted=True, last_alert_at=100.0))
                store.upsert_event(EventState(event_id="ev-q1", title="排队1",
                                              alert_pending=True))
                store.upsert_event(EventState(event_id="ev-q2", title="排队2",
                                              alert_pending=True))
                self.assertEqual(store.clear_alert_pending(), 2)
                events = {e.event_id: e for e in store.load_events()}
                self.assertTrue(events["ev-h"].alerted, "旧已推送历史不得被清除")
                self.assertEqual(events["ev-h"].last_alert_at, 100.0)
                self.assertFalse(events["ev-q1"].alert_pending)
                self.assertFalse(events["ev-q2"].alert_pending)
                self.assertEqual(store.clear_alert_pending(), 0, "二次清理返回 0")


class SettingsTests(unittest.TestCase):
    def test_json_roundtrip(self):
        settings = Settings()
        settings.global_paused = True
        settings.general_enabled = False
        settings.interests["ai"] = False
        settings.thresholds = {"H_push": 80.0, "I_push": 85.0}
        settings.auto_hide_seconds = 20
        settings.dnd = Dnd(True, "01:30", "06:00")
        settings.fetch_minutes = {"S": 5, "A": 9, "B": 30}
        settings.poll_seconds = 7
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            store = SettingsStore(path)
            store.save(settings)
            loaded = store.load()
            self.assertEqual(loaded.to_dict(), settings.to_dict())
            self.assertEqual(loaded.fetch_minutes, {"S": 5, "A": 9, "B": 30})
            self.assertEqual(loaded.dnd.start, "01:30")
            self.assertTrue(loaded.dnd.enabled)

    def test_invalid_values_are_safe(self):
        raw = {
            "thresholds": {"H_push": "not-a-number", "I_push": 90, "R_push": True,
                           "cooldown_minutes": [1, 2]},
            "auto_hide_seconds": "oops",
            "poll_seconds": None,
            "fetch_minutes": {"S": -5, "A": "fast", "B": 12, "C": 99},
            "dnd": {"enabled": True, "start": "bad", "end": "07:00"},
            "interests": {"ai": "no"},
        }
        st = Settings.from_dict(raw)
        self.assertEqual(st.thresholds, {"I_push": 90.0}, "仅数字阈值被接受")
        self.assertEqual(st.auto_hide_seconds, 12, "非法值回退默认")
        self.assertEqual(st.poll_seconds, 5)
        self.assertEqual(st.fetch_minutes, {"S": 6, "A": 10, "B": 12},
                         "采集分钟只接受正数")
        self.assertEqual(st.dnd.start, "bad", "DND 文本保留，由解析侧安全禁用")

    def test_json_load_or_returns_default_on_corrupt_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text("{not valid json", encoding="utf-8")
            data = json_load_or(path, default_settings_dict)
            self.assertEqual(data, default_settings_dict())

    def test_default_settings_dict_matches_settings_default(self):
        self.assertEqual(default_settings_dict(), Settings().to_dict())


class DndSafetyTests(unittest.TestCase):
    def test_invalid_dnd_time_disables_dnd_without_crash(self):
        settings = make_settings(dnd=Dnd(True, "25:99", "07:00"))
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / "t.db") as store:
            pipe = make_pipeline(store, FakeClock(), settings=settings)
            art = make_article("wire", "https://t.test/dnd/1",
                               "Major port expansion plan approved for test bay",
                               "The port authority approved the plan.",
                               published_at=BASE_TIME - 60)
            result = pipe.process([art], origin_map={})  # 不得抛异常
            self.assertEqual(result.accepted, 1)

    def test_valid_dnd_suppresses_alert(self):
        # 用本地当前时刻构造一个必然覆盖现在的 DND 区间（提前 1 小时开始，延后 1 小时结束）
        import datetime
        now_local = datetime.datetime.now()
        start = f"{(now_local.hour - 1) % 24:02d}:{now_local.minute:02d}"
        end = f"{(now_local.hour + 1) % 24:02d}:{(now_local.minute + 2) % 60:02d}"
        settings = make_settings(dnd=Dnd(True, start, end))
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / "t.db") as store:
            pipe = make_pipeline(store, FakeClock(), settings=settings)
            art = make_article(
                "s_official", "https://t.test/dnd/2",
                "Test central bank announces emergency 50 basis point rate cut, suspends trading in stock markets",
                "The test central bank suspended trading in stock markets.",
                published_at=BASE_TIME - 60)
            result = pipe.process([art])
            self.assertEqual(len(result.alerts), 0, "免打扰时段内不得弹窗")
            self.assertEqual(store.article_count(), 1, "但文章照常入库")


class StorePragmaTests(unittest.TestCase):
    """连接级并发配置：busy_timeout / WAL / synchronous 设置安全（含 :memory:）。"""

    def test_file_store_sets_busy_timeout_and_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            with Store(db) as store:
                timeout = store.conn.execute("PRAGMA busy_timeout").fetchone()[0]
                self.assertEqual(timeout, 10000, "busy_timeout 必须设置为 10000ms")
                mode = store.conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal", "文件库应启用 WAL")
                # PRAGMA 之后常规读写不受影响
                art = Article(article_id="ar-p", source_id="wire", url="https://x/p/1",
                              title="t", published_at=1.0, fetched_at=1.0)
                self.assertTrue(store.insert_article(art))

    def test_memory_store_is_safe_without_wal(self):
        # :memory: 不支持 WAL（journal_mode 保持 memory），配置过程不得抛异常。
        with Store(":memory:") as store:
            timeout = store.conn.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(timeout, 10000)
            mode = store.conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertIn(str(mode).lower(), ("memory", "wal"))
            art = Article(article_id="ar-m", source_id="wire", url="https://x/m/1",
                          title="t", published_at=1.0, fetched_at=1.0)
            self.assertTrue(store.insert_article(art))
            self.assertEqual(store.article_count(), 1)

    def test_two_connections_concurrent_writes_do_not_error(self):
        # 模拟 UI 连接与后台 worker 连接并发写同一文件库：busy_timeout 下
        # 两个连接的写入都应成功（等待而非 "database is locked" 崩溃）。
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            with Store(db) as ui_store, Store(db) as worker_store:
                for i in range(5):
                    art = Article(article_id=f"ar-c{i}", source_id="wire",
                                  url=f"https://x/c/{i}", title="t",
                                  published_at=1.0, fetched_at=1.0)
                    self.assertTrue(worker_store.insert_article(art))
                    ui_store.set_source_status("wire", True, f"{i} 条", float(i))
                self.assertEqual(worker_store.article_count(), 5)
                self.assertTrue(ui_store.source_statuses()["wire"][0])


class SourceConfigTests(unittest.TestCase):
    def test_builtin_registry_matches_sources_json(self):
        path = PROJECT_ROOT / "data" / "sources.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(default_registry_dict(), data,
                         "内置 default_registry_dict 必须与 data/sources.json 同步")

    def test_configured_feeds_marked_unverified(self):
        registry_data = default_registry_dict()
        for item in registry_data["sources"]:
            feed = item.get("feed") or {}
            if feed.get("url"):
                self.assertIsNone(feed.get("available"),
                                  f"{item['source_id']} 已配置 feed 不得预先宣称 available=true")
                self.assertEqual(feed.get("status"), "configured_unverified")

    def test_organization_ids_present(self):
        registry_data = default_registry_dict()
        org_by_id = {s["source_id"]: s.get("organization_id") for s in registry_data["sources"]}
        self.assertEqual(org_by_id["bbc_news"], "bbc")
        self.assertEqual(org_by_id["bbc_world"], "bbc")
        self.assertEqual(org_by_id["bbc_technology"], "bbc")
        self.assertEqual(org_by_id["npr_news"], "npr")
        self.assertEqual(org_by_id["npr_technology"], "npr")
        self.assertIsNone(org_by_id.get("reuters"))


if __name__ == "__main__":
    unittest.main()
