"""本地持久化：SQLite 事件/文章库 + settings.json 用户设置。

- URL 唯一约束实现文章去重。
- 事件的提醒状态（alerted / alert_pending / last_alert_at / muted）随库持久化，
  重启后仍有效；alerted 只在实际展示成功后写入（mark_alert_presented）。
- settings.json 支持阈值覆盖，保存后立即（评分侧）或下一轮（采集侧）生效。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from .model_client import ModelConfig
from .models import Article, EventState, STREAM_LABELS
from .theme import DEFAULT_THEME_COLOR, normalize_color

log = logging.getLogger("news_sentinel.storage")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS articles (
    article_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    published_at REAL NOT NULL DEFAULT 0,
    fetched_at REAL NOT NULL DEFAULT 0,
    origin_id TEXT,
    attribution TEXT,
    origin_name TEXT,
    origin_grade TEXT,
    origin_local INTEGER NOT NULL DEFAULT 0,
    origin_country TEXT DEFAULT '',
    origin_language TEXT DEFAULT '',
    origin_circle TEXT DEFAULT '',
    is_correction INTEGER NOT NULL DEFAULT 0,
    contradict INTEGER NOT NULL DEFAULT 0,
    demo INTEGER NOT NULL DEFAULT 0,
    language TEXT DEFAULT '',
    event_id TEXT
);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT DEFAULT '',
    domain TEXT DEFAULT 'general',
    status TEXT DEFAULT 'pending',
    first_seen REAL DEFAULT 0,
    last_update REAL DEFAULT 0,
    muted INTEGER DEFAULT 0,
    alerted INTEGER DEFAULT 0,
    alert_pending INTEGER NOT NULL DEFAULT 0,
    last_alert_at REAL,
    last_alert_reason TEXT,
    last_streams TEXT DEFAULT '[]',
    fact_signature TEXT DEFAULT '[]',
    demo INTEGER DEFAULT 0,
    scores_h REAL DEFAULT 0,
    scores_i REAL DEFAULT 0,
    scores_r REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS source_status (
    source_id TEXT PRIMARY KEY,
    last_fetch_at REAL,
    ok INTEGER,
    detail TEXT DEFAULT '',
    last_success_at REAL
);
CREATE TABLE IF NOT EXISTS feedback (
    event_id TEXT PRIMARY KEY,
    value INTEGER NOT NULL,
    source TEXT DEFAULT '',
    event_tags TEXT DEFAULT '[]',
    created_at REAL DEFAULT 0,
    updated_at REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS submissions (
    submission_id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT DEFAULT '',
    title TEXT NOT NULL,
    summary TEXT DEFAULT '',
    submitted_at REAL DEFAULT 0,
    collected INTEGER DEFAULT 0,
    stage TEXT DEFAULT '',
    detail TEXT DEFAULT '',
    tags TEXT DEFAULT '[]',
    matched_event_id TEXT DEFAULT ''
);
"""

# 事件表新增列（个性化改造）：事件标签（规范化 canonical id 列表）与打标重试次数；
# alert_pending 为“已通过评审、等待实际展示”的排队标记（弹出成功后由
# mark_alert_presented 清零并写 alerted，绝不提前计入已推送）。
# 旧库经 PRAGMA table_info 检测后 ALTER TABLE 补列，缺一不可。
_EVENT_MIGRATION_COLUMNS = (
    ("tags", "TEXT DEFAULT '[]'"),
    ("tag_attempts", "INTEGER DEFAULT 0"),
    ("alert_pending", "INTEGER NOT NULL DEFAULT 0"),
)

# 提交表新增列（联网补缺审计字段，只能追加，前 10 列语义与顺序不变）：
# resolved_* 为找回网页的真实信息；site_name 为媒体名；match_method 记录
# direct_fetch / title_search_model / title_search_fallback 等；source_id 为
# 动态来源 ID（web_ 前缀）。旧库无损迁移，缺列按 PRAGMA 检测后 ALTER 补齐。
_SUBMISSION_MIGRATION_COLUMNS = (
    ("resolved_url", "TEXT DEFAULT ''"),
    ("resolved_title", "TEXT DEFAULT ''"),
    ("resolved_summary", "TEXT DEFAULT ''"),
    ("site_name", "TEXT DEFAULT ''"),
    ("match_method", "TEXT DEFAULT ''"),
    ("source_id", "TEXT DEFAULT ''"),
)


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path)
        self._configure_connection()
        self.conn.executescript(_SCHEMA)
        self._migrate_columns()
        self.conn.commit()

    def _migrate_columns(self) -> None:
        """旧库平滑升级：events 表补个性化列、submissions 表补联网补缺审计列；
        失败只记录，不阻塞启动。"""
        try:
            cols = {row[1] for row in self.conn.execute("PRAGMA table_info(events)")}
            for name, decl in _EVENT_MIGRATION_COLUMNS:
                if name not in cols:
                    self.conn.execute(f"ALTER TABLE events ADD COLUMN {name} {decl}")
        except sqlite3.Error as exc:  # pragma: no cover - 仅异常库状态触发
            try:
                log.warning("events 表个性化列迁移失败（忽略）: %s", exc)
            except Exception:
                pass
        try:
            cols = {row[1] for row in self.conn.execute("PRAGMA table_info(submissions)")}
            for name, decl in _SUBMISSION_MIGRATION_COLUMNS:
                if name not in cols:
                    self.conn.execute(f"ALTER TABLE submissions ADD COLUMN {name} {decl}")
        except sqlite3.Error as exc:  # pragma: no cover - 仅异常库状态触发
            try:
                log.warning("submissions 表审计列迁移失败（忽略）: %s", exc)
            except Exception:
                pass

    def _configure_connection(self) -> None:
        """后台 worker 写事件时，UI 独立连接读历史/写状态不轻易互相锁死。

        busy_timeout 让写锁冲突时等待而非立刻报 "database is locked"；WAL 允许
        读写并发。:memory:（测试）不支持 WAL，失败安全忽略，不影响其余 PRAGMA。
        """
        self.conn.execute("PRAGMA busy_timeout=10000")
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        try:
            self.conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            pass

    def close(self) -> None:
        try:
            self.conn.commit()
            self.conn.close()
        except sqlite3.Error:
            pass

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ---- articles ----
    def insert_article(self, a: Article) -> bool:
        """按 URL 去重；新插入返回 True，重复返回 False。"""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO articles (article_id, source_id, url, title, summary, published_at,"
            " fetched_at, origin_id, attribution, origin_name, origin_grade, origin_local,"
            " origin_country, origin_language, origin_circle, is_correction, contradict, demo, language)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (a.article_id, a.source_id, a.url, a.title, a.summary, a.published_at, a.fetched_at,
             a.origin_id, a.attribution, a.origin_name, a.origin_grade, int(a.origin_local),
             a.origin_country, a.origin_language, a.origin_circle,
             int(a.is_correction), int(a.contradict), int(a.demo), a.language),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def attach_event(self, article_id: str, event_id: str) -> None:
        self.conn.execute("UPDATE articles SET event_id=? WHERE article_id=?", (event_id, article_id))
        self.conn.commit()

    def article_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]

    # ---- events ----
    def upsert_event(self, ev: EventState) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO events (event_id, title, summary, domain, status, first_seen,"
            " last_update, muted, alerted, alert_pending, last_alert_at, last_alert_reason,"
            " last_streams, fact_signature, demo, scores_h, scores_i, scores_r, tags, tag_attempts)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ev.event_id, ev.title, ev.summary, ev.domain, ev.status, ev.first_seen, ev.last_update,
             int(ev.muted), int(ev.alerted), int(ev.alert_pending), ev.last_alert_at,
             ev.last_alert_reason,
             json.dumps(list(ev.last_streams)), json.dumps(list(ev.fact_signature)), int(ev.demo),
             ev.scores_h, ev.scores_i, ev.scores_r,
             json.dumps(list(ev.tags)), int(ev.tag_attempts)),
        )
        self.conn.commit()

    def load_events(self) -> list[EventState]:
        rows = self.conn.execute("SELECT * FROM events ORDER BY first_seen").fetchall()
        cols = [d[0] for d in self.conn.execute("SELECT * FROM events LIMIT 0").description]
        events: dict[str, EventState] = {}
        for row in rows:
            rec = dict(zip(cols, row))
            try:
                tags = json.loads(rec.get("tags") or "[]")
            except (json.JSONDecodeError, TypeError):
                tags = []
            if not isinstance(tags, list):
                tags = []
            ev = EventState(
                event_id=rec["event_id"], title=rec["title"], summary=rec["summary"],
                domain=rec["domain"], status=rec["status"],
                first_seen=rec["first_seen"], last_update=rec["last_update"],
                muted=bool(rec["muted"]), alerted=bool(rec["alerted"]),
                alert_pending=bool(rec.get("alert_pending") or 0),
                last_alert_at=rec["last_alert_at"], last_alert_reason=rec["last_alert_reason"],
                last_streams=json.loads(rec["last_streams"] or "[]"),
                fact_signature=tuple(json.loads(rec["fact_signature"] or "[]")),
                demo=bool(rec["demo"]),
                scores_h=rec["scores_h"], scores_i=rec["scores_i"], scores_r=rec["scores_r"],
                tags=[str(t) for t in tags],
                tag_attempts=int(rec.get("tag_attempts") or 0),
            )
            events[ev.event_id] = ev
        article_cols = [d[0] for d in self.conn.execute(
            "SELECT * FROM articles LIMIT 0").description]
        for row in self.conn.execute(
                "SELECT * FROM articles WHERE event_id IS NOT NULL ORDER BY published_at"):
            rec = dict(zip(article_cols, row))
            ev = events.get(rec["event_id"])
            if ev is None:
                continue
            ev.articles.append(Article(
                article_id=rec["article_id"], source_id=rec["source_id"], url=rec["url"],
                title=rec["title"], summary=rec["summary"], published_at=rec["published_at"],
                fetched_at=rec["fetched_at"], origin_id=rec["origin_id"], attribution=rec["attribution"],
                origin_name=rec["origin_name"], origin_grade=rec["origin_grade"],
                origin_local=bool(rec["origin_local"]), origin_country=rec["origin_country"],
                origin_language=rec["origin_language"], origin_circle=rec["origin_circle"],
                is_correction=bool(rec["is_correction"]), contradict=bool(rec["contradict"]),
                demo=bool(rec["demo"]), language=rec["language"],
            ))
        return list(events.values())

    def set_event_muted(self, event_id: str, muted: bool) -> None:
        self.conn.execute("UPDATE events SET muted=? WHERE event_id=?", (int(muted), event_id))
        self.conn.commit()

    # ---- 提醒排队/实际展示（原子状态方法，避免 load→upsert 整事件覆盖并发写入）----
    def mark_alert_pending(self, event_id: str) -> bool:
        """标记事件“已通过评审、进入推送队列等待展示”：仅 UPDATE alert_pending=1。

        不触碰 alerted / last_alert_* / timeline；返回事件是否存在。
        界面在把 Alert 放入展示队列前调用，绝不提前写已推送。
        """
        cur = self.conn.execute(
            "UPDATE events SET alert_pending=1 WHERE event_id=?", (event_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def mark_alert_presented(self, event_id: str, reason_key: str | None,
                             reason_text: str, streams: list, now: float) -> bool:
        """实际展示成功后的原子提交：写已推送状态 + 实际展示 timeline（同一事务）。

        仅更新 alerted=1、alert_pending=0、last_alert_at=now、last_alert_reason、
        last_streams，并同事务插入 timeline kind='alert'（含 reason_text 与通道），
        提交后返回事件是否存在；事件不存在时不写任何内容、返回 False。
        绝不改写核验状态/评分/文章，绝不伪造展示时间。
        """
        stream_list = [str(s) for s in (streams or [])]
        stream_text = "、".join(STREAM_LABELS.get(s, s) for s in stream_list) or "更新提醒"
        detail = f"提醒：{reason_text}｜通道：{stream_text}"
        try:
            with self.conn:
                cur = self.conn.execute(
                    "UPDATE events SET alerted=1, alert_pending=0, last_alert_at=?,"
                    " last_alert_reason=?, last_streams=? WHERE event_id=?",
                    (float(now), reason_key, json.dumps(stream_list), event_id))
                if cur.rowcount == 0:
                    return False
                self.conn.execute(
                    "INSERT INTO timeline (event_id, ts, kind, detail) VALUES (?,?,?,?)",
                    (event_id, float(now), "alert", detail))
        except sqlite3.Error:
            log.exception("提交实际展示状态失败（event_id=%s）", event_id)
            raise
        return True

    def clear_alert_pending(self) -> int:
        """启动时清理上次异常退出遗留的全部 pending 标记，返回清理条数。

        只清 alert_pending=1 的排队标记（这些事件从未实际展示，重启后允许
        按正常规则重新提醒）；旧版 alerted=True 的历史不可反推，一律保持原样。
        """
        cur = self.conn.execute(
            "UPDATE events SET alert_pending=0 WHERE alert_pending=1")
        self.conn.commit()
        return int(cur.rowcount or 0)

    def reset_tag_attempts(self) -> int:
        """仅把无标签事件的 tag_attempts 重置为 0（配置恢复后的历史补标准备）。

        模型配置从故障/缺失恢复为有效后调用：此前因打标失败耗尽重试次数的
        历史事件重新获得补标机会。已带标签的事件不动；偏好/反馈记录不受影响。
        返回被重置的事件数。
        """
        cur = self.conn.execute(
            "UPDATE events SET tag_attempts=0"
            " WHERE COALESCE(tags, '[]') IN ('[]', '') AND tag_attempts <> 0")
        self.conn.commit()
        return int(cur.rowcount or 0)

    # ---- timeline ----
    def add_timeline(self, event_id: str, ts: float, kind: str, detail: str = "") -> None:
        self.conn.execute("INSERT INTO timeline (event_id, ts, kind, detail) VALUES (?,?,?,?)",
                          (event_id, ts, kind, detail))
        self.conn.commit()

    def load_timeline(self, event_id: str) -> list[tuple[float, str, str]]:
        return [(r[0], r[1], r[2]) for r in self.conn.execute(
            "SELECT ts, kind, detail FROM timeline WHERE event_id=? ORDER BY id", (event_id,))]

    # ---- source status ----
    def set_source_status(self, source_id: str, ok: bool, detail: str, now: float) -> None:
        self.conn.execute(
            "INSERT INTO source_status (source_id, last_fetch_at, ok, detail, last_success_at)"
            " VALUES (?,?,?,?,?)"
            " ON CONFLICT(source_id) DO UPDATE SET last_fetch_at=excluded.last_fetch_at,"
            " ok=excluded.ok, detail=excluded.detail,"
            " last_success_at=CASE WHEN excluded.ok=1 THEN excluded.last_fetch_at ELSE source_status.last_success_at END",
            (source_id, now, int(ok), detail, now if ok else None),
        )
        self.conn.commit()

    def source_statuses(self) -> dict[str, tuple]:
        return {r[0]: (bool(r[1]), r[2], r[3]) for r in self.conn.execute(
            "SELECT source_id, ok, detail, last_success_at FROM source_status")}

    # ---- 偏好反馈（个性化） ----
    def set_feedback(self, event_id: str, value: int | None, tags: list[str],
                     source: str = "", now: float = 0.0) -> None:
        """记录/切换/撤销一个事件的显式偏好。

        每个事件只保留一行当前值：+1 喜欢、-1 不感兴趣、None 撤销（删行）。
        切换或撤销不会重复累计；event_tags 为反馈发生时该事件的标签快照，
        供偏好重算与审计。事件标签为空时反馈仅作用于该事件，不影响标签权重。
        """
        ts = float(now) or time.time()
        if value is None:
            self.conn.execute("DELETE FROM feedback WHERE event_id=?", (event_id,))
            self.conn.commit()
            return
        value = 1 if value > 0 else -1
        self.conn.execute(
            "INSERT INTO feedback (event_id, value, source, event_tags, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(event_id) DO UPDATE SET value=excluded.value, source=excluded.source,"
            " event_tags=excluded.event_tags, updated_at=excluded.updated_at",
            (event_id, value, source, json.dumps([str(t) for t in tags or []]), ts, ts),
        )
        self.conn.commit()

    def get_feedback(self, event_id: str) -> tuple[int, list[str]] | None:
        """返回 (value, tags)；无记录返回 None。"""
        row = self.conn.execute(
            "SELECT value, event_tags FROM feedback WHERE event_id=?", (event_id,)).fetchone()
        if row is None:
            return None
        try:
            tags = json.loads(row[1] or "[]")
        except (json.JSONDecodeError, TypeError):
            tags = []
        return (int(row[0]), [str(t) for t in tags] if isinstance(tags, list) else [])

    def feedback_rows(self) -> list[tuple[int, str, int, list[str], float]]:
        """全部反馈记录（插入序），供偏好权重确定性重算。"""
        out = []
        for row in self.conn.execute(
                "SELECT rowid, event_id, value, event_tags, updated_at FROM feedback ORDER BY rowid"):
            try:
                tags = json.loads(row[3] or "[]")
            except (json.JSONDecodeError, TypeError):
                tags = []
            out.append((int(row[0]), str(row[1]), int(row[2]),
                        [str(t) for t in tags] if isinstance(tags, list) else [],
                        float(row[4] or 0.0)))
        return out

    # ---- 漏推提交（个性化） ----
    def add_submission(self, url: str, title: str, summary: str, now: float) -> int:
        cur = self.conn.execute(
            "INSERT INTO submissions (url, title, summary, submitted_at) VALUES (?,?,?,?)",
            (url or "", title or "", summary or "", float(now)))
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def set_submission_analysis(self, submission_id: int, collected: bool, stage: str,
                                detail: str, tags: list[str],
                                matched_event_id: str = "") -> None:
        self.conn.execute(
            "UPDATE submissions SET collected=?, stage=?, detail=?, tags=?, matched_event_id=?"
            " WHERE submission_id=?",
            (int(collected), stage, detail,
             json.dumps([str(t) for t in tags or []]), matched_event_id, int(submission_id)),
        )
        self.conn.commit()

    def set_submission_resolution(self, submission_id: int, resolved_url: str,
                                  resolved_title: str, resolved_summary: str,
                                  site_name: str, match_method: str,
                                  source_id: str) -> None:
        """联网补缺成功后追加找回网页的审计信息（不触碰前 10 列的既有语义）。"""
        self.conn.execute(
            "UPDATE submissions SET resolved_url=?, resolved_title=?, resolved_summary=?,"
            " site_name=?, match_method=?, source_id=? WHERE submission_id=?",
            (resolved_url or "", resolved_title or "", resolved_summary or "",
             site_name or "", match_method or "", source_id or "", int(submission_id)),
        )
        self.conn.commit()

    def get_submission(self, submission_id: int) -> tuple | None:
        """按 ID 取单条提交记录（tuple 结构与 submission_rows 行一致）；无则 None。"""
        rows = [r for r in self.submission_rows()
                if r[0] == int(submission_id)]
        return rows[0] if rows else None

    def submission_rows(self) -> list[tuple]:
        """全部漏推提交记录（插入序）。前 10 列保持既有顺序与语义：
        (id, url, title, summary, submitted_at, collected, stage, detail, tags,
         matched_event_id)；之后为联网补缺审计字段：resolved_url,
         resolved_title, resolved_summary, site_name, match_method, source_id。"""
        out = []
        for row in self.conn.execute(
                "SELECT submission_id, url, title, summary, submitted_at, collected, stage,"
                " detail, tags, matched_event_id, resolved_url, resolved_title,"
                " resolved_summary, site_name, match_method, source_id"
                " FROM submissions ORDER BY submission_id"):
            try:
                tags = json.loads(row[8] or "[]")
            except (json.JSONDecodeError, TypeError):
                tags = []
            out.append((int(row[0]), str(row[1]), str(row[2]), str(row[3]), float(row[4] or 0.0),
                        bool(row[5]), str(row[6] or ""), str(row[7] or ""),
                        [str(t) for t in tags] if isinstance(tags, list) else [],
                        str(row[9] or ""),
                        str(row[10] or ""), str(row[11] or ""), str(row[12] or ""),
                        str(row[13] or ""), str(row[14] or ""), str(row[15] or "")))
        return out

    def find_event_id_by_url(self, url: str) -> str | None:
        """按 URL 查找已收录文章所属事件（漏推分析用）；未收录返回 None。"""
        if not url:
            return None
        row = self.conn.execute(
            "SELECT event_id FROM articles WHERE url=? LIMIT 1", (url,)).fetchone()
        return str(row[0]) if row and row[0] else None

    # ---- history ----
    def clear_history(self) -> None:
        self.conn.execute("DELETE FROM articles")
        self.conn.execute("DELETE FROM events")
        self.conn.execute("DELETE FROM timeline")
        self.conn.commit()


@dataclass
class Dnd:
    enabled: bool = False
    start: str = "23:00"
    end: str = "07:00"


@dataclass
class Settings:
    """用户设置；thresholds 为对 scoring.json 阈值的用户覆盖。

    deepseek_api_key 为 v0.1 遗留字段：仅在读取旧 settings.json 时用于迁移到
    model.api_key（DeepSeek 为默认预设之一），保存时不再写出。
    interests 为旧版固定领域开关，仅为旧 settings.json 升级兼容保留：
    新安装默认 {}（无任何预置兴趣，兴趣全部来自用户在向导中自填的种子标签
    与后续标签操作）；旧文件中已有的 interests 仍逐项读取，绝不清空老用户
    的既有选择。
    model 为通用模型服务配置（OpenAI 兼容；provider/base_url/model/api_key），
    与标签、偏好等本地数据解耦——更换模型服务不影响既有数据。
    personalization_initialized 表示用户是否已完成个性化初始化（模型选择 +
    初始兴趣域确认）；未完成时首次启动进入初始化向导。
    """

    general_enabled: bool = True
    # 新用户零预置兴趣：默认 {}，不再种子 AI/雷达/军事/政治旧领域。
    interests: dict = field(default_factory=dict)
    global_paused: bool = False
    thresholds: dict = field(default_factory=dict)
    auto_hide_seconds: int = 12
    dnd: Dnd = field(default_factory=Dnd)
    fetch_minutes: dict = field(default_factory=lambda: {"S": 6, "A": 10, "B": 15})
    poll_seconds: int = 5
    deepseek_api_key: str = ""
    model: dict = field(default_factory=lambda: ModelConfig().to_dict())
    personalization_initialized: bool = False
    # 界面主题颜色（#RRGGBB）；默认砖红色，用户未自定义时界面行为与旧版一致。
    theme_color: str = DEFAULT_THEME_COLOR

    def to_dict(self) -> dict:
        return {
            "general_enabled": self.general_enabled,
            "interests": dict(self.interests),
            "global_paused": self.global_paused,
            "thresholds": dict(self.thresholds),
            "auto_hide_seconds": self.auto_hide_seconds,
            "dnd": {"enabled": self.dnd.enabled, "start": self.dnd.start, "end": self.dnd.end},
            "fetch_minutes": dict(self.fetch_minutes),
            "poll_seconds": self.poll_seconds,
            "model": ModelConfig.from_dict(self.model).to_dict(),
            "personalization_initialized": self.personalization_initialized,
            "theme_color": normalize_color(self.theme_color),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        st = cls()
        if not isinstance(data, dict):
            return st
        st.general_enabled = bool(data.get("general_enabled", st.general_enabled))
        interests = data.get("interests")
        if isinstance(interests, dict):
            for k, v in interests.items():
                st.interests[k] = bool(v)
        st.global_paused = bool(data.get("global_paused", False))
        thresholds = data.get("thresholds")
        if isinstance(thresholds, dict):
            # 只接受数字阈值；字符串/布尔等非法值安全忽略，避免比较时崩溃。
            for k, v in thresholds.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    continue
                st.thresholds[str(k)] = float(v)
        st.auto_hide_seconds = _safe_int(data.get("auto_hide_seconds"), st.auto_hide_seconds,
                                         minimum=3)
        dnd = data.get("dnd")
        if isinstance(dnd, dict):
            st.dnd = Dnd(bool(dnd.get("enabled", False)),
                         str(dnd.get("start", st.dnd.start)), str(dnd.get("end", st.dnd.end)))
        fm = data.get("fetch_minutes")
        if isinstance(fm, dict):
            # 采集分钟数只接受 S/A/B 的正数；非法值回退到当前默认。
            for k, v in fm.items():
                if k not in ("S", "A", "B"):
                    continue
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                    continue
                st.fetch_minutes[k] = int(v) if float(v) == int(v) else float(v)
        st.poll_seconds = _safe_int(data.get("poll_seconds"), st.poll_seconds, minimum=1)
        # 旧版迁移：deepseek_api_key → model.api_key（仅当 model 未显式保存时）。
        legacy_key = data.get("deepseek_api_key", "")
        if isinstance(legacy_key, str) and legacy_key.strip():
            st.deepseek_api_key = legacy_key.strip()
        if "model" in data:
            st.model = ModelConfig.from_dict(data.get("model")).to_dict()
            if not st.model.get("api_key") and st.deepseek_api_key:
                st.model["api_key"] = st.deepseek_api_key
        else:
            st.model = ModelConfig(provider="deepseek", base_url="",
                                   model="", api_key=st.deepseek_api_key).to_dict()
        st.personalization_initialized = bool(data.get("personalization_initialized", False))
        # 旧设置文件无 theme_color 时得到默认砖红色；非法值同样安全回退。
        st.theme_color = normalize_color(data.get("theme_color"), default=st.theme_color)
        return st


def _safe_int(value, default: int, minimum: int | None = None) -> int:
    """非法整数输入回退默认值（不得让设置加载崩溃）。"""
    try:
        iv = int(value)
    except (TypeError, ValueError):
        return default
    if minimum is not None and iv < minimum:
        return default
    return iv


def default_settings_dict() -> dict:
    return Settings().to_dict()


def json_load_or(path: str | Path, default_factory):
    path = Path(path)
    if not path.exists():
        return default_factory()
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default_factory()


def json_write(path: str | Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


class SettingsStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> Settings:
        return Settings.from_dict(json_load_or(self.path, default_settings_dict))

    def save(self, settings: Settings) -> None:
        json_write(self.path, settings.to_dict())
