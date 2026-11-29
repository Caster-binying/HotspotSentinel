"""热点哨兵命令行入口。

用法（在脚本目录执行，或使用 run.bat）：
    python app.py              默认：后台托盘模式，仅驻留系统托盘（不自动打开主窗口）
    python app.py --tray       同默认：托盘后台驻留；托盘不可用时自动回退边缘入口
    python app.py --window     旧桌面调试模式：显示右上角边缘入口并自动打开历史
                               主窗口（仅供调试；与 --tray 互斥，不得同时使用）
    python app.py --demo       虚构演示：离线处理 data/demo_articles.json 并打印结果
    python app.py --once       单次真实采集处理并退出（提醒经在线翻译后打印，失败回退原文）
    python app.py --self-test  无 GUI 确定性烟雾测试
    python app.py --ui-smoke   开发者选项：按当前模式短暂启动 GUI 后 3000ms 自动
                               退出（默认托盘形态，不开历史窗口；可与 --tray 同用）
    python app.py --version    输出版本号（news_sentinel.version）后正常退出
    python -m unittest discover -s tests -v   完整自动化测试
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
import urllib.error
from pathlib import Path

def _runtime_base_dir() -> Path:
    """运行目录判定（可测试）：frozen（PyInstaller 打包 exe）时使用 exe 所在
    目录，保证 exe 旁 data/ 可写且重启持久；源码运行时保持本文件所在目录。
    PyInstaller onefile 的临时解包目录（sys._MEIPASS）只用于代码与随包资源
    （如托盘图标、公开虚构演示数据），绝不存放用户数据。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_DIR = _runtime_base_dir()
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from news_sentinel import models as m
from news_sentinel.feed import FeedFetcher
from news_sentinel.models import parse_iso8601
from news_sentinel.pipeline import Pipeline
from news_sentinel.scoring import Scorer, default_scoring_dict
from news_sentinel.sources import SourceRegistry, default_registry_dict
from news_sentinel.storage import (SettingsStore, Store, default_settings_dict,
                                   json_load_or, json_write)
from news_sentinel.translation import AlertTranslator, TRANSLATION_STATUS_LABELS
from news_sentinel.version import __version__ as APP_VERSION

DATA_DIR = BASE_DIR / "data"


def _demo_articles_path() -> Path:
    """公开虚构演示数据路径（可测试）：随包分发，与用户数据目录无关。

    frozen（onefile）时该文件由 spec 打包进 exe，从临时解包目录
    sys._MEIPASS/data/demo_articles.json 读取；源码运行仍用
    DATA_DIR/data/demo_articles.json。仅改变演示资源定位，
    不影响 BASE_DIR/DATA_DIR 的用户数据路径。
    """
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", "")) / "data" / "demo_articles.json"
    return DATA_DIR / "demo_articles.json"


def _apply_demo_interest_domains(settings) -> None:
    """演示确定性设置（只改内存副本，绝不写用户的 settings.json）。

    v1.0.3 两条判决通道下，演示第 5 批「AI 联合判决事件」的联合通道要求
    I>=80 且 R>=70；演示流水线未接入个性化 relevance（旧版行为），R 由旧版
    固定领域评分给出，需启用 ai 领域才能达到 R 阈值。而产品约定新安装
    interests={}（零预置兴趣，见 tests/test_default_interests）。若直接使用
    用户/默认设置，--demo 与 --self-test 的输出会随 settings.json 变化、干净
    安装下联合推送缺失；此处启用全部旧版兴趣域，与单元测试工厂
    tests.helpers.make_settings 同口径，保证演示结果确定。
    """
    for domain in m.INTEREST_DOMAINS:
        settings.interests[domain] = True

# 单实例锁：GUI 模式绑定本地回环端口；进程退出（含异常退出）时由操作系统自动释放。
_INSTANCE_ADDR = ("127.0.0.1", 47470)


def _acquire_instance_lock():
    """尝试绑定单实例端口；被占用（含其他程序占用）时返回 None。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(_INSTANCE_ADDR)
        return sock
    except OSError:
        try:
            sock.close()
        except OSError:
            pass
        return None


def _setup_stdout() -> None:
    try:
        # pythonw.exe（无控制台）下 sys.stdout/stderr 为 None，重定向到空设备避免崩溃。
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        if sys.stderr is None:
            sys.stderr = open(os.devnull, "w", encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def ensure_data_files(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    for name, factory in (
        ("sources.json", default_registry_dict),
        ("scoring.json", default_scoring_dict),
        ("settings.json", default_settings_dict),
    ):
        path = data_dir / name
        if not path.exists():
            json_write(path, factory())


def load_components(data_dir: Path):
    """加载注册表 / 评分器 / 设置存储。

    注册表按“静态 sources.json + 动态 discovered_sources.json”合并加载：
    动态来源独立持久化，绝不改写静态注册表文件；CLI 与 UI 使用一致加载。
    """
    registry = SourceRegistry.load_with_dynamic(data_dir / "sources.json",
                                                data_dir / "discovered_sources.json")
    scoring_cfg = json_load_or(data_dir / "scoring.json", default_scoring_dict)
    scorer = Scorer(scoring_cfg)
    settings_store = SettingsStore(data_dir / "settings.json")
    return registry, scorer, settings_store


def _demo_articles_from_batch(batch: dict, registry: SourceRegistry) -> list[m.Article]:
    articles = []
    for item in batch.get("articles", []):
        art = m.Article(
            article_id=m.sha1_id("ar", item["url"]),
            source_id=item["source_id"],
            url=item["url"],
            title=item.get("title", ""),
            summary=item.get("summary", ""),
            published_at=parse_iso8601(item["published_at"]),
            fetched_at=0.0,
            origin_id=item.get("origin_id"),
            is_correction=bool(item.get("is_correction", False)),
            contradict=bool(item.get("contradict", False)),
            demo=True,
        )
        src = registry.get(art.source_id)
        if src is not None:
            art.language = src.language
        articles.append(art)
    return articles


def _print_alert(alert: m.Alert) -> None:
    stream_text = "、".join(m.STREAM_LABELS.get(s, s) for s in alert.streams) or "更新提醒"
    badge = "【虚构演示】" if alert.demo else ""
    origin_text = "、".join(alert.origin_names)
    print(f"  [提醒] {badge}[{stream_text}] 归属来源：{origin_text}（独立来源数 {alert.origin_count}）")
    print(f"    标题：{alert.title}")
    print(f"    摘要：{alert.summary}")
    print(f"    状态：{m.STATUS_LABELS.get(alert.status, alert.status)}｜原因：{alert.reason_text}")
    trans_mark = TRANSLATION_STATUS_LABELS.get(getattr(alert, "translation_status", ""))
    if trans_mark:
        print(f"    译文：{trans_mark}")


def _print_event_line(pipeline: Pipeline, store: Store, event_id: str) -> None:
    for ev in store.load_events():
        if ev.event_id == event_id:
            origins = pipeline.compute_origins(ev.articles)
            n = len([o for o in origins if o.reliable])
            print(f"    事件[{m.DOMAIN_LABELS.get(ev.domain, ev.domain)}|"
                  f"{m.STATUS_LABELS.get(ev.status, ev.status)}] 独立可靠来源 {n}｜"
                  f"H={ev.scores_h:.1f} I={ev.scores_i:.1f} R={ev.scores_r:.1f}｜"
                  f"文章 {len(ev.articles)} 篇｜{ev.title[:44]}")
            return


def run_demo() -> int:
    demo_path = _demo_articles_path()
    if not demo_path.exists():
        print(f"[错误] 未找到演示数据：{demo_path}")
        return 1
    with open(demo_path, "r", encoding="utf-8") as f:
        demo = json.load(f)
    registry, scorer, settings_store = load_components(DATA_DIR)
    settings = settings_store.load()
    _apply_demo_interest_domains(settings)
    store = Store(":memory:")
    now = parse_iso8601(demo.get("simulated_now", "2026-01-15T12:00:00Z"))
    pipeline = Pipeline(store, registry, scorer, lambda: settings, clock=lambda: now)
    origin_map = demo.get("origins", {})

    print("=" * 68)
    print("热点哨兵 虚构演示（离线，不访问网络；以下内容均为虚构，不代表真实新闻）")
    print("=" * 68)
    total_alerts = 0
    rejected_total = 0
    for i, batch in enumerate(demo.get("batches", []), start=1):
        label = batch.get("label", f"批次{i}")
        arts = _demo_articles_from_batch(batch, registry)
        result = pipeline.process(arts, origin_map=origin_map)
        rejected_total += result.rejected
        print(f"\n--- {label}")
        print(f"    收录 {result.accepted}｜拒绝 {result.rejected}｜URL 重复 {result.duplicates}")
        for alert in result.alerts:
            _print_alert(alert)
            # 非 GUI 入口：打印完成即实际展示成功，经同一 mark_alert_presented
            # 原子提交“已推送”，保证更正等更新提醒可在后续批次继续验证。
            store.mark_alert_presented(alert.event_id, alert.reason_key,
                                       alert.reason_text, list(alert.streams), now)
            total_alerts += 1
        for eid in result.updated_event_ids:
            _print_event_line(pipeline, store, eid)

    print("\n" + "=" * 68)
    print(f"演示结束：共 {total_alerts} 次提醒，拒绝 {rejected_total} 篇（含被排除的地方媒体）。")
    print("历史事件（按事件聚合，重启后保留）：")
    for ev in store.load_events():
        origins = pipeline.compute_origins(ev.articles)
        local_mark = "（含地方来源归属）" if any(o.is_local for o in origins) else ""
        print(f"  - [{m.STATUS_LABELS.get(ev.status, ev.status)}] {ev.title[:52]} "
              f"文章 {len(ev.articles)} 篇{local_mark}")
    print("提示：演示数据全部为虚构；真实模式请直接运行 python app.py。")
    store.close()
    return 0


def run_once() -> int:
    import time
    _setup_logging(DATA_DIR)
    ensure_data_files(DATA_DIR)
    registry, scorer, settings_store = load_components(DATA_DIR)
    settings = settings_store.load()
    store = Store(DATA_DIR / "sentinel.db")
    now = time.time()
    pipeline = Pipeline(store, registry, scorer, lambda: settings_store.load(), clock=time.time)
    fetcher = FeedFetcher(timeout=10.0, max_retries=1, backoff_base=1.0, backoff_cap=4.0)
    # 提醒翻译：与界面共用同一持久缓存（data/translation_cache.json）；失败回退原文。
    translator = AlertTranslator(DATA_DIR / "translation_cache.json")
    feeds = registry.feed_sources()
    print(f"热点哨兵 单次采集（{len(feeds)} 个已配置 feed 来源）")
    ok_count = 0
    total_new = 0
    total_alerts = 0
    for src in feeds:
        fres = fetcher.fetch_source(src)
        status = "OK" if fres.ok else "失败"
        detail = fres.error or fres.status_text
        print(f"  [{src.source_id}] {status} {detail}")
        store.set_source_status(src.source_id, fres.ok, detail, time.time())
        if fres.ok:
            ok_count += 1
        if fres.ok and fres.articles:
            result = pipeline.process(fres.articles)
            total_new += result.accepted
            for alert in result.alerts:
                try:
                    display = translator.translate_alert(alert)
                except Exception:
                    display = alert
                _print_alert(display)
                # 打印即实际展示成功：与界面/演示入口同一 mark_alert_presented 提交。
                store.mark_alert_presented(display.event_id, display.reason_key,
                                           display.reason_text, list(display.streams),
                                           time.time())
                total_alerts += 1
    events = store.load_events()
    print(f"\n本轮完成：成功 {ok_count}/{len(feeds)}；新收录 {total_new} 篇；提醒 {total_alerts} 次。")
    if ok_count == 0:
        print("全部来源失败（离线降级）：历史数据已保留，未伪造任何文章。")
    print(f"当前历史事件 {len(events)} 个，数据库：{store.path}")
    store.close()
    return 0


def run_self_test() -> int:
    """确定性烟雾测试：不访问网络、不依赖当前日期、尽量不写工作区文件。"""
    import time
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))

    # 1) 存储往返（临时目录）
    try:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            s1 = Store(db)
            art = m.Article(article_id="ar-x", source_id="reuters", url="https://x/1",
                            title="t", published_at=1.0, fetched_at=1.0)
            assert s1.insert_article(art) is True
            assert s1.insert_article(art) is False, "URL 去重失败"
            ev = m.EventState(event_id="ev-x", title="t", alerted=True, last_alert_at=123.0)
            s1.upsert_event(ev)
            s1.close()
            s2 = Store(db)
            loaded = {e.event_id: e for e in s2.load_events()}
            check("storage.roundtrip", "ev-x" in loaded and loaded["ev-x"].alerted
                  and loaded["ev-x"].last_alert_at == 123.0 and s2.article_count() == 1)
            s2.close()
    except Exception as exc:  # noqa: BLE001
        check("storage.roundtrip", False, repr(exc))

    # 2) feed 样本解析（RSS 与 Atom）
    rss = ('<?xml version="1.0"?><rss version="2.0"><channel>'
           "<title>T</title>"
           "<item><title>First &amp; item</title><link>https://e/1</link>"
           "<description><![CDATA[<b>bold</b> body text]]></description>"
           "<pubDate>Tue, 15 Jan 2026 08:00:00 GMT</pubDate></item>"
           "<item><title>Second</title><link>https://e/2</link>"
           "<description>plain</description></item>"
           "</channel></rss>")
    atom = ('<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
            "<title>T</title>"
            '<entry><title>Atom one</title><link rel="alternate" href="https://a/1"/>'
            "<summary>html <i>cleaned</i></summary><updated>2026-01-15T09:00:00Z</updated></entry>"
            "</feed>")
    try:
        from news_sentinel.feed import parse_feed, parse_date
        items = parse_feed(rss.encode("utf-8"))
        ok = (len(items) == 2 and items[0]["title"] == "First & item"
              and "<b>" not in items[0]["summary"] and "bold body text" == items[0]["summary"])
        atom_items = parse_feed(atom.encode("utf-8"))
        ok = ok and len(atom_items) == 1 and atom_items[0]["link"] == "https://a/1"
        ok = ok and "<i>" not in atom_items[0]["summary"]
        ts = parse_date("Tue, 15 Jan 2026 08:00:00 GMT", 0.0)
        expect = parse_iso8601("2026-01-15T08:00:00Z")
        ok = ok and abs(ts - expect) < 1
        check("feed.parse_rss_atom", ok)
    except Exception as exc:  # noqa: BLE001
        check("feed.parse_rss_atom", False, repr(exc))

    # 3) HTTP 超时/重试/大小上限（注入 fake opener，不访问网络）
    try:
        from news_sentinel.feed import FeedError

        class FakeResp:
            def __init__(self, payload):
                self._payload = payload

            def read(self, n=-1):
                return self._payload[:n] if n > 0 else self._payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        seen_timeouts = []
        sleeps = []

        def flaky_opener(request, timeout=None):
            seen_timeouts.append(timeout)
            raise TimeoutError("simulated timeout")

        fetcher = FeedFetcher(timeout=1.25, max_retries=2, backoff_base=1.0,
                              opener=flaky_opener, sleeper=sleeps.append, clock=lambda: 0.0)
        try:
            fetcher.fetch_bytes("https://example.invalid/feed")
            check("fetch.retry_timeout", False, "应当抛出 FeedError")
        except FeedError:
            ok = (len(seen_timeouts) == 3 and all(t == 1.25 for t in seen_timeouts)
                  and sleeps == [1.0, 2.0])
            check("fetch.retry_timeout", ok,
                  f"attempts={len(seen_timeouts)} timeouts={set(seen_timeouts)} sleeps={sleeps}")

        big = b"x" * (2_000_000 + 10)
        size_calls = []

        def big_opener(request, timeout=None):
            size_calls.append(1)
            return FakeResp(big)

        fetcher2 = FeedFetcher(max_bytes=2_000_000, max_retries=2, opener=big_opener,
                               sleeper=sleeps.append, clock=lambda: 0.0)
        try:
            fetcher2.fetch_bytes("https://example.invalid/big")
            check("fetch.size_cap", False, "应当因超限失败")
        except FeedError:
            check("fetch.size_cap", len(size_calls) == 1, "大小超限应一次性失败、不重试")
    except Exception as exc:  # noqa: BLE001
        check("fetch.retry_timeout/size_cap", False, repr(exc))

    # 4) 演示流水线（使用随附 demo 数据；不联网、固定时钟）
    try:
        demo_path = _demo_articles_path()
        if not demo_path.exists():
            check("pipeline.demo", False, "缺少 data/demo_articles.json")
        else:
            with open(demo_path, "r", encoding="utf-8") as f:
                demo = json.load(f)
            registry, scorer, settings_store = load_components(DATA_DIR)
            settings = settings_store.load()
            _apply_demo_interest_domains(settings)
            store = Store(":memory:")
            now = parse_iso8601(demo.get("simulated_now", "2026-01-15T12:00:00Z"))
            pipe = Pipeline(store, registry, scorer, lambda: settings, clock=lambda: now)
            alerts = []
            events_by_title: dict[str, m.EventState] = {}
            for batch in demo.get("batches", []):
                arts = _demo_articles_from_batch(batch, registry)
                batch_result = pipe.process(arts, origin_map=demo.get("origins", {}))
                alerts.extend(batch_result.alerts)
                # 模拟展示完成：与界面/演示入口同一 mark_alert_presented 提交，
                # 使更正等更新提醒可在后续批次验证（评审通过只排队不提前计入）。
                for a in batch_result.alerts:
                    store.mark_alert_presented(a.event_id, a.reason_key,
                                               a.reason_text, list(a.streams), now)
            events_by_title = {ev.title: ev for ev in store.load_events()}
            keys = [a.reason_key for a in alerts]
            streams = [a.streams for a in alerts]
            # v1.0.3 两条判决通道：批次1 央行事件仅 I 高（R 不足）不推送；
            # 批次3/8 出圈独立推送；批次5 AI 事件 I/R 同时达标联合推送一次。
            ok = (len(alerts) == 4 and keys == ["first", "first", "first", "corrected"]
                  and streams[0] == [m.STREAM_GENERAL]
                  and streams[1] == [m.STREAM_MAJOR, m.STREAM_INTEREST]
                  and streams[2] == [m.STREAM_GENERAL])
            statuses = {ev.status for ev in events_by_title.values()}
            ok = ok and m.STATUS_VERIFIED in statuses
            ok = ok and m.STATUS_PENDING in statuses
            ok = ok and m.STATUS_CORRECTED in statuses
            # 批次1 央行事件：I>=80 但 R 不足 → 联合通道拦截，不排队不推送
            cb_event = next((ev for t, ev in events_by_title.items()
                             if "central bank" in t.lower()), None)
            ok = ok and cb_event is not None and cb_event.scores_i >= 80.0 \
                and not cb_event.alert_pending and not cb_event.alerted
            # 批次5 AI 事件：I>=80 且 R>=70 同时达标 → 唯一一次联合推送
            ai_event = next((ev for t, ev in events_by_title.items()
                             if "aurora-1" in t.lower()), None)
            ok = ok and ai_event is not None and ai_event.scores_i >= 80.0 \
                and ai_event.scores_r >= 70.0
            # 批次8 四篇洪灾文章必须属于同一事件（不得单独建事件），
            # 批次9 更正并入后事件共 4+1=5 篇
            flood_events = [ev for ev in events_by_title if "flood" in ev.lower()]
            ok = ok and len(flood_events) == 1 and len(events_by_title[flood_events[0]].articles) == 5
            # 更正提醒必须显示更正后内容（修订数字 15），不能只有旧伤亡数字
            corrected_alert = alerts[-1] if keys and keys[-1] == "corrected" else None
            ok = ok and corrected_alert is not None and "15" in corrected_alert.title \
                and "revised to 15" in corrected_alert.summary
            store.close()
            check("pipeline.demo", ok,
                  f"alerts={len(alerts)} keys={keys} streams={streams} "
                  f"flood_events={len(flood_events)}")
    except Exception as exc:  # noqa: BLE001
        check("pipeline.demo", False, repr(exc))

    # 5) Tkinter 冒烟（不可用则跳过，不算失败）
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        frame = tk.Frame(root, bg="#7B1112", width=440, height=220)
        label = tk.Label(frame, text="【虚构演示】冒烟测试卡片", fg="#F7EFE6", bg="#7B1112")
        label.pack(expand=True, fill="both")
        frame.pack()
        root.after(400, root.destroy)
        root.mainloop()
        check("ui.tk_smoke", True)
    except Exception as exc:  # noqa: BLE001
        check("ui.tk_smoke", True, f"Tkinter 不可用，跳过（{type(exc).__name__}）")

    # 6) AI 概括（DeepSeek Flash，离线：注入 fake opener，绝不真实联网/收费）
    try:
        from news_sentinel.summarization import (DeepSeekFlashSummarizer,
                                                 SummaryConfigError)

        class _FakeResp:
            def __init__(self, payload):
                self._payload = payload

            def read(self, n=-1):
                return self._payload if n < 0 else self._payload[:n]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            calls: list = []

            def recorder(request, timeout=None):
                calls.append(request)
                return _FakeResp(b"{}")

            no_key = DeepSeekFlashSummarizer(Path(tmp) / "c.json", opener=recorder)
            try:
                no_key.generate("测试材料")
                check("summary.no_key_offline", False, "无 key 应抛配置异常")
            except SummaryConfigError:
                check("summary.no_key_offline", not calls, "无 key 不得发起网络请求")

            model_out = json.dumps({"title": "测试事件在测试城发生并获多家来源报道",
                                    "summary": "测试事件主体于近日在测试城发生，多家独立来源报道了这一情况。"},
                                   ensure_ascii=False)
            api_body = json.dumps({"choices": [{"message": {"content": model_out}}]},
                                  ensure_ascii=False).encode("utf-8")
            seen: list = []

            def ok_opener(request, timeout=None):
                seen.append((request, timeout))
                return _FakeResp(api_body)

            s = DeepSeekFlashSummarizer(Path(tmp) / "c.json", api_key="selftest-key",
                                        opener=ok_opener, sleeper=lambda _s: None)
            result = s.generate("测试公开报道材料")
            req, tmo = seen[0]
            try:
                sent_body = json.loads((req.data or b"{}").decode("utf-8"))
            except ValueError:
                sent_body = {}
            ok = ("api.deepseek.com/chat/completions" in req.full_url
                  and tmo == 15.0
                  and req.get_header("Authorization") == "Bearer selftest-key"
                  and req.get_header("Content-type") == "application/json"
                  and sent_body.get("model") == "deepseek-flash"
                  and sent_body.get("thinking") == {"type": "disabled"}
                  and sent_body.get("response_format") == {"type": "json_object"}
                  and "测试公开报道材料".encode("utf-8") in (req.data or b"")
                  and len(result["title"]) <= 42 and len(result["summary"]) <= 130)
            s.generate("测试公开报道材料")  # 第二次应命中缓存
            ok = ok and len(seen) == 1
            check("summary.request_and_cache", ok,
                  f"requests={len(seen)} title_len={len(result['title'])}")
    except Exception as exc:  # noqa: BLE001
        check("summary.request_and_cache", False, repr(exc))

    # 7) 个性化：通用模型接入（离线注入）+ 标签服务 + 偏好权重与个性化 R
    try:
        from news_sentinel.model_client import ModelClient, ModelConfig
        from news_sentinel.tags import TagRegistry, EventTagger, normalize_tag, TagError
        from news_sentinel.preferences import (PreferenceService, ProfileStore,
                                               PersonalRelevance)

        class _FakeResp:
            def __init__(self, payload):
                self._payload = payload

            def read(self, n=-1):
                return self._payload if n < 0 else self._payload[:n]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _chat_client(content: str):
            body = json.dumps({"choices": [{"message": {"content": content}}]},
                              ensure_ascii=False).encode("utf-8")
            return ModelClient(ModelConfig(provider="deepseek", api_key="selftest-key"),
                               opener=lambda request, timeout=None: _FakeResp(body),
                               sleeper=lambda _s: None)

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            # 7a) 模型接入层：DeepSeek 预设为短结构化任务显式关闭思考；
            #     其他服务商请求体保持通用参数（无服务商专用字段）
            seen: list = []
            ok_body = json.dumps({"choices": [{"message": {"content": "正常"}}]},
                                 ensure_ascii=False).encode("utf-8")

            def recorder(request, timeout=None):
                seen.append(request)
                return _FakeResp(ok_body)

            client = ModelClient(ModelConfig(provider="deepseek", api_key="k",
                                             base_url="https://api.example.com"),
                                 opener=recorder, sleeper=lambda _s: None)
            client.chat([{"role": "user", "content": "hi"}], json_mode=True)
            sent = json.loads(seen[0].data.decode("utf-8"))
            ok = (seen[0].full_url == "https://api.example.com/chat/completions"
                  and sent.get("response_format") == {"type": "json_object"}
                  and sent.get("thinking") == {"type": "disabled"}
                  and seen[0].get_header("Authorization") == "Bearer k")
            check("personalize.model_client", ok)

            # 7b) 标签服务：规范化归并 + 打标解析与缓存
            reg = TagRegistry(tmp / "tags.json")
            c1 = reg.register("量子计算", origin="ai")
            c2 = reg.register("量子计算！", origin="user")
            ok = (c1 == c2 and normalize_tag("  AI 大模型 ") == "ai 大模型")
            tag_client = _chat_client(json.dumps({"tags": ["量子计算", "固态电池", "固态电池"]},
                                                 ensure_ascii=False))
            tagger = EventTagger(tag_client, reg, tmp / "tag_cache.json")
            tags = tagger.tag_texts("量子计算突破", ["新型量子纠错方案发布"])
            ok = ok and tags == ["量子计算", "固态电池"]
            tagger2 = EventTagger(_chat_client("not-json"), reg, tmp / "tag_cache.json")
            ok = ok and tagger2.tag_texts("量子计算突破", ["新型量子纠错方案发布"]) == tags
            try:
                tagger2.tag_texts("全新标题无法命中缓存", ["另一篇摘要"])
                ok = False
            except TagError:
                pass
            check("personalize.tags", ok)

            # 7c) 偏好：反馈切换/撤销不重复累计；种子冷启动可达推送门槛
            fb: dict = {}

            def fb_writer(eid, value, tags_, source=""):
                if value is None:
                    fb.pop(eid, None)
                else:
                    fb[eid] = (1 if value > 0 else -1, list(tags_))

            def fb_reader():
                return [(i, eid, v[0], v[1], 0.0) for i, (eid, v) in enumerate(fb.items())]

            svc = PreferenceService(ProfileStore(tmp / "prefs.json"),
                                    feedback_source=fb_reader, submissions_source=lambda: [])
            svc.add_tags(["量子计算"], role="seed")
            svc.add_tags(["固态电池"], role="expanded")
            rel = PersonalRelevance(svc)
            r0, _ = rel.compute(["量子计算", "固态电池"], 0.0, False)
            svc.record_feedback(fb_writer, "ev1", -1, ["量子计算", "固态电池"])
            r1, _ = rel.compute(["量子计算", "固态电池"], 0.0, False)
            svc.record_feedback(fb_writer, "ev1", 1, ["量子计算", "固态电池"])  # 切换
            w = svc.weights()
            ok = (r0 >= 70 and r1 < 70
                  and abs(w["量子计算"] - 1.25) < 1e-6
                  and abs(w["固态电池"] - 0.8 * 1.25) < 1e-6)
            svc.record_feedback(fb_writer, "ev1", None, [])  # 撤销
            r2, comp = rel.compute(["量子计算"], 0.0, False)
            ok = ok and r2 >= 99 and not comp.get("R_legacy_used")
            check("personalize.preferences", ok)
    except Exception as exc:  # noqa: BLE001
        check("personalize.*", False, repr(exc))

    # 8) 联网补缺：DeepSeek Search/Fetch 端点/请求体/解析/无密钥零请求/重试
    try:
        from unittest import mock
        from news_sentinel.web_retrieval import (CandidateDecision,
                                                 WebConfigError, WebFetchResult,
                                                 WebRetrievalError, WebRetriever,
                                                 WebSearchResult, decide_candidate)
        from news_sentinel.model_client import ModelConfig

        class _Resp:
            def __init__(self, payload):
                self._payload = payload

            def read(self, n=-1):
                return self._payload if n < 0 else self._payload[:n]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        env_clean = {"SENTINEL_MODEL_API_KEY": "", "DEEPSEEK_API_KEY": ""}
        with mock.patch.dict(os.environ, env_clean):
            seen: list = []

            def recorder(request, timeout=None):
                seen.append(request)
                return _Resp(b"{}")

            no_key = WebRetriever(ModelConfig(provider="deepseek",
                                              base_url="https://api.example.com",
                                              model="deepseek-flash", api_key=""),
                                  opener=recorder, sleeper=lambda _s: None)
            ok = (not no_key.available() and "key" in no_key.unavailable_reason())
            try:
                no_key.search("标题")
                ok = False
            except WebConfigError:
                pass
            # 无 key 不得发起任何请求
            ok = ok and not seen
            other = WebRetriever(ModelConfig(provider="openai", api_key="k"),
                                 opener=recorder, sleeper=lambda _s: None)
            ok = ok and not other.available()
            try:
                other.search("标题")
                ok = False
            except WebConfigError:
                pass
            # 非 DeepSeek 不得假装联网
            ok = ok and len(seen) == 0

            results_body = json.dumps({"results": [
                {"title": "真候选", "url": "https://a.example.com/1",
                 "snippet": "s", "summary": "sum", "content": "c",
                 "site_name": "A", "date": "2026-01-15", "authority": 9},
                {"title": "无URL", "url": ""},
                {"url": "https://b.example.com/2"},
                "not-a-dict",
                {"title": "非http", "url": "ftp://c/3"},
            ]}, ensure_ascii=False).encode("utf-8")
            search_calls: list = []

            def search_opener(request, timeout=None):
                search_calls.append(request)
                return _Resp(results_body)

            client = WebRetriever(ModelConfig(provider="deepseek",
                                              base_url="https://api.example.com/v1",
                                              model="deepseek-flash", api_key="selftest"),
                                  opener=search_opener, sleeper=lambda _s: None)
            ok_a = client.available()
            results = client.search("量子突破" * 100)
            req = search_calls[0]
            try:
                sent = json.loads(req.data.decode("utf-8"))
            except ValueError:
                sent = {}
            ok_a = (ok_a
                    and req.full_url == "https://api.example.com/v1/tools/search"
                    and sent.get("count") == 5 and sent.get("need_content") is True
                    and len(sent.get("query", "")) == 128
                    and req.get_header("Authorization") == "Bearer selftest"
                    and len(results) == 1 and results[0].url == "https://a.example.com/1"
                    and results[0].authority == 9)
            fetch_bad = client.fetch("ftp://x/1")
            ok_a = ok_a and not fetch_bad.ok
            empty = WebRetriever(
                ModelConfig(provider="deepseek", base_url="https://api.example.com",
                            api_key="k"),
                opener=lambda request, timeout=None: _Resp(
                    json.dumps({"title": "t", "content": "  "}).encode()),
                sleeper=lambda _s: None)
            fetch_empty = empty.fetch("https://x.com/1")
            # 空内容不得视为 Fetch 成功
            ok_a = ok_a and not fetch_empty.ok
            check("web.search_fetch_protocol", bool(ok_a),
                  f"results={len(results)} url={req.full_url}")

            # 重试语义：503 重试一次后成功；404 不重试；大小超限一次性失败。
            attempts: list = []

            def flaky(request, timeout=None):
                attempts.append(1)
                if len(attempts) == 1:
                    raise urllib.error.HTTPError(request.full_url, 503,
                                                 "boom", None, None)
                return _Resp(json.dumps({"results": []}).encode())

            retrier = WebRetriever(ModelConfig(provider="deepseek",
                                               base_url="https://api.example.com",
                                               api_key="k"),
                                   opener=flaky, sleeper=lambda _s: None)
            retrier.search("q")
            ok_b = len(attempts) == 2  # 503 应重试一次
            attempts.clear()

            def notfound(request, timeout=None):
                attempts.append(1)
                raise urllib.error.HTTPError(request.full_url, 404, "no", None, None)

            retrier2 = WebRetriever(ModelConfig(provider="deepseek",
                                                base_url="https://api.example.com",
                                                api_key="k"),
                                    opener=notfound, sleeper=lambda _s: None)
            try:
                retrier2.search("q")
                ok_b = False
            except WebRetrievalError:
                pass
            ok_b = ok_b and len(attempts) == 1  # 404 不得重试
            big = json.dumps({"results": [{"title": "t" * 50, "url": "https://a/1",
                                           "content": "x" * 2_000_000}]}).encode()
            size_hits: list = []

            def big_opener(request, timeout=None):
                size_hits.append(1)
                return _Resp(big)

            retrier3 = WebRetriever(ModelConfig(provider="deepseek",
                                                base_url="https://api.example.com",
                                                api_key="k"),
                                    max_response_bytes=200_000, opener=big_opener,
                                    sleeper=lambda _s: None)
            try:
                retrier3.search("q")
                ok_b = False
            except WebRetrievalError:
                pass
            ok_b = ok_b and len(size_hits) == 1  # 大小超限应一次性失败
            check("web.retry_and_size_cap", bool(ok_b),
                  f"attempts={len(attempts)} size_hits={len(size_hits)}")

            # 候选判定：标题相同/包含直接接受；模型序号校验；低置信拒绝。
            exact_cands = [WebSearchResult(title="Quantum breakthrough announced today",
                                           url="https://a/1"),
                           WebSearchResult(title="Unrelated cooking recipe", url="https://b/2")]
            fuzzy_cands = [WebSearchResult(title="Quantum breakthrough announced",
                                           url="https://c/1"),
                           WebSearchResult(title="Unrelated cooking recipe", url="https://d/2")]

            class _Judge:
                def __init__(self, payload):
                    self.payload = payload

                def is_configured(self):
                    return True

                def chat(self, messages, **kwargs):
                    return json.dumps(self.payload)

            # 规范化包含匹配（0.90）→ 确定性直接接受，无需模型
            direct = decide_candidate("Quantum breakthrough announced",
                                      "", exact_cands, model_client=None)
            ok_c = direct.accepted and direct.method == "title_exact"
            # 模糊带（top≈0.39 < 0.60）：模型 same_event=true 且序号有效才接受
            model_ok = decide_candidate(
                "Researchers report quantum breakthrough in error correction", "",
                fuzzy_cands, model_client=_Judge({"index": 0, "same_event": True}))
            ok_c = ok_c and model_ok.accepted and model_ok.method == "model" \
                and model_ok.candidate.url == "https://c/1"
            judge = decide_candidate(
                "Researchers report quantum breakthrough in error correction", "",
                fuzzy_cands, model_client=_Judge({"index": 0, "same_event": False}))
            ok_c = ok_c and not judge.accepted  # same_event=false 不得接受
            judge_bad = decide_candidate(
                "Researchers report quantum breakthrough in error correction", "",
                fuzzy_cands, model_client=_Judge({"index": 9, "same_event": True}))
            ok_c = ok_c and not judge_bad.accepted  # 越界序号不得接受
            ok_c = ok_c and isinstance(direct, CandidateDecision)
            check("web.candidate_decision", bool(ok_c))
    except Exception as exc:  # noqa: BLE001
        check("web.*", False, repr(exc))

    # 9) 联网补缺服务：本地命中零联网；URL 直接找回入库（待核验+未分级来源+一次加权）
    try:
        from unittest import mock
        from news_sentinel.missed import (STAGE_NOT_COLLECTED,
                                          STAGE_RECOVERED_ONLINE,
                                          MissedSubmissionService)
        from news_sentinel.web_retrieval import WebFetchResult
        from news_sentinel.preferences import PreferenceService, ProfileStore
        from news_sentinel.models import EventState, STATUS_PENDING
        from news_sentinel.sources import (DynamicSourceStore, SourceRegistry,
                                           default_registry_dict)

        class _Retriever:
            def __init__(self, available=True, fetch_result=None, search_results=None):
                self._available = available
                self._fetch_result = fetch_result
                self._search_results = search_results or []
                self.fetch_calls: list = []
                self.search_calls: list = []

            def unavailable_reason(self):
                return "" if self._available else "未配置模型 API key"

            def fetch(self, url):
                self.fetch_calls.append(url)
                return self._fetch_result

            def search(self, query):
                self.search_calls.append(query)
                return self._search_results

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            with mock.patch.dict(os.environ, {"SENTINEL_MODEL_API_KEY": "",
                                              "DEEPSEEK_API_KEY": ""}):
                store = Store(":memory:")
                prefs = PreferenceService(ProfileStore(tmp / "p.json"),
                                          feedback_source=store.feedback_rows,
                                          submissions_source=store.submission_rows)

                class _Tagger:
                    def __init__(self):
                        self.calls: list = []

                    def tag_texts(self, title, texts):
                        self.calls.append(title)
                        return ["量子计算"]

                tagger = _Tagger()
                registry = SourceRegistry(default_registry_dict())
                dyn = DynamicSourceStore(tmp / "discovered_sources.json")

                store.upsert_event(EventState(event_id="ev-local", title="本地已有事件标题",
                                              status="verified", alerted=True))
                never_net = _Retriever()
                svc = MissedSubmissionService(store, preference=prefs, tagger=tagger,
                                              retriever=never_net,
                                              registry=registry, dynamic_sources=dyn)
                r1 = svc.submit("", "本地已有事件标题", "")
                # 本地命中不得联网
                ok = (r1["collected"] and not never_net.fetch_calls
                      and not never_net.search_calls
                      and tagger.calls == ["本地已有事件标题"])

                offline = _Retriever(available=False)
                svc2 = MissedSubmissionService(store, preference=prefs, tagger=tagger,
                                               retriever=offline)
                r2 = svc2.submit("", "全新未采集标题甲乙丙", "")
                ok = (ok and r2["stage"] == STAGE_NOT_COLLECTED
                      and "联网补缺不可用" in r2["detail"]
                      and not offline.search_calls)
                rows = store.submission_rows()
                ok = ok and len(rows) == 2 and rows[1][6] == STAGE_NOT_COLLECTED

                fetch_ok = WebFetchResult(ok=True, url="https://news.example.com/a/1",
                                          title="Exotic quantum radar field test completed",
                                          content="An exotic quantum radar prototype "
                                                  "completed field tests yesterday.")
                online = _Retriever(fetch_result=fetch_ok)
                svc3 = MissedSubmissionService(store, preference=prefs, tagger=tagger,
                                               retriever=online, registry=registry,
                                               dynamic_sources=dyn)
                r3 = svc3.submit("https://news.example.com/a/1",
                                 "Exotic quantum radar field test completed", "")
                events = {e.event_id: e for e in store.load_events()}
                src = registry.get(r3.get("source_id", ""))
                rows = store.submission_rows()
                ok = (ok and r3["stage"] == STAGE_RECOVERED_ONLINE
                      and r3["collected"] and len(online.fetch_calls) == 1
                      and not online.search_calls
                      and r3["matched_event_id"] in events
                      and events[r3["matched_event_id"]].status == STATUS_PENDING
                      and events[r3["matched_event_id"]].scores_h == 0.0
                      and src is not None and src.grade is None
                      and not src.excluded_local
                      and tagger.calls[-1] == "Exotic quantum radar field test completed"
                      and prefs.weights().get("量子计算", 0.0) > 0
                      and len(rows) == 3
                      and rows[2][10] == "https://news.example.com/a/1"
                      and rows[2][13] == "news.example.com"
                      and rows[2][15] == r3["source_id"])
                weight_after_recover = prefs.weights().get("量子计算", 0.0)
                r4 = svc3.submit("https://news.example.com/a/1",
                                 "Exotic quantum radar field test completed", "")
                # 重复提交已有匹配不得联网不得加重
                ok = (ok and r4["duplicate"]
                      and r4["matched_event_id"] == r3["matched_event_id"]
                      and len(online.fetch_calls) == 1
                      and prefs.weights().get("量子计算", 0.0) == weight_after_recover)
                store.close()
            check("missed.online_recovery", bool(ok))
    except Exception as exc:  # noqa: BLE001
        check("missed.online_recovery", False, repr(exc))

    # 10) 后台媒体源发现：直接 RSS / HTML 声明（相对链接）/ 常见路径 / 无效拒绝
    try:
        from news_sentinel.source_discovery import (FeedDiscoverer, STATUS_FAILED,
                                                    extract_feed_links, same_site)

        rss = ('<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
               "<item><title>Item one</title><link>https://blog.example.com/1</link>"
               "</item></channel></rss>").encode("utf-8")
        empty_feed = ('<?xml version="1.0"?><rss version="2.0"><channel>'
                      "<title>E</title></channel></rss>").encode("utf-8")
        html_decl = (b'<html><head><link rel="alternate" type="application/rss+xml" '
                     b'href="/feeds/all.xml"></head><body>page</body></html>')
        html_plain = b"<html><body>no declarations here at all</body></html>"

        pages = {
            "https://blog.example.com/post/1": html_decl,
            "https://blog.example.com/": html_decl,
            "https://blog.example.com/feeds/all.xml": rss,
            "https://plain.example.com/": html_plain,
            "https://plain.example.com/feed": rss,
            "https://broken.example.com/": html_plain,
            "https://broken.example.com/feed": b"<not-xml",
            "https://empty.example.com/": html_plain,
            "https://empty.example.com/feed": empty_feed,
        }

        def page_opener(request, timeout=None):
            url = request.full_url
            if url not in pages:
                raise urllib.error.HTTPError(url, 404, "no", None, None)
            data = pages[url]
            return type("_R", (), {"read": lambda self, n=-1: data if n < 0 else data[:n],
                                   "__enter__": lambda self: self,
                                   "__exit__": lambda self, *a: False})()

        fetcher = FeedFetcher(opener=page_opener, sleeper=lambda _s: None,
                              max_retries=0, clock=lambda: 0.0)
        disc = FeedDiscoverer(fetcher)
        ok = True
        r1 = disc.discover("https://blog.example.com/post/1", "Blog Example")
        ok = ok and r1.ok and r1.feed_url == "https://blog.example.com/feeds/all.xml" \
            and r1.method == "html_declaration" and r1.source_id.startswith("web_")
        # 相对声明解析 + 同源过滤（声明优先，跨域显式链接由发现器过滤）
        links = extract_feed_links(
            '<link rel="alternate" type="application/atom+xml" href="/a.xml">'
            '<a href="https://other.example.org/rss">rss</a>', "https://blog.example.com/")
        ok = ok and links and links[0] == "https://blog.example.com/a.xml" \
            and same_site(links[0], "blog.example.com") \
            and not same_site("https://other.example.org/rss", "blog.example.com")
        r2 = disc.discover("https://plain.example.com/", "")
        ok = ok and r2.ok and r2.method == "common_path" \
            and r2.feed_url == "https://plain.example.com/feed"
        r3 = disc.discover("https://broken.example.com/", "")
        ok = ok and not r3.ok and r3.status == STATUS_FAILED and bool(r3.reason)
        r4 = disc.discover("https://empty.example.com/", "")
        # 空 feed 不得视为验证通过
        ok = ok and not r4.ok and r4.status == STATUS_FAILED
        check("discovery.bounded_paths", bool(ok),
              f"r1={r1.method} r2={r2.method} r4={r4.reason[:40]}")
    except Exception as exc:  # noqa: BLE001
        check("discovery.bounded_paths", False, repr(exc))

    # 11) 动态来源：独立持久化、重启合并、静态不被覆盖、同域幂等
    try:
        from news_sentinel.sources import (DynamicSourceStore, SourceRegistry,
                                           default_registry_dict, make_web_source,
                                           web_source_id_for_url)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            static_path = tmp / "sources.json"
            with open(static_path, "w", encoding="utf-8") as f:
                json.dump(default_registry_dict(), f, ensure_ascii=False)
            static_bytes = static_path.read_bytes()
            dyn_path = tmp / "discovered_sources.json"
            store = DynamicSourceStore(dyn_path)
            id_a = web_source_id_for_url("https://WWW.Example.com:443/a/1?utm_source=x")
            id_b = web_source_id_for_url("https://example.com/b")
            # 同域应幂等同 ID
            ok = bool(id_a) and id_a == id_b and id_a.startswith("web_")
            src = make_web_source("https://www.example.com/a", site_name="示例媒体",
                                  discovered_at=100.0)
            ok = ok and src.grade is None and src.feed_status == "discovered_unverified" \
                and src.organization_id == src.source_id and src.editorial_enabled
            store.upsert_source(src)
            store2 = DynamicSourceStore(dyn_path)
            loaded = store2.load()
            ok = ok and len(loaded) == 1 and loaded[0].source_id == id_a \
                and loaded[0].grade is None and loaded[0].homepage == "https://example.com/"
            registry = SourceRegistry.load_with_dynamic(static_path, dyn_path)
            merged = registry.get(id_a)
            ok = ok and merged is not None and merged.name == "示例媒体" \
                and registry.is_dynamic(id_a)
            ok = ok and registry.update_dynamic_feed(id_a, "https://example.com/feed")
            ok = ok and registry.get(id_a).feed_url == "https://example.com/feed"
            feeds = [s.source_id for s in registry.feed_sources()]
            # 验证后下一轮 feed_sources 即可见
            ok = ok and id_a in feeds
            # 静态 sources.json 不得被改写
            ok = ok and static_path.read_bytes() == static_bytes
            check("sources.dynamic_registry", bool(ok))
    except Exception as exc:  # noqa: BLE001
        check("sources.dynamic_registry", False, repr(exc))

    # 12) 提交记录旧库无损迁移：前 10 列语义不变，新审计列追加
    try:
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                "CREATE TABLE submissions (submission_id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " url TEXT DEFAULT '', title TEXT NOT NULL, summary TEXT DEFAULT '',"
                " submitted_at REAL DEFAULT 0, collected INTEGER DEFAULT 0,"
                " stage TEXT DEFAULT '', detail TEXT DEFAULT '', tags TEXT DEFAULT '[]',"
                " matched_event_id TEXT DEFAULT '');")
            conn.execute(
                "INSERT INTO submissions (url, title, summary, submitted_at, collected,"
                " stage, detail, tags, matched_event_id) VALUES (?,?,?,?,?,?,?,?,?)",
                ("https://old.example.com/x", "旧库标题", "旧摘要", 123.0, 0,
                 "not_collected", "旧明细", '["旧标签"]', ""))
            conn.commit()
            conn.close()
            s = Store(db_path)
            rows = s.submission_rows()
            ok = (len(rows) == 1 and len(rows[0]) == 16
                  and rows[0][:10] == (1, "https://old.example.com/x", "旧库标题", "旧摘要",
                                       123.0, False, "not_collected", "旧明细", ["旧标签"], "")
                  and rows[0][10:] == ("", "", "", "", "", ""))
            s.set_submission_resolution(1, "https://n.example.com/1", "找回标题", "找回摘要",
                                        "n.example.com", "direct_fetch", "web_n.example.com")
            row = s.get_submission(1)
            # 前 10 列不得变化
            ok = ok and row[10] == "https://n.example.com/1" and row[14] == "direct_fetch" \
                and row[:10] == rows[0][:10]
            s.close()
            check("storage.submission_migration", bool(ok))
    except Exception as exc:  # noqa: BLE001
        check("storage.submission_migration", False, repr(exc))

    print("=" * 60)
    print("热点哨兵 --self-test 结果：")
    all_ok = True
    for name, ok, detail in checks:
        mark = "PASS" if ok else "FAIL"
        if not ok:
            all_ok = False
        suffix = f"（{detail}）" if detail else ""
        print(f"  [{mark}] {name}{suffix}")
    print("=" * 60)
    return 0 if all_ok else 1


def _setup_logging(data_dir: Path) -> None:
    import logging
    try:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
            handlers=[logging.FileHandler(data_dir / "sentinel.log", encoding="utf-8")],
        )
    except OSError:
        pass


def run_ui(auto_close_ms: int | None = None, use_tray: bool = True,
           open_history_on_start: bool = False) -> int:
    """启动 GUI。默认（无参数 / --tray / --ui-smoke）托盘后台驻留：托盘可用时
    绝不创建右上角边缘入口、不自动打开历史主窗口；托盘不可用时由
    SentinelApp 内部回退到边缘入口并自动打开主窗口。仅 --window（调试）
    显式选择旧桌面形态（use_tray=False + 自动打开历史主窗口）。"""
    _setup_logging(DATA_DIR)
    # 迁移判定必须在 ensure_data_files 之前：老用户（已有 settings.json）的
    # 固定领域将迁移为初始种子标签；全新安装不预填，直接进入初始化向导。
    settings_existed = (DATA_DIR / "settings.json").exists()
    ensure_data_files(DATA_DIR)
    try:
        from news_sentinel.ui import SentinelApp
    except ImportError as exc:
        print(f"[错误] 无法导入界面模块（需要 tkinter）: {exc}")
        return 1
    lock = _acquire_instance_lock()
    if lock is None:
        print(f"[提示] 热点哨兵似乎已在运行（单实例端口 {_INSTANCE_ADDR[1]} 被占用），"
              "本次未启动第二个实例。")
        return 1
    try:
        app = SentinelApp(DATA_DIR, auto_close_ms=auto_close_ms, use_tray=use_tray,
                          open_history_on_start=open_history_on_start,
                          migrate_legacy_interests=settings_existed)
        return app.run()
    finally:
        try:
            lock.close()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    _setup_stdout()
    parser = argparse.ArgumentParser(description="热点哨兵：本地纯文字新闻提示栏（首版）")
    parser.add_argument("--version", action="version",
                        version=f"热点哨兵 v{APP_VERSION}",
                        help="输出版本号后正常退出")
    parser.add_argument("--demo", action="store_true", help="虚构演示模式（离线处理演示数据）")
    parser.add_argument("--once", action="store_true", help="单次真实采集处理并退出")
    parser.add_argument("--self-test", action="store_true", help="运行确定性烟雾测试")
    parser.add_argument("--ui-smoke", action="store_true",
                        help="短暂启动 GUI 后 3000ms 自动退出（开发用；默认托盘形态）")
    parser.add_argument("--tray", action="store_true",
                        help="后台托盘模式：驻留系统托盘，不自动打开主窗口（与无参数默认一致）")
    parser.add_argument("--window", action="store_true",
                        help="旧桌面调试模式：显示右上角边缘入口并自动打开历史主窗口"
                             "（仅供调试；与 --tray 互斥，不得同时使用）")
    args = parser.parse_args(argv)
    if args.tray and args.window:
        parser.error("--tray 与 --window 互斥，不得同时使用")

    if args.self_test:
        return run_self_test()
    if args.demo:
        return run_demo()
    if args.once:
        return run_once()
    if args.ui_smoke:
        # --ui-smoke 默认与托盘启动一致（托盘驻留、不开历史窗口、3000ms 退出）；
        # 只有显式 --window 才回到旧桌面调试形态。--ui-smoke --tray 行为不变。
        return run_ui(auto_close_ms=3000, use_tray=not args.window,
                      open_history_on_start=bool(args.window))
    if args.window:
        return run_ui(use_tray=False, open_history_on_start=True)
    # 无参数 / --tray：托盘后台驻留（托盘不可用时 SentinelApp 自动回退）。
    return run_ui(use_tray=True, open_history_on_start=False)


if __name__ == "__main__":
    sys.exit(main())
