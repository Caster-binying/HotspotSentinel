"""Tkinter 界面：悬浮提示卡片、历史列表、设置窗口、系统托盘 / 热点边缘入口。

- 深红背景、浅色文字、右上角置顶悬浮卡片（约 440×220），不抢焦点、无声音。
- 标题最多两行（42 字符）、AI 概述最多四行（130 字符）；演示模式卡片显示“虚构演示”。
- Windows 上优先驻留系统托盘（news_sentinel.tray，纯 ctypes）：左键双击打开历史，
  右键菜单提供打开历史 / 设置 / 暂停(恢复)推送 / 退出；此时不再创建右上角
  “热点”边缘入口，启动也不自动打开主窗口。
- 托盘不可用（非 Windows / 初始化失败）时回退到右上角“热点”边缘入口并自动
  打开历史主窗口，同时记录日志，不静默崩溃。
- 关闭历史主窗口或提醒卡片只是隐藏/销毁窗口，后台采集继续；只有托盘菜单
  “退出”才停止后台线程、移除托盘图标并退出进程。
- 链接只能由用户主动点击时打开（webbrowser）：卡片的“查看详情”仅打开
  http/https 报道链接，历史详情中的原文链接同样只能由用户主动点击。
- 历史主窗口提供“视图”筛选（全部事件 / 已推送 / 未推送候选，默认全部
  事件，可与状态筛选叠加；已推送视图按最近推送时间倒序）与“查看详情”
  按钮（双击列表行等效：先选中并加载该事件，再经同一 _open_detail_url
  打开 Pipeline._pick_detail_url 选出的一条 http/https 报道链接，可靠来
  源优先、较新文章优先，无编号弹窗、不触发采集或模型请求；无有效链接
  时提示“暂无可用报道链接”，按钮保持禁用）；原“打开选中来源链接”
  保留编号选择，供查看该事件其他报道来源。
- 提醒卡片有最短展示时长（SentinelApp.MIN_CARD_DISPLAY_SECONDS = 5 秒）：
  提醒按评审通过顺序严格 FIFO 展示（单 flight：同一时刻最多一条在后台执行
  翻译→AI 概述，其余留在原始 Alert 队列，绝不丢弃、绝不覆盖）；已准备好的
  提醒在当前卡片展示不足最短时长时进入唯一 pending，由 root.after 在剩余
  时间后依序展示。自动隐藏 / 手动关闭只作用于当前卡片，不取消后续队列。
  只有 show_card 正常返回后才把事件提交为“已推送”（Store.
  mark_alert_presented）；展示失败保留 alert_pending，绝不伪造已推送。
- 采集与文章后处理（聚类/评分/入库）都在后台线程执行；界面线程只做轻量展示
  与绘制，消息队列每轮限量处理；托盘动作经队列送回主线程执行。
- 界面主题颜色可自定义（设置窗口“界面主题颜色”，Windows 系统色盘选色）：
  派生配色（news_sentinel.theme）按 WCAG 对比度自动选择浅/深文字，选色立即
  预览全部现存窗口，点击设置页“应用”才写入 settings.json 长期保存；
  取消/关闭设置页会恢复最近一次“应用”的主题色（丢弃未应用的预览色）。
- 提醒推送的在线翻译与 AI 概述同样在后台线程执行（不阻塞 Tk 主线程）：先得
  到中文展示文本，再由 AI 生成短标题与概述；未配置 key、超时、限流或解析失
  败时回退显示翻译/原文摘要并加状态标识，提醒绝不因此消失；历史详情始终
  保留原文。
- 个性化推荐（v0.2）：通用模型接入（OpenAI 兼容，DeepSeek 为默认预设之一）
  统一支撑打标/兴趣扩充/手动匹配/摘要；首次使用进入初始化向导（配置模型 →
  填写种子标签 → 确认 AI 扩充兴趣域）；旧固定领域自动迁移为种子标签。
  推送卡片与历史事件提供爱心/不感兴趣（作用于该新闻全部标签，切换/撤销
  不重复累计，“不感兴趣”同时不再提醒当前事件）；历史窗口支持手动提交漏推
  新闻（记录漏推环节 + 较强标签正反馈 + 本地模糊检索到足够相似事件时即时
  推送最佳匹配）。标签、偏好、反馈与提交记录全部
  保存在本机（tags.json / preferences.json / sentinel.db），与模型服务解耦；
  模型不可用时自动退回旧版行为，不丢新闻、不丢历史、不丢偏好。模型配置
  从故障恢复有效后，历史未打标事件由后台工作线程分批恢复打标（只补标签，
  不重新评分、不补弹历史提醒）。
"""
from __future__ import annotations

import copy
import logging
import queue
import random
import re
import threading
import time
import webbrowser
from collections import deque
from dataclasses import replace
from pathlib import Path

log = logging.getLogger("news_sentinel.ui")

try:
    import tkinter as tk
    from tkinter import ttk
    from tkinter import messagebox
    from tkinter import colorchooser
except ImportError:  # pragma: no cover - 无 tkinter 环境在 app.py 中给出友好报错
    tk = None  # type: ignore
    ttk = None  # type: ignore

from . import models as m
from . import tray as tray_mod
from .feed import FeedFetcher
from .missed import MissedSubmissionService
from .model_client import (MODEL_API_KEY_ENV, MODEL_PRESETS, DEFAULT_PROVIDER,
                           ModelClient, ModelConfig)
from .pipeline import Pipeline
from .preferences import (PersonalRelevance, PreferenceService, ProfileStore)
from .scoring import Scorer, default_scoring_dict
from .source_discovery import (FeedDiscoverer, STATUS_FAILED, STATUS_VERIFIED,
                               search_official_sites)
from .sources import (DynamicSourceStore, SourceRegistry, make_web_source)
from .storage import (SettingsStore, Store, default_settings_dict, json_load_or,
                      json_write)
from .tags import (TagRegistry, EventTagger, InterestExpander, TagError,
                   normalize_tag)
from .translation import (AlertTranslator, STATUS_FAILED as TRANS_STATUS_FAILED,
                          STATUS_PARTIAL, TRANSLATION_STATUS_LABELS)
from .web_retrieval import WebRetriever
from .summarization import (DEEPSEEK_API_KEY_ENV, DEEPSEEK_API_URL, DEEPSEEK_MODEL,
                            SUMMARY_BADGE_GENERATED, SUMMARY_BADGE_NO_KEY,
                            SUMMARY_BADGE_UNAVAILABLE, SUMMARY_STATUS_FALLBACK,
                            SUMMARY_STATUS_GENERATED, DeepSeekFlashSummarizer,
                            SummaryConfigError, SummaryError, is_openable_news_url)
from .theme import DEFAULT_THEME_COLOR, derive_palette, normalize_color
from .version import __version__ as APP_VERSION

# 卡片标题/概述展示硬上限（与 summarization 生成上限一致；降级内容同样截断）。
CARD_TITLE_MAX_CHARS = 42
CARD_SUMMARY_MAX_CHARS = 130

BG_MAIN = "#7B1112"      # 深红主背景（主题派生色，可被 apply_theme 更新）
BG_DEEP = "#5A0B0C"      # 更深色面板/按钮
FG_MAIN = "#F7EFE6"      # 浅色文字
FG_MUTED = "#EFC9BC"     # 次要文字
FG_BADGE = "#FFD9A0"     # 演示徽标
BTN_ACTIVE = "#B04A45"

# 模块全局色名 ↔ 派生配色键名（apply_theme / 启动时统一写入）。
_PALETTE_GLOBALS = {"main": "BG_MAIN", "panel": "BG_DEEP", "foreground": "FG_MAIN",
                    "muted": "FG_MUTED", "badge": "FG_BADGE", "active": "BTN_ACTIVE"}

# 换色时检查的控件颜色选项：现有代码用到的全部主题相关选项
# （ttk 控件不支持这些选项，cget 抛 TclError 时安全跳过）。
_THEME_RECOLOR_OPTIONS = ("bg", "fg", "activebackground", "activeforeground",
                          "selectcolor", "insertbackground", "selectbackground",
                          "disabledforeground")


def _set_palette_globals(palette: dict[str, str]) -> None:
    """把派生配色写入模块全局色，全部现有控件引用随之生效。"""
    for key, global_name in _PALETTE_GLOBALS.items():
        globals()[global_name] = palette[key]


def _recolor_widget(widget, mapping: dict[str, str]) -> None:
    """单个控件换色：仅当现有颜色等于旧配色中的某个值时映射为新配色。

    Entry 的系统白底等未使用旧主题色的控件保持原样；ttk 控件与已销毁控件
    抛出的 TclError 一律安全忽略。
    """
    for option in _THEME_RECOLOR_OPTIONS:
        try:
            current = str(widget.cget(option))
        except tk.TclError:
            continue
        new = mapping.get(current.upper())
        if new is None or new == current:
            continue
        try:
            widget.configure(**{option: new})
        except tk.TclError:
            pass


def _recolor_tree(widget, mapping: dict[str, str]) -> None:
    """递归换色一个窗口及其全部子控件；已销毁控件安全忽略，不让轮询死亡。"""
    try:
        children = widget.winfo_children()
    except tk.TclError:
        return
    _recolor_widget(widget, mapping)
    for child in children:
        _recolor_tree(child, mapping)

STATUS_KEY_TO_LABEL = m.STATUS_LABELS
STATUS_VALUES = ["全部", "待核验", "已核验", "存在争议", "已更正"]
STATUS_KEY_BY_LABEL = {"全部": None, "待核验": "pending", "已核验": "verified",
                       "存在争议": "disputed", "已更正": "corrected"}

# 历史窗口“视图”筛选：全部事件（默认，含 alert_pending 排队事件）、已推送
# （仅实际展示成功过的事件，alerted=True，按最近推送时间倒序）、未推送候选
# （观察池候选，alerted=False 且未在推送队列排队）。视图与状态筛选可叠加。
VIEW_ALL = "全部事件"
VIEW_ALERTED = "已推送"
VIEW_CANDIDATE = "未推送候选"
VIEW_VALUES = [VIEW_ALL, VIEW_ALERTED, VIEW_CANDIDATE]


class AlertSerialGate:
    """提醒串行序号发生器（纯逻辑，便于离线测试）：dispatch() 递增派发序号。

    v1.0.2 起串行号只用于顺序标识与日志；展示路径严格 FIFO，不再调用
    should_show 丢弃“过期”提醒。should_show 仅作为兼容保留的纯比较函数。
    """

    def __init__(self) -> None:
        self.latest = 0

    def dispatch(self) -> int:
        self.latest += 1
        return self.latest

    def should_show(self, serial: int) -> bool:
        """兼容保留的纯比较（展示路径不再依赖它丢弃提醒）。"""
        return serial == self.latest


def drain_queue(q: queue.Queue, limit: int) -> list:
    """从队列最多取 limit 条消息（纯逻辑，便于离线测试；不阻塞）。

    界面每轮轮询限量消费，剩余消息留待下一轮 root.after 处理，避免一次性
    排空队列把 Tk 主线程卡死；托盘动作等排在后面的消息最多延迟一轮。
    """
    messages: list = []
    for _ in range(max(0, int(limit))):
        try:
            messages.append(q.get_nowait())
        except queue.Empty:
            break
    return messages


class FetchWorker(threading.Thread):
    """后台采集线程：按来源分级定时轮询 + 随机错峰；失败只记录状态，不弹错误。

    全局暂停只由 Pipeline 抑制弹窗，不停止后台采集与历史入库。
    传入 pipeline_factory 时，文章后处理（聚类/评分/入库）也在本工作线程执行，
    结果以 ("pipeline_result", result) 入队；工厂必须在工作线程内调用，
    因为它创建的 SQLite 连接不能跨线程使用。默认 None 保持旧行为：
    文章以 ("articles", articles) 入队，由调用方自行处理。
    tag_recovery_event：可选配置恢复事件（模型配置恢复有效时由界面置位）。
    每轮采集前检查：置位且流水线可用时执行一批历史补标；返回 0 才清除事件，
    否则下一轮继续处理剩余批次。打标失败只计数与记录，绝不阻塞采集。
    """

    def __init__(self, registry: SourceRegistry, settings_path: Path, outq: queue.Queue,
                 stop_event: threading.Event, fetcher: FeedFetcher | None = None,
                 pipeline_factory=None, tag_recovery_event: threading.Event | None = None):
        super().__init__(daemon=True, name="fetch-worker")
        self.registry = registry
        self.settings_path = settings_path
        self.outq = outq
        self.stop_event = stop_event
        self.fetcher = fetcher or FeedFetcher()
        self.pipeline_factory = pipeline_factory
        self.tag_recovery_event = tag_recovery_event

    def _maybe_retry_tags(self, pipeline) -> None:
        """配置恢复后的历史补标批次（每轮采集前最多一批）。

        retry_failed_tags 返回 0 才清除事件；异常只记录日志、保持事件置位，
        绝不阻塞本轮采集。不在 Tk 主线程联网。
        """
        if (self.tag_recovery_event is None or not self.tag_recovery_event.is_set()
                or pipeline is None):
            return
        try:
            remaining = pipeline.retry_failed_tags(limit=Pipeline.RETRY_TAGS_BATCH_LIMIT)
        except Exception:  # noqa: BLE001 - 恢复失败只记录，绝不阻塞采集
            log.exception("历史事件补标批次失败（保持恢复事件，下轮继续）")
            return
        if remaining == 0:
            self.tag_recovery_event.clear()

    def run(self) -> None:
        pipeline = None
        worker_store = None
        if self.pipeline_factory is not None:
            # 在本工作线程内创建流水线与 Store（SQLite 连接不可跨线程共用）。
            try:
                pipeline, worker_store = self.pipeline_factory()
            except Exception:
                log.exception("后台流水线初始化失败，本次运行仅采集不入库")
        try:
            next_due: dict[str, float] = {}
            while not self.stop_event.is_set():
                try:
                    settings = SettingsStore(self.settings_path).load()
                except Exception:
                    from .storage import Settings
                    settings = Settings()
                # 配置恢复的历史补标：每轮采集前检查并处理一批（不阻塞采集）。
                self._maybe_retry_tags(pipeline)
                now = time.time()
                for src in self.registry.feed_sources():
                    if self.stop_event.is_set():
                        break
                    due = next_due.get(src.source_id)
                    if due is None:
                        due = now + random.uniform(1.0, 6.0)  # 首次错峰
                        next_due[src.source_id] = due
                    if now < due:
                        continue
                    try:
                        interval_min = float(settings.fetch_minutes.get(src.grade, 15))
                    except (TypeError, ValueError):
                        interval_min = 15.0
                    if not interval_min > 0:
                        interval_min = 15.0
                    next_due[src.source_id] = now + interval_min * 60 * random.uniform(0.9, 1.1)
                    try:
                        result = self.fetcher.fetch_source(src)
                        if result.ok and result.articles:
                            if pipeline is not None:
                                processed = None
                                try:
                                    processed = pipeline.process(result.articles)
                                except Exception:
                                    # 处理失败只记录日志；source_status 照常上报，
                                    # 绝不让整个采集线程静默死亡。
                                    log.exception("后台处理文章失败 %s", src.source_id)
                                if processed is not None:
                                    self.outq.put(("pipeline_result", processed))
                            else:
                                self.outq.put(("articles", result.articles))
                        self.outq.put(("source_status", src.source_id, result.ok,
                                       result.error or result.status_text))
                    except Exception as exc:  # 后台线程绝不向界面弹错误
                        log.warning("采集异常 %s: %s", src.source_id, exc)
                        self.outq.put(("source_status", src.source_id, False, f"采集异常: {exc}"))
                self.stop_event.wait(max(1.0, settings.poll_seconds))
        finally:
            # worker 退出时关闭其私有的 Store，释放 SQLite 连接与 WAL 资源。
            if worker_store is not None:
                worker_store.close()


class SourceDiscoveryManager:
    """后台媒体源发现调度：同源去重、daemon 线程执行、结果经 ui_queue 回主线程。

    - 同一来源/同一规范化种子同时只允许一个发现任务（inflight 去重）；
    - 联网与发现全部在 daemon 工作线程执行，绝不占用 Tk 主线程；
    - 结果（含失败）先在工作线程内做持久化与注册表的线程安全更新
      （DynamicSourceStore / SourceRegistry 自带锁与原子写入），
      再以 ("source_discovery", result) 入队，由界面轮询在 Tk 主线程
      刷新设置页与提交窗口；窗口已关闭时回调安全（winfo_exists 检查）。
    """

    def __init__(self, registry, dynamic_store, ui_queue: queue.Queue,
                 discoverer_factory=None, clock=time.time):
        self.registry = registry
        self.dynamic_store = dynamic_store
        self.ui_queue = ui_queue
        # discoverer_factory(fetcher) -> FeedDiscoverer；注入便于测试。
        self._discoverer_factory = discoverer_factory
        self._clock = clock
        self._lock = threading.Lock()
        self._inflight: set[str] = set()

    def start(self, seed_url: str, site_name: str = "",
              source_id: str | None = None,
              fetcher: FeedFetcher | None = None) -> tuple[bool, str]:
        """启动一次后台发现；返回 (是否启动, 未启动原因)。同源任务去重。"""
        from .sources import web_source_id_for_url
        seed = (seed_url or "").strip()
        key = source_id or web_source_id_for_url(seed)
        if not key:
            key = seed.lower()
        if not key:
            return False, "种子地址为空"
        with self._lock:
            if key in self._inflight:
                return False, "同源发现任务已在进行中"
            self._inflight.add(key)
        threading.Thread(target=self._run,
                         args=(key, seed, (site_name or "").strip(), fetcher),
                         daemon=True, name=f"source-discovery-{key[:24]}").start()
        return True, ""

    def _run(self, key: str, seed: str, site_name: str,
             fetcher: FeedFetcher | None) -> None:
        try:
            factory = self._discoverer_factory
            if factory is None:
                result = _failed_discovery(key, seed, site_name, "发现器未配置")
            else:
                try:
                    discoverer = factory(fetcher)
                    result = discoverer.discover(seed, site_name)
                except Exception:  # noqa: BLE001 - 发现失败不影响提交结果
                    log.exception("后台媒体源发现异常（seed=%s）", seed)
                    result = _failed_discovery(key, seed, site_name, "发现过程异常")
            self._apply(result)
            self.ui_queue.put(("source_discovery", result))
        finally:
            with self._lock:
                self._inflight.discard(key)

    def _apply(self, result) -> None:
        """工作线程内：把发现结果写入动态来源文件并线程安全更新注册表。"""
        try:
            now = self._clock()
            src = self.registry.get(result.source_id)
            if src is None:
                src = make_web_source(result.seed or result.feed_url,
                                      site_name=result.site_name,
                                      discovered_at=now,
                                      note=(result.reason or "")[:200])
                self.registry.add_dynamic(src)
            if result.ok and result.feed_url:
                self.dynamic_store.update_feed(result.source_id, result.feed_url,
                                               note=f"已验证（{result.method}）",
                                               now=now)
                self.registry.update_dynamic_feed(result.source_id, result.feed_url,
                                                  note=f"已验证（{result.method}）")
                log.info("媒体源已接入 %s → %s", result.source_id, result.feed_url)
            else:
                # 失败保留记录（允许稍后手动重试）；不覆盖已验证来源。
                current = self.registry.get(result.source_id)
                already_verified = bool(current is not None and current.feed_url)
                note = (result.reason or "发现失败")[:200]
                if not already_verified:
                    self.dynamic_store.mark_failed(result.source_id, note, now=now)
                    self.registry.update_dynamic_failure(result.source_id, note)
        except Exception:  # noqa: BLE001 - 持久化失败只记录，不影响回调
            log.exception("动态来源发现结果持久化失败")


def _failed_discovery(source_id: str, seed: str, site_name: str,
                      reason: str):
    from .source_discovery import DiscoveryResult, STATUS_FAILED
    return DiscoveryResult(ok=False, seed=seed, source_id=source_id,
                           site_name=site_name, status=STATUS_FAILED,
                           reason=reason)


# 动态来源发现状态 → 界面文案（设置页来源列表）。
_DISCOVERY_STATUS_TEXTS = {
    "discovered_unverified": "已发现未验证",
    "verified": "接口已验证",
    "discovery_failed": "发现失败（可重试）",
}


def _discovery_status_text(status: str) -> str:
    return _DISCOVERY_STATUS_TEXTS.get(status or "", status or "未知")


class MediaCandidateDialog:
    """名称搜索官网候选确认对话框：必须由用户选择 URL，取消不写任何来源。"""

    def __init__(self, parent, candidates, on_confirm, on_cancel=None):
        self.candidates = list(candidates or [])
        self.on_confirm = on_confirm
        self.on_cancel = on_cancel
        self.win = tk.Toplevel(parent)
        self.win.title("热点哨兵｜确认官网候选")
        self.win.geometry("560x360")
        self.win.configure(bg=BG_MAIN)
        self.win.protocol("WM_DELETE_WINDOW", self._cancel)
        frame = tk.Frame(self.win, bg=BG_MAIN)
        frame.pack(fill="both", expand=True, padx=14, pady=10)
        tk.Label(frame, text="请确认要接入的官网地址", bg=BG_MAIN, fg=FG_MAIN,
                 font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w")
        tk.Label(frame,
                 text="以下为联网搜索到的真实候选；只有你选中的地址才会进入订阅源发现，"
                      "取消选择不写入任何来源。",
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=520, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=(4, 8))
        self.choice_var = tk.StringVar(value="0")
        for i, cand in enumerate(self.candidates):
            title = str(getattr(cand, "title", ""))[:40]
            url = str(getattr(cand, "url", ""))[:60]
            tk.Radiobutton(frame, text=f"{title}｜{url}", value=str(i),
                           variable=self.choice_var, bg=BG_MAIN, fg=FG_MAIN,
                           activebackground=BG_MAIN, activeforeground=FG_MAIN,
                           selectcolor=BG_DEEP, wraplength=500, justify="left",
                           anchor="w", font=("Microsoft YaHei UI", 9)).pack(
                anchor="w", fill="x")
        nav = tk.Frame(frame, bg=BG_MAIN)
        nav.pack(side="bottom", fill="x", pady=(8, 0))
        tk.Button(nav, text="确认并发现订阅源", command=self._confirm,
                  bg=BG_DEEP, fg=FG_MAIN, relief="flat").pack(side="right")
        tk.Button(nav, text="取消", command=self._cancel, bg=BG_DEEP, fg=FG_MAIN,
                  relief="flat").pack(side="left")
        self.win.deiconify()
        self.win.lift()

    def selected_candidate(self):
        try:
            index = int(self.choice_var.get())
        except (TypeError, ValueError):
            return None
        if not 0 <= index < len(self.candidates):
            return None
        return self.candidates[index]

    def _confirm(self) -> None:
        cand = self.selected_candidate()
        if cand is None:
            return
        url = str(getattr(cand, "url", "") or "").strip()
        site_name = str(getattr(cand, "site_name", "") or "").strip()
        self.win.destroy()
        if callable(self.on_confirm) and url:
            self.on_confirm(url, site_name)

    def _cancel(self) -> None:
        self.win.destroy()
        if callable(self.on_cancel):
            self.on_cancel()


class SentinelApp:
    POLL_MS = 250
    POLL_MAX_MESSAGES = 20  # 界面单轮轮询最多处理的消息数
    # 提醒卡片最短展示时长（秒）：连续提醒在此时间内不得提前替换当前卡片
    # （防止闪现）；期间已准备好的下一条进入唯一 pending，到期依序展示
    # （严格 FIFO），其余提醒留在队列，绝不覆盖、绝不丢弃。
    MIN_CARD_DISPLAY_SECONDS = 5.0

    def __init__(self, data_dir: Path, auto_close_ms: int | None = None,
                 use_tray: bool = True, open_history_on_start: bool = False,
                 migrate_legacy_interests: bool = False):
        if tk is None:
            raise RuntimeError("tkinter 不可用")
        self.data_dir = Path(data_dir)
        self.settings_store = SettingsStore(self.data_dir / "settings.json")
        self.settings = self.settings_store.load()
        # 静态 sources.json + 动态 discovered_sources.json 合并加载：
        # 动态来源独立持久化，绝不改写静态注册表文件。
        self.registry = SourceRegistry.load_with_dynamic(
            self.data_dir / "sources.json",
            self.data_dir / "discovered_sources.json")
        self.dynamic_sources = DynamicSourceStore(
            self.data_dir / "discovered_sources.json")
        scoring_cfg = json_load_or(self.data_dir / "scoring.json", default_scoring_dict)
        self.scorer = Scorer(scoring_cfg)
        self.store = Store(self.data_dir / "sentinel.db")
        # 该 pipeline 仅用于历史窗口 compute_origins 等轻量 UI 查询；
        # 采集批次的后处理在 FetchWorker 工作线程内用其私有 Store 执行。
        # 个性化服务：标签注册表/兴趣档案/偏好/打标器/个性化相关度，
        # 全部本地保存、与模型服务解耦；模型不可用时自动退回旧版行为。
        self.tag_registry = TagRegistry(self.data_dir / "tags.json")
        self.profile_store = ProfileStore(self.data_dir / "preferences.json")
        self.prefs = PreferenceService(
            self.profile_store,
            feedback_source=self.store.feedback_rows,
            submissions_source=self.store.submission_rows)
        self.relevance = PersonalRelevance(self.prefs)
        self.model_client = ModelClient(ModelConfig.from_dict(self.settings.model))
        # 兴趣上下文 provider：每次打标动态读取档案（seed/manual/submission/expanded），
        # 新手动标签即刻参与打标匹配；漏推提交共用同一 tagger，无需另建匹配器。
        self.tagger = EventTagger(self.model_client, self.tag_registry,
                                  self.data_dir / "tag_cache.json",
                                  interest_provider=lambda: self.prefs.profile().all_tags())
        self.pipeline = Pipeline(self.store, self.registry, self.scorer,
                                 lambda: self.settings, clock=time.time,
                                 relevance=self.relevance)
        self.translator = AlertTranslator(self.data_dir / "translation_cache.json")
        # AI 概述：随所选通用模型服务生成（构建详见 _rebuild_model_services）；
        # use_env_key=False：key 只来自 settings.model 的统一解析结果注入，
        # 不再独立回退 DEEPSEEK_API_KEY，避免切换服务商后把旧 DeepSeek
        # 环境密钥带到其他服务商。未配置 key 时所有提醒照常推送（回退为
        # 翻译/原文摘要）。
        self.summarizer = DeepSeekFlashSummarizer(self.data_dir / "summary_cache.json",
                                                  use_env_key=False)
        # 配置恢复的历史补标（E）：指纹与恢复事件必须先于首次模型服务重建初始化；
        # 初次有效启动也会触发一次历史恢复批次。
        self._model_fingerprint = None
        self.tag_recovery_event = threading.Event()
        self._rebuild_model_services()
        # 旧固定领域 → 初始种子标签（仅升级老用户；全新安装走向导）。
        self._migrate_legacy_interests(migrate_legacy_interests)
        self.personalization_ready = bool(self.settings.personalization_initialized)

        self.ui_queue: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        # 上次异常退出遗留的 alert_pending 排队标记：这些事件从未实际展示，
        # 启动时统一清理，避免被旧标记永久抑制；不自动重放旧队列（重开后按
        # 正常规则重新提醒）。必须在创建/启动 FetchWorker 前完成。
        try:
            cleared = self.store.clear_alert_pending()
            if cleared:
                log.info("启动清理遗留推送队列标记 %d 条（上次未实际展示，重新按规则提醒）",
                         cleared)
        except Exception:
            log.exception("启动清理 alert_pending 标记失败（不影响启动）")
        self.worker = FetchWorker(self.registry, self.data_dir / "settings.json",
                                  self.ui_queue, self.stop_event,
                                  pipeline_factory=self._create_worker_pipeline,
                                  tag_recovery_event=self.tag_recovery_event)
        self.worker.start()
        # 后台媒体源发现：注册表共享引用保证动态来源更新后，FetchWorker 下一轮
        # feed_sources() 即可见；结果经 ui_queue 回 Tk 主线程刷新界面。
        self.discovery = SourceDiscoveryManager(
            self.registry, self.dynamic_sources, self.ui_queue,
            discoverer_factory=self._create_discoverer)

        self.source_states: dict[str, bool] = {}
        self.card = None
        self.card_hide_job = None
        # 提醒展示队列（严格 FIFO + 单 flight）：评审通过的提醒按顺序全部入队，
        # 逐条经后台翻译→AI 概述后依序展示；同一时刻最多一条在准备。
        self._alert_queue: deque = deque()
        self._alert_preparing = False
        # 最短展示时长与唯一 pending：当前卡片展示不足 MIN_CARD_DISPLAY_SECONDS
        # 时，已准备好的下一条保存为唯一 pending（serial, Alert），由 root.after
        # 在剩余时间后展示；等待 pending 展示期间不得再启动下一条后台准备，
        # 其余提醒只能留在队列，绝不覆盖 pending、绝不丢弃。
        self._pending_alert: tuple[int, m.Alert] | None = None
        self._pending_hide_job = None
        self._card_shown_at: float | None = None  # 当前卡片展示时刻（monotonic）
        self.history_win = None
        self.settings_win = None
        self.wizard_win = None
        self.submit_win = None
        self.tray = None
        # 托盘成功时不创建右上角入口；置 None 保证 _update_tab_text / shutdown 安全。
        self.tab = None
        self.last_alert: m.Alert | None = None
        self.alert_gate = AlertSerialGate()
        self._closing = False
        self._exit_watchdog = None  # 退出兜底看门狗（仅 shutdown 时布防）

        self.root = tk.Tk()
        # Tk 回调异常兜底：pythonw（无控制台）下 Tk 回调的原始异常默认丢失，
        # 安装后任何 Tk 回调异常都会完整写入 data/sentinel.log，不再无声消失。
        self.root.report_callback_exception = self._report_tk_exception
        self.root.title("热点哨兵")
        self.root.withdraw()
        self.root.protocol("WM_DELETE_WINDOW", self.shutdown)
        # 主题：加载设置后、创建任何可见控件前，把用户主题颜色的派生色写入
        # 模块全局，之后所有控件沿用现有全局色引用，无需逐控件改动。
        self._palette: dict[str, str] | None = None
        self._apply_saved_theme()
        # 托盘优先：成功则不再创建右上角“热点”边缘入口；失败则回退到入口。
        if use_tray:
            self.tray = self._start_tray()
        if self.tray is None:
            self._build_tab()
        self.root.after(self.POLL_MS, self._poll)
        # 启动反馈：托盘模式（默认）保持静默驻留，不自动打开历史主窗口；
        # 仅 --window 旧桌面调试形态自动打开主窗口，托盘失败回退时同样打开
        # （--ui-smoke 的自动关闭不受影响）。
        if open_history_on_start or (use_tray and self.tray is None):
            self.root.after(300, self.open_history)
        # 首次使用：自动打开个性化初始化向导（配置模型 + 初始兴趣域）。
        if not self.personalization_ready:
            self.root.after(700, self.open_setup_wizard)
        if auto_close_ms:
            self.root.after(auto_close_ms, self.shutdown)

    # ---------- 个性化服务 ----------
    def _rebuild_model_services(self) -> None:
        """按当前设置重建通用模型服务（设置保存/更换服务商后调用）。

        - 模型接入层统一 OpenAI 兼容服务；DeepSeek 只是默认预设之一；
        - 摘要、打标、兴趣扩充共用同一配置，更换服务商不影响已有
          标签、偏好和历史数据；
        - DeepSeek 预设保留其专用参数（thinking 开关），其他服务商不发送；
        - key 解析：SENTINEL_MODEL_API_KEY → 预设环境变量 → 本机保存值，
          key 不写入日志。
        """
        cfg = ModelConfig.from_dict(self.settings.model)
        self.model_client.update_config(cfg)
        key = ""
        try:
            key = cfg.effective_key()
        except Exception:
            key = ""
        # 摘要服务沿用既有稳健实现（api_url/model 已参数化）；
        # base_url 为空时按预设解析（DeepSeek 默认端点），保持旧版行为。
        api_url = DEEPSEEK_API_URL
        model = DEEPSEEK_MODEL
        try:
            resolved = cfg.resolved()
            if resolved.base_url:
                api_url = resolved.chat_url()
                model = resolved.model
        except Exception:
            log.info("模型配置异常，摘要退回 DeepSeek 默认端点")
        self.summarizer.api_url = api_url
        self.summarizer.model = model
        self.summarizer.api_key = key
        self.summarizer.deepseek_extras = (cfg.provider == "deepseek")
        self.summarizer_env_configured = bool(key)
        self._model_config = cfg
        # 配置指纹（仅内存，绝不写日志/含 key 的任何输出）：resolved chat URL +
        # 模型名 + effective key。指纹变化且配置/key 有效时，重置历史无标签
        # 事件的打标计数并触发一次后台恢复批次（由 FetchWorker 在工作线程分批
        # 执行，不在 Tk 主线程联网，也不逐轮无限重试）。无效配置同样更新指纹，
        # 以便之后恢复为有效配置时能再次触发；配置未变化（如仅改主题）不重复触发。
        fingerprint = None
        try:
            resolved = cfg.resolved()
            if resolved.base_url and resolved.model and key:
                fingerprint = (resolved.chat_url(), resolved.model, key)
        except Exception:
            fingerprint = None
        if fingerprint != getattr(self, "_model_fingerprint", None):
            recovery_event = getattr(self, "tag_recovery_event", None)
            if fingerprint is not None:
                try:
                    self.store.reset_tag_attempts()
                except Exception:
                    log.exception("重置历史事件打标计数失败（历史补标可能受限）")
                if recovery_event is not None:
                    recovery_event.set()
            self._model_fingerprint = fingerprint

    def _migrate_legacy_interests(self, migrate: bool) -> None:
        """升级迁移：把旧版启用的固定领域转为初始种子标签（一次性）。

        仅当设置文件在本次升级前已存在（migrate=True）且未完成个性化初始化时
        执行；全新安装不预填任何种子，直接进入初始化向导。迁移不改变旧版
        固定领域开关（旧评分继续可用作兼容冷启动）。
        """
        if not migrate or self.settings.personalization_initialized:
            return
        seeds = [m.DOMAIN_LABELS[key] for key in m.INTEREST_DOMAINS
                 if self.settings.interests.get(key)]
        if not seeds:
            self.settings.personalization_initialized = True
            self.settings_store.save(self.settings)
            return
        profile = self.prefs.profile()
        added = []
        for label in seeds:
            cid = self.tag_registry.register(label, origin="migrated")
            if cid and profile.add(cid, role="seed"):
                added.append(label)
        if added:
            self.prefs.save_profile(profile)
            self.tag_registry.save()
            log.info("旧兴趣领域已迁移为种子标签: %s", "、".join(added))
        self.settings.personalization_initialized = True
        self.settings_store.save(self.settings)

    # ---------- 托盘 ----------
    def _create_worker_pipeline(self):
        """在采集工作线程内创建后台流水线与其私有 Store（由 FetchWorker.run 调用）。

        SQLite 连接不能跨线程创建/共用，因此工厂绝不能提前在 Tk 主线程执行；
        worker_store 与 self.store 是两个独立连接，配合 WAL 支持界面并发读写。
        个性化侧：偏好服务绑定 worker 私有连接读反馈/补投记录，兴趣档案与
        标签注册表跨线程共享（文件读写均带锁与合并写），打标器复用统一
        ModelClient（每次请求独立，无跨线程共享状态）。
        """
        worker_store = Store(self.data_dir / "sentinel.db")
        worker_prefs = PreferenceService(
            self.profile_store,
            feedback_source=worker_store.feedback_rows,
            submissions_source=worker_store.submission_rows)
        worker_relevance = PersonalRelevance(worker_prefs)
        pipeline = Pipeline(worker_store, self.registry, self.scorer,
                            SettingsStore(self.data_dir / "settings.json").load,
                            clock=time.time,
                            tagger=self.tagger, relevance=worker_relevance)
        return pipeline, worker_store

    # ---------- 联网补缺与媒体源发现 ----------
    def _build_web_retriever(self) -> WebRetriever:
        """按当前模型配置构建 DeepSeek Search/Fetch 客户端（离线构造，不联网）。

        可用性由 retriever.available() 判定；非 DeepSeek 预设或无密钥时其
        search/fetch 会直接拒绝请求，绝不假装联网。
        """
        cfg = ModelConfig.from_dict(self.settings.model)
        return WebRetriever(cfg)

    def _create_discoverer(self, fetcher: FeedFetcher | None = None) -> FeedDiscoverer:
        """构建有界 Feed 发现器（后台线程调用，不在 Tk 主线程）。"""
        retriever = None
        try:
            retriever = self._build_web_retriever()
            if not retriever.available():
                retriever = None
        except Exception:  # noqa: BLE001 - 联网不可用时发现仍可用（少一个搜索阶段）
            retriever = None
        return FeedDiscoverer(
            fetcher or FeedFetcher(timeout=10.0, max_retries=1,
                                   backoff_base=1.0, backoff_cap=4.0),
            retriever=retriever)

    def start_source_discovery(self, seed_url: str, site_name: str = "",
                               source_id: str = "") -> tuple[bool, str]:
        """启动后台媒体源发现；返回 (是否启动, 未启动原因)。"""
        manager = getattr(self, "discovery", None)
        if manager is None:
            return False, "发现服务未就绪"
        try:
            return manager.start(seed_url, site_name, source_id or None)
        except Exception:  # noqa: BLE001
            log.exception("启动后台媒体源发现失败")
            return False, "启动失败"

    def _on_source_discovery(self, result) -> None:
        """发现完成（Tk 主线程）：刷新设置页与提交窗口；窗口已关闭则不打扰。"""
        if self.settings_win is not None and self.settings_win.winfo_exists():
            try:
                self.settings_win.on_discovery_done(result)
            except Exception:
                log.exception("设置页刷新发现状态失败")
        if self.submit_win is not None and self.submit_win.winfo_exists():
            try:
                self.submit_win.on_discovery_done(result)
            except Exception:
                log.exception("提交窗口刷新发现状态失败")

    def _start_tray(self):
        """尝试启动系统托盘；失败返回 None 并记录日志（不静默崩溃）。"""
        try:
            icon = tray_mod.TrayIcon(actions_queue=self.ui_queue)
            if icon.start(timeout=5.0):
                icon.set_paused(self.settings.global_paused)
                return icon
        except Exception:
            log.exception("系统托盘初始化异常")
        log.warning("系统托盘不可用，回退到右上角“热点”边缘入口")
        return None

    def _on_tray_action(self, action: str) -> None:
        """托盘动作（由托盘线程经 ui_queue 投递，在 Tk 主线程执行）。"""
        if self._closing:
            return
        if action == tray_mod.ACTION_OPEN_HISTORY:
            self.open_history()
        elif action == tray_mod.ACTION_OPEN_SETTINGS:
            self.open_settings()
        elif action == tray_mod.ACTION_TOGGLE_PAUSE:
            self.toggle_pause()
        elif action == tray_mod.ACTION_QUIT:
            self.shutdown()

    def _sync_tray(self) -> None:
        if self.tray is not None:
            try:
                self.tray.set_paused(self.settings.global_paused)
            except Exception:
                log.exception("更新托盘状态失败")

    # ---------- 界面主题 ----------
    def _apply_saved_theme(self) -> None:
        """启动时应用已保存的主题颜色：只把派生色写入模块全局。

        在创建任何可见控件之前调用；随后创建的控件直接使用新全局色。
        """
        palette = derive_palette(getattr(self.settings, "theme_color",
                                         DEFAULT_THEME_COLOR))
        self._palette = palette
        _set_palette_globals(palette)

    def _theme_targets(self) -> list:
        """需要递归换色的窗口：root、当前卡片、边缘入口、历史与设置窗口。"""
        extras = [self.card, self.tab, getattr(self.history_win, "win", None),
                  getattr(self.settings_win, "win", None)]
        return [self.root] + [w for w in extras if w is not None]

    def apply_theme(self, color) -> str:
        """规范化并应用主题颜色，即时换色全部现存窗口（预览，不写 settings.json）。

        更新 self.settings.theme_color（仅内存）；长期保存由设置页“应用”负责。
        仅当控件现有颜色等于旧配色中的某个值时才映射为新配色，Entry 的系统
        白底等未使用旧主题色的控件保持原样；TclError / 已销毁控件安全忽略，
        绝不影响轮询与后台采集。返回规范化后的颜色。
        """
        new_color = normalize_color(color, default=DEFAULT_THEME_COLOR)
        self.settings.theme_color = new_color
        old_palette = getattr(self, "_palette", None) or derive_palette(DEFAULT_THEME_COLOR)
        new_palette = derive_palette(new_color)
        self._palette = new_palette
        _set_palette_globals(new_palette)
        mapping = {old.upper(): new_palette[key] for key, old in old_palette.items()}
        for widget in self._theme_targets():
            _recolor_tree(widget, mapping)
        return new_color

    # ---------- 边缘入口 ----------
    def _build_tab(self) -> None:
        self.tab = tk.Toplevel(self.root)
        self.tab.overrideredirect(True)
        self.tab.attributes("-topmost", True)
        self.tab.configure(bg=BG_DEEP)
        width, height = 96, 26
        x = self.root.winfo_screenwidth() - width
        self.tab.geometry(f"{width}x{height}+{x}+0")
        self.tab_label = tk.Label(self.tab, text="热点 ▸", bg=BG_DEEP, fg=FG_MAIN,
                                  font=("Microsoft YaHei UI", 10), padx=6)
        self.tab_label.pack(expand=True, fill="both")
        self.tab_label.bind("<Button-1>", lambda e: self.toggle_history())
        self._update_tab_text()

    def _update_tab_text(self) -> None:
        if self._closing or self.tab is None:
            return
        if self.settings.global_paused:
            text = "热点｜已暂停"
        elif self.source_states and any(self.source_states.values()):
            text = "热点｜在线"
        elif self.source_states:
            text = "热点｜离线"
        else:
            text = "热点 ▸"
        self.tab_label.configure(text=text)

    # ---------- Tk 回调异常兜底 ----------
    def _report_tk_exception(self, exc_type, exc_value, exc_tb) -> None:
        """Tk 回调未捕获异常的兜底报告：完整异常（含堆栈）写入 sentinel.log。

        pythonw 运行时 Tk 回调异常默认被 Tcl 吞掉且无控制台可打印；安装到
        root.report_callback_exception 后在此统一记录，便于事后排查。
        """
        log.error("Tk 回调未捕获异常", exc_info=(exc_type, exc_value, exc_tb))

    # ---------- 消息轮询 ----------
    def _poll(self) -> None:
        if self._closing:
            return
        # 每轮最多处理 POLL_MAX_MESSAGES 条消息，剩余留待下一轮，避免高峰期
        # 一次性排空队列把 Tk 主线程卡死；托盘退出等动作最多延迟一轮。
        # 每条消息单独捕获异常：单条处理失败只记录日志，不阻止本轮后续消息，
        # 也绝不让轮询停止（否则后台仍在采集而界面状态永久不再更新）。
        try:
            for msg in drain_queue(self.ui_queue, self.POLL_MAX_MESSAGES):
                kind = msg[0]
                try:
                    if kind == "pipeline_result":
                        self._on_pipeline_result(msg[1])
                    elif kind == "articles":
                        # 仅后台流水线不可用时才会出现；不在主线程做全量处理，丢弃并记录。
                        log.warning("收到未入库的文章批次（后台流水线不可用？），丢弃 %d 篇",
                                    len(msg[1]))
                    elif kind == "tray":
                        self._on_tray_action(msg[1])
                    elif kind == "alert_ready":
                        _, serial, display_alert = msg
                        # 展示统一入口：严格 FIFO + 最短展示时长 + 唯一 pending；
                        # 实际展示成功才提交“已推送”，绝不提前计入。
                        self._on_alert_ready(serial, display_alert)
                    elif kind == "source_status":
                        _, source_id, ok, detail = msg
                        self.source_states[source_id] = ok
                        # 运行状态同时落库，重启后仍可查看最近采集结果。
                        try:
                            self.store.set_source_status(source_id, ok, detail, time.time())
                        except Exception:
                            log.exception("保存来源运行状态失败")
                        self._update_tab_text()
                        if self.settings_win is not None and self.settings_win.winfo_exists():
                            self.settings_win.refresh_sources()
                    elif kind == "source_discovery":
                        # 后台媒体源发现完成：在 Tk 主线程刷新设置页与提交窗口。
                        self._on_source_discovery(msg[1])
                except Exception:
                    log.exception("界面消息处理失败 kind=%s", kind)
        except Exception:
            # 取队列 / 分发等轮询自身的异常：记录留痕，重调度由 finally 保证。
            log.exception("界面轮询异常")
        finally:
            # 只要不在关闭流程中就必须重新注册下一轮；shutdown 已先置 _closing，
            # 关闭后不得再调度。root.after 自身失败也必须留痕，不可静默。
            if not self._closing:
                try:
                    self.root.after(self.POLL_MS, self._poll)
                except Exception:
                    log.exception("注册下一轮界面轮询失败")

    # ---------- 提醒队列（严格 FIFO + 单 flight） ----------
    def _ensure_alert_queue_state(self) -> None:
        """集中补齐提醒队列所需状态（__new__ 构造的最小测试 app 安全兼容）。

        正常 __init__ 已显式初始化全部属性；此处仅经 getattr 兜底补缺，
        保证旧测试构造的最小 app 直接调用队列入口不 AttributeError。
        """
        if getattr(self, "_alert_queue", None) is None:
            self._alert_queue = deque()
        if getattr(self, "_alert_preparing", None) is None:
            self._alert_preparing = False
        if getattr(self, "alert_gate", None) is None:
            self.alert_gate = AlertSerialGate()
        if getattr(self, "_pending_alert", None) is None:
            self._pending_alert = None
        if getattr(self, "_pending_hide_job", None) is None:
            self._pending_hide_job = None

    def _on_pipeline_result(self, result) -> None:
        """后台流水线结果只做轻量展示：全部提醒按序入队 + 单 flight 异步准备。

        旧实现只取 result.alerts[-1]，同批其余提醒被静默丢弃；现按列表顺序
        为每条分配 serial 并放入原始 Alert FIFO 队列，由 _maybe_prepare_next
        逐条启动翻译→AI 概述（同一时刻最多一条），alert_ready 回主线程后
        依序展示。在线翻译与 AI 概述绝不在 Tk 主线程同步联网。
        """
        self._ensure_alert_queue_state()
        for alert in (getattr(result, "alerts", None) or []):
            serial = self.alert_gate.dispatch()
            self._alert_queue.append((serial, alert))
        self._maybe_prepare_next()
        if self.history_win is not None and self.history_win.winfo_exists():
            self.history_win.refresh()

    def _maybe_prepare_next(self) -> None:
        """单 flight 准备：弹出队首提醒启动后台翻译→AI 概述（不在主线程联网）。

        仅当不在关闭流程、无在途准备、无等待展示的 pending 且队列非空时才
        弹出；等待 pending 展示期间不得启动下一条准备，其余提醒留在队列。
        """
        self._ensure_alert_queue_state()
        if (getattr(self, "_closing", False) or self._alert_preparing
                or self._pending_alert is not None):
            return
        if not self._alert_queue:
            return
        serial, alert = self._alert_queue.popleft()
        self._alert_preparing = True
        log.info("提醒开始后台准备 serial=%s event_id=%s（队列剩余 %d 条）",
                 serial, alert.event_id, len(self._alert_queue))
        threading.Thread(target=self._translate_worker, args=(serial, alert),
                         daemon=True, name=f"translate-{serial}").start()

    def _load_summarizer_key(self) -> None:
        """兼容保留（旧调用点）：按当前模型配置重建模型服务。"""
        self._rebuild_model_services()

    # ---------- 个性化反馈 ----------
    def toggle_feedback(self, alert: m.Alert, value: int) -> None:
        """卡片/历史的爱心（+1）与不感兴趣（-1）：切换与撤销不重复累计。

        - 作用于该新闻携带的全部标签（快照随反馈落库，供权重重算与审计）；
        - 再次点击同一按钮 = 撤销（回到中性，不做负面推断）；
        - “不感兴趣”同时不再提醒当前事件（沿用事件级屏蔽语义）。
        返回当前生效值（+1/-1/None），供界面刷新按钮状态。
        """
        tags = list(getattr(alert, "tags", []) or [])
        current = self.store.get_feedback(alert.event_id)
        new_value = None if (current and current[0] == value) else value
        self.store.set_feedback(alert.event_id, new_value, tags,
                                source="card" if new_value is not None else "",
                                now=time.time())
        effective = self.store.get_feedback(alert.event_id)
        if new_value == -1:
            # 不感兴趣：同时不再提醒当前事件。
            self.store.set_event_muted(alert.event_id, True)
            self.store.add_timeline(alert.event_id, time.time(), "mute",
                                    "不感兴趣：负反馈已作用于全部标签，事件不再提醒")
        if new_value is not None:
            self.store.add_timeline(
                alert.event_id, time.time(), "feedback",
                ("喜欢" if new_value > 0 else "不感兴趣")
                + (f"（标签：{'、'.join(tags[:6])}）" if tags else "（事件暂无标签）"))
        if self.history_win is not None and self.history_win.winfo_exists():
            self.history_win.refresh()
        return effective[0] if effective else None

    def _card_feedback_click(self, alert: m.Alert, value: int) -> None:
        """卡片上的反馈点击：更新按钮状态；不感兴趣同时关闭卡片（已不再提醒）。"""
        effective = self.toggle_feedback(alert, value)
        like_btn = getattr(self, "card_like_btn", None)
        dislike_btn = getattr(self, "card_dislike_btn", None)
        if like_btn is not None and like_btn.winfo_exists():
            like_btn.configure(text="♥ 已喜欢" if effective == 1 else "♡ 喜欢")
        if dislike_btn is not None and dislike_btn.winfo_exists():
            dislike_btn.configure(text="✗ 已不感兴趣" if effective == -1 else "不感兴趣")
        if effective == -1:
            self._hide_card()

    def open_setup_wizard(self) -> None:
        if self.wizard_win is not None and self.wizard_win.winfo_exists():
            self.wizard_win.lift()
            return
        self.wizard_win = SetupWizard(self)

    def open_submit_news(self) -> None:
        if self.submit_win is not None and self.submit_win.winfo_exists():
            self.submit_win.lift()
            return
        self.submit_win = SubmitWindow(self)

    def push_submission_match(self, event_id: str,
                              match_score: float | None = None) -> bool:
        """用户提交漏推新闻后，立即推送本地检索到的最佳相似事件。

        这是用户显式请求的一次检索推送：不受全局暂停、免打扰、事件 muted、
        首次推送阈值或冷却限制；但不修改核验状态/评分/信源规则，Alert 字段
        全部来自既有事件（status/tags/detail_url/source_material 不伪造）。
        reason_key 固定 manual_submission，streams 为兴趣流。实际投递复用
        统一 FIFO 展示队列（_on_pipeline_result：单 flight 翻译/摘要 + 最短
        展示），绝不另写卡片或在 Tk 主线程联网。排队时只经 mark_alert_pending
        标记 alert_pending 并记录 alert_queued 时间线，绝不提前写
        alerted/last_alert_* 或 kind='alert'——与其他提醒相同，只有实际展示
        成功后才进入“已推送”（_present_alert 统一提交）；alert_pending 期间
        Pipeline 会抑制该事件的重复入队，避免随后又作为首次提醒重复出现。
        event_id 不存在时返回 False，不向 Tk 回调抛异常。
        """
        event = None
        try:
            for ev in self.store.load_events():
                if ev.event_id == event_id:
                    event = ev
                    break
        except Exception:
            log.exception("手动检索推送读取事件失败（event_id=%s）", event_id)
            return False
        if event is None:
            return False
        now = time.time()
        if not self.store.mark_alert_pending(event_id):
            return False
        origins = self.pipeline.compute_origins(event.articles)
        reason_text = "根据你提交的漏推新闻检索推送"
        if match_score is not None:
            reason_text += f"（标题相似度 {int(round(match_score * 100))}%）"
        decision = m.Decision(alert=True, reason_key="manual_submission",
                              reason_text=reason_text, streams=[m.STREAM_INTEREST])
        alert = self.pipeline._build_alert(event, origins, decision)
        stream_text = "、".join(m.STREAM_LABELS.get(s, s) for s in decision.streams)
        self.store.add_timeline(event.event_id, now, "alert_queued",
                                f"进入推送队列，等待展示：{reason_text}｜通道：{stream_text}")
        self._on_pipeline_result(m.ProcessResult(alerts=[alert]))
        return True

    def _translate_worker(self, serial: int, alert: m.Alert) -> None:
        """后台提醒线程：先翻译展示文本为中文，再调用 DeepSeek Flash 概括。

        任何异常都回退为对应降级状态的副本，提醒绝不静默消失；无论成功失败
        都恰好投递一次 alert_ready（由队列单 flight 保证同一时刻只有本条在
        准备，serial 仅用于顺序标识与日志）。
        """
        try:
            display = self.translator.translate_alert(alert)
        except Exception:
            log.exception("翻译提醒失败（事件 %s）", alert.event_id)
            display = replace(alert, translation_status=TRANS_STATUS_FAILED)
        self._summarize_worker(serial, display)

    def _summarize_worker(self, serial: int, display: m.Alert) -> None:
        """后台 AI 概括：成功用生成标题/概述，失败回退翻译后的展示内容。

        未配置密钥、超时、限流、解析失败或任何异常都只降级，不丢提醒；
        原始多语言 source_material 直接交给模型输出中文，翻译后的
        display.title/display.summary 仅作为降级内容。
        """
        try:
            generated = self.summarizer.summarize_alert(display)
            self.ui_queue.put(("alert_ready", serial, generated))
            return
        except SummaryConfigError as exc:
            log.info("AI 概述未配置（事件 %s），推送原摘要：%s", display.event_id, exc)
        except SummaryError as exc:
            log.info("AI 概述不可用（事件 %s），推送原摘要：%s", display.event_id, exc)
        except Exception:
            log.exception("AI 概述生成异常（事件 %s），推送原摘要", display.event_id)
        self.ui_queue.put(("alert_ready", serial,
                           replace(display, summary_status=SUMMARY_STATUS_FALLBACK)))

    # ---------- 悬浮卡片 ----------
    def _on_alert_ready(self, serial: int, alert: m.Alert) -> None:
        """alert_ready 唯一展示入口（_poll 调用）：严格 FIFO + 最短展示 + 唯一 pending。

        v1.0.2 起 serial 只用于顺序标识，不再有任何“过期丢弃”：
        - 关闭流程中直接忽略（界面销毁后不得提交任何展示）；
        - 在途准备完成（本条已回主线程），允许后续提醒开始准备；
        - pending 已被占用（先于一切立即展示分支判断）：后续 ready 按 serial
          升序插回原队列等待，绝不取消、绝不覆盖、绝不丢弃——即使当前卡片
          已展示满最短时长，也必须排在已有 pending 之后依序展示；
        - 无 pending 且无卡片、无 pending 计时器：立即展示；
        - 无 pending 且当前卡片已展示满最短时长：立即替换展示（展示路径
          绝不取消 pending——能走到这里说明并无 pending）；
        - 无 pending 且展示不足最短时长：进入唯一 pending，由 root.after
          在剩余时间后展示。
        last_alert 只在实际展示成功时更新。
        """
        if getattr(self, "_closing", False):
            return
        self._ensure_alert_queue_state()
        # 本条准备流程已在主线程完成：允许后续提醒启动准备。
        self._alert_preparing = False
        if self._pending_alert is not None:
            # 防御：pending 已被占用（FIFO 顺序不得被覆盖）——按 serial 升序
            # 插回队列（serial 单调递增，FIFO 即 serial 升序），等当前 pending
            # 展示后再依序准备，绝不取消、绝不覆盖、绝不丢弃。
            log.info("提醒暂回队列等待 pending serial=%s event_id=%s", serial,
                     alert.event_id)
            insert_at = 0
            for idx, (queued_serial, _queued) in enumerate(self._alert_queue):
                if queued_serial > serial:
                    break
                insert_at = idx + 1
            self._alert_queue.insert(insert_at, (serial, alert))
            return
        card = getattr(self, "card", None)
        pending_job = getattr(self, "_pending_hide_job", None)
        shown_at = getattr(self, "_card_shown_at", None)
        elapsed = ((time.monotonic() - shown_at)
                   if (card is not None and shown_at is not None) else None)
        if card is None and pending_job is None:
            self._present_alert(serial, alert)
            return
        if card is not None and (elapsed is None
                                 or elapsed >= self.MIN_CARD_DISPLAY_SECONDS):
            self._present_alert(serial, alert, elapsed=elapsed)
            return
        self._pending_alert = (serial, alert)
        remaining = max(0.0, self.MIN_CARD_DISPLAY_SECONDS - (elapsed or 0.0))
        self._pending_hide_job = self.root.after(int(remaining * 1000),
                                                 self._show_pending_alert)
        log.info("提醒延后展示 serial=%s event_id=%s 剩余 %.1fs（队列剩余 %d 条）",
                 serial, alert.event_id, remaining, len(self._alert_queue))

    def _present_alert(self, serial: int, alert: m.Alert,
                       elapsed: float | None = None) -> bool:
        """实际展示一条提醒并推进队列；show_card 成功返回后才提交“已推送”。

        顺序（v1.0.2 固定语义）：show_card(alert) → 更新 last_alert → 经
        Store.mark_alert_presented 原子提交已推送（alerted=1、alert_pending=0、
        last_alert_*、实际展示 timeline kind='alert'）→ 刷新历史 → 启动队列
        下一条准备。show_card 抛异常时：不提交已推送、不写展示时间（事件保留
        alert_pending 留在全部事件），记录完整日志并恢复队列处理能力继续
        后续项，绝不静默丢弃、绝不伪造展示时间。
        """
        if elapsed is None:
            log.info("展示提醒 serial=%s event_id=%s", serial, alert.event_id)
        else:
            log.info("展示提醒 serial=%s event_id=%s（已展示 %.1fs）", serial,
                     alert.event_id, elapsed)
        try:
            self.show_card(alert)
        except Exception:
            log.exception("提醒展示失败（不提交已推送，继续队列后续项）"
                          " serial=%s event_id=%s", serial, alert.event_id)
            self._maybe_prepare_next()
            return False
        self.last_alert = alert
        streams = list(getattr(alert, "streams", []) or [])
        try:
            presented = self.store.mark_alert_presented(
                alert.event_id, alert.reason_key, alert.reason_text, streams,
                time.time())
            if not presented:
                log.info("事件不存在，跳过已推送提交（event_id=%s）", alert.event_id)
        except Exception:
            log.exception("提交已推送状态失败（event_id=%s，提醒已实际展示）",
                          alert.event_id)
        if self.history_win is not None and self.history_win.winfo_exists():
            try:
                self.history_win.refresh()
            except Exception:
                log.exception("展示后刷新历史窗口失败")
        self._maybe_prepare_next()
        return True

    def _show_pending_alert(self) -> None:
        """pending 到期回调：依序展示等待中的提醒并推进队列（FIFO 不丢弃）。"""
        self._pending_hide_job = None
        pending = getattr(self, "_pending_alert", None)
        self._pending_alert = None
        if pending is None:
            return
        serial, alert = pending
        self._present_alert(serial, alert)

    def _cancel_pending_alert(self) -> None:
        """取消 pending after job 并清空 pending（仅 shutdown 等退出场景调用）。

        展示路径（_on_alert_ready）绝不调用本函数：已有 pending 时后续 ready
        按 FIFO 回队列等待，绝不取消、绝不丢弃；本函数保留给 shutdown 等
        确实需要终止待展示提醒的退出场景。
        """
        job = getattr(self, "_pending_hide_job", None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
            self._pending_hide_job = None
            pending = getattr(self, "_pending_alert", None)
            if pending is not None:
                log.info("取消待展示提醒 serial=%s event_id=%s", pending[0],
                         pending[1].event_id)
        self._pending_alert = None

    def show_card(self, alert: m.Alert) -> None:
        self._hide_card()
        screen_w = self.root.winfo_screenwidth()
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=BG_MAIN)
        win.geometry(f"440x220+{screen_w - 460}+34")
        pad = {"padx": 8, "pady": 1}

        top = tk.Frame(win, bg=BG_MAIN)
        top.pack(fill="x", **pad)
        if alert.demo:
            tk.Label(top, text="虚构演示", bg=BG_MAIN, fg=FG_BADGE,
                     font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        # AI 概括标识（generated / fallback；fallback 按 key 配置区分文案）。
        summary_status = getattr(alert, "summary_status", "") or ""
        if summary_status == SUMMARY_STATUS_GENERATED:
            summary_mark = SUMMARY_BADGE_GENERATED
        elif summary_status == SUMMARY_STATUS_FALLBACK:
            configured = True
            try:
                configured = self.summarizer.is_configured()
            except Exception:
                configured = True
            summary_mark = SUMMARY_BADGE_NO_KEY if not configured \
                else SUMMARY_BADGE_UNAVAILABLE
        else:
            summary_mark = ""
        if summary_mark:
            tk.Label(top, text=summary_mark, bg=BG_MAIN, fg=FG_BADGE,
                     font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", padx=4)
        # 翻译标识仅在降级展示且部分/失败时出现（AI 概述本身即中文，
        # 此时叠加翻译标识只会挤占卡片且与内容矛盾）。
        translation_status = getattr(alert, "translation_status", "") or ""
        if summary_status != SUMMARY_STATUS_GENERATED \
                and translation_status in (STATUS_PARTIAL, TRANS_STATUS_FAILED):
            trans_mark = TRANSLATION_STATUS_LABELS.get(translation_status)
            if trans_mark:
                tk.Label(top, text=trans_mark, bg=BG_MAIN, fg=FG_BADGE,
                         font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", padx=4)
        domain = m.DOMAIN_LABELS.get(alert.domain, alert.domain)
        status = m.STATUS_LABELS.get(alert.status, alert.status)
        tk.Label(top, text=f"{domain}｜{status}｜独立来源 {alert.origin_count}",
                 bg=BG_MAIN, fg=FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left", padx=6)

        title = (alert.title or "")[:CARD_TITLE_MAX_CHARS]
        tk.Label(win, text=title, bg=BG_MAIN, fg=FG_MAIN, wraplength=424,
                 justify="left", anchor="w", font=("Microsoft YaHei UI", 11, "bold")
                 ).pack(fill="x", padx=8)
        summary = (alert.summary or "")[:CARD_SUMMARY_MAX_CHARS] or "（无摘要）"
        tk.Label(win, text=summary, bg=BG_MAIN, fg=FG_MAIN, wraplength=424,
                 justify="left", anchor="w", font=("Microsoft YaHei UI", 9)
                 ).pack(fill="x", padx=8)
        # 事件开放标签（个性化反馈的依据；未打标时静默省略，不占卡片空间）。
        tag_names = self.tag_registry.displays(getattr(alert, "tags", []) or [])[:6]
        if tag_names:
            tk.Label(win, text="标签：" + "、".join(tag_names), bg=BG_MAIN, fg=FG_MUTED,
                     wraplength=424, justify="left", anchor="w",
                     font=("Microsoft YaHei UI", 8)).pack(fill="x", padx=8)

        time_text = m.format_local_time(alert.latest_at)
        origin_text = f"来源：{alert.origin_names[0]}" if alert.origin_names else ""
        reason = alert.reason_text
        tk.Label(win, text=f"{time_text}｜{reason}｜{origin_text}"[:70],
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=424, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 8)).pack(fill="x", padx=8)

        buttons = tk.Frame(win, bg=BG_MAIN)
        buttons.pack(side="bottom", fill="x", padx=4, pady=3)
        def btn(text, cmd, enabled=True):
            state = "normal" if enabled else "disabled"
            b = tk.Button(buttons, text=text, command=cmd, bg=BG_DEEP, fg=FG_MAIN,
                          activebackground=BTN_ACTIVE, activeforeground=FG_MAIN,
                          disabledforeground=FG_MUTED, relief="flat",
                          font=("Microsoft YaHei UI", 9), padx=2, state=state)
            b.pack(side="left", padx=2)
            return b
        # 个性化反馈：爱心/不感兴趣作用于该新闻全部标签；再次点击同一按钮撤销。
        current_feedback = None
        try:
            fb = self.store.get_feedback(alert.event_id)
            current_feedback = fb[0] if fb else None
        except Exception:
            current_feedback = None
        like_btn = btn("♥ 喜欢" if current_feedback == 1 else "♡ 喜欢",
                       lambda: self._card_feedback_click(alert, 1))
        dislike_btn = btn("✗ 已不感兴趣" if current_feedback == -1 else "不感兴趣",
                          lambda: self._card_feedback_click(alert, -1))
        # 查看详情：仅 http/https 链接可用；无链接时禁用按钮（不静默无反应）。
        has_detail = is_openable_news_url(getattr(alert, "detail_url", "") or "")
        btn("查看详情", lambda: self.open_alert_details(alert), enabled=has_detail)
        btn("历史", self.toggle_history)
        btn("暂停" if not self.settings.global_paused else "恢复", self.toggle_pause)
        btn("关闭", self._hide_card)

        self.card = win
        self.card_like_btn = like_btn
        self.card_dislike_btn = dislike_btn
        self.card_alert = alert
        # 记录展示时刻（monotonic）：最短展示时长据此判断是否允许提前替换。
        self._card_shown_at = time.monotonic()
        if self.card_hide_job:
            self.root.after_cancel(self.card_hide_job)
        hide_ms = max(3, int(self.settings.auto_hide_seconds)) * 1000
        self.card_hide_job = self.root.after(hide_ms, self._hide_card)

    def open_alert_details(self, alert: m.Alert) -> None:
        """“查看详情”：用系统浏览器打开该事件的一条 http/https 报道。

        拒绝 file/javascript 等其他协议；失败记录异常并给用户简短提示。
        只打开浏览器，不隐式关闭卡片，也不触发额外网络采集。
        """
        url = (getattr(alert, "detail_url", "") or "").strip()
        if not is_openable_news_url(url):
            parent = self.card if self.card is not None and self.card.winfo_exists() \
                else self.root
            messagebox.showinfo("热点哨兵", "暂无可用报道链接。", parent=parent)
            return
        try:
            webbrowser.open(url)
        except Exception:
            log.exception("打开报道链接失败")
            parent = self.card if self.card is not None and self.card.winfo_exists() \
                else self.root
            messagebox.showinfo("热点哨兵", "无法打开系统浏览器，请稍后重试。", parent=parent)

    def _hide_card(self) -> None:
        if self.card_hide_job:
            try:
                self.root.after_cancel(self.card_hide_job)
            except Exception:
                pass
            self.card_hide_job = None
        # 只处理当前卡片：展示时刻一并清空；另一条新闻的 pending 提醒绝不受
        # 自动隐藏 / 手动关闭 / “不感兴趣”影响，到期后仍可正常展示。
        if getattr(self, "_card_shown_at", None) is not None:
            self._card_shown_at = None
        if self.card is not None:
            try:
                self.card.destroy()
            except Exception:
                pass
            self.card = None

    # ---------- 动作 ----------
    def toggle_pause(self) -> None:
        self.settings.global_paused = not self.settings.global_paused
        self.settings_store.save(self.settings)
        self._update_tab_text()
        self._sync_tray()
        if self.settings_win is not None and self.settings_win.winfo_exists():
            self.settings_win.reload()

    def mute_event(self, alert: m.Alert) -> None:
        self.store.set_event_muted(alert.event_id, True)
        self.store.add_timeline(alert.event_id, time.time(), "mute", "用户选择不再提醒此事件")
        self._hide_card()
        if self.history_win is not None and self.history_win.winfo_exists():
            self.history_win.refresh()

    def open_history(self) -> None:
        if self.history_win is not None and self.history_win.winfo_exists():
            self.history_win.lift()
            return
        self.history_win = HistoryWindow(self)

    def toggle_history(self) -> None:
        if self.history_win is not None and self.history_win.winfo_exists():
            self.history_win.destroy()
            self.history_win = None
            return
        self.open_history()

    def open_settings(self) -> None:
        if self.settings_win is not None and self.settings_win.winfo_exists():
            self.settings_win.lift()
            return
        self.settings_win = SettingsWindow(self)

    # ---------- 生命周期 ----------
    def run(self) -> int:
        try:
            self.root.mainloop()
        except Exception:
            log.exception("界面主循环异常")
            return 1
        return 0

    def shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        # 退出兜底：tray.stop / 窗口销毁 / store.close 任何一步卡住时，看门狗在
        # 超时后强制结束进程；只在退出时布防，正常路径绝不 os._exit。
        if self._exit_watchdog is None:
            self._exit_watchdog = tray_mod.arm_exit_watchdog()
        self.stop_event.set()
        if self.tray is not None:
            # 退出前移除托盘图标并结束托盘线程（NIM_DELETE 在托盘线程内执行）。
            try:
                self.tray.stop()
            except Exception:
                log.exception("停止托盘失败")
            self.tray = None
        try:
            self._hide_card()
        except Exception:
            pass
        # 退出时显式取消 pending 提醒回调并清空，避免 root 销毁后 after 回调。
        try:
            self._cancel_pending_alert()
        except Exception:
            pass
        # 清空未展示队列并结束在途准备：任何未实际展示的提醒（队列 / pending /
        # 准备中）都不得在退出时补标为已推送；正在执行的 daemon worker 之后
        # 即使投递结果，也因 _closing 不再处理、不提交。
        queue_obj = getattr(self, "_alert_queue", None)
        if queue_obj is not None:
            queue_obj.clear()
        self._alert_preparing = False
        for win in (self.history_win, self.settings_win, self.wizard_win,
                    self.submit_win, self.tab):
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    pass
        try:
            self.root.destroy()
        except Exception:
            pass
        self.store.close()


class HistoryWindow:
    """按事件展示历史：摘要、状态时间线、评分、来源列表、筛选、清除历史。

    “查看详情”按钮与列表双击是同一入口（_open_detail_url）：先选中并加载
    事件，再打开 Pipeline._pick_detail_url 选出的一条 http/https 报道。
    """

    def __init__(self, app: SentinelApp):
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title(f"热点哨兵 v{APP_VERSION}｜历史事件")
        self.win.geometry("680x480")
        self.win.configure(bg=BG_MAIN)
        self.win.protocol("WM_DELETE_WINDOW", self._close)

        if app.registry.feed_sources():
            status_text = "热点哨兵已启动，后台采集中；达到推送门槛的新事件会自动弹出。"
        else:
            status_text = "热点哨兵已启动；当前未配置任何 feed 来源，暂不会有新事件弹出，可在设置中配置来源。"
        tk.Label(self.win, text=status_text, bg=BG_DEEP, fg=FG_MAIN,
                 wraplength=640, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 10, "bold"), padx=8, pady=6
                 ).pack(fill="x")

        top = tk.Frame(self.win, bg=BG_MAIN)
        top.pack(fill="x", padx=8, pady=4)
        tk.Label(top, text="视图", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        self.view_var = tk.StringVar(value=VIEW_ALL)
        view_box = ttk.Combobox(top, textvariable=self.view_var, values=VIEW_VALUES,
                                width=10, state="readonly")
        view_box.pack(side="left", padx=4)
        view_box.bind("<<ComboboxSelected>>", lambda _e: self.refresh())
        tk.Label(top, text="状态", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        self.status_var = tk.StringVar(value="全部")
        status_box = ttk.Combobox(top, textvariable=self.status_var, values=STATUS_VALUES,
                                  width=8, state="readonly")
        status_box.pack(side="left", padx=4)
        status_box.bind("<<ComboboxSelected>>", lambda _e: self.refresh())
        tk.Button(top, text="刷新", command=self.refresh, bg=BG_DEEP, fg=FG_MAIN,
                  relief="flat").pack(side="left", padx=8)
        tk.Button(top, text="设置", command=app.open_settings, bg=BG_DEEP, fg=FG_MAIN,
                  relief="flat").pack(side="left", padx=2)
        tk.Button(top, text="兴趣设置", command=app.open_setup_wizard, bg=BG_DEEP, fg=FG_MAIN,
                  relief="flat").pack(side="left", padx=2)
        tk.Button(top, text="提交漏推新闻", command=app.open_submit_news, bg=BG_DEEP,
                  fg=FG_MAIN, relief="flat").pack(side="left", padx=2)
        tk.Button(top, text="清除历史", command=self._clear_history, bg=BG_DEEP, fg=FG_MAIN,
                  relief="flat").pack(side="right")

        body = tk.Frame(self.win, bg=BG_MAIN)
        body.pack(fill="both", expand=True, padx=8, pady=4)
        left = tk.Frame(body, bg=BG_MAIN)
        left.pack(side="left", fill="both", expand=True)
        self.listbox = tk.Listbox(left, bg=BG_DEEP, fg=FG_MAIN, selectbackground=BTN_ACTIVE,
                                  font=("Microsoft YaHei UI", 9))
        self.listbox.pack(side="left", fill="both", expand=True)
        self.listbox.bind("<<ListboxSelect>>", self._on_select)
        # 双击列表行 = 选中该事件并直接“查看详情”（与按钮同一 _open_detail_url）。
        self.listbox.bind("<Double-Button-1>", self._on_row_double_click)
        sb = ttk.Scrollbar(left, command=self.listbox.yview)
        sb.pack(side="right", fill="y")
        self.listbox.config(yscrollcommand=sb.set)

        right = tk.Frame(body, bg=BG_MAIN)
        right.pack(side="left", fill="both", expand=True, padx=(8, 0))
        self.detail = tk.Text(right, bg=BG_DEEP, fg=FG_MAIN, wrap="word", width=44,
                              font=("Microsoft YaHei UI", 9), state="disabled",
                              insertbackground=FG_MAIN)
        self.detail.pack(fill="both", expand=True)

        detail_actions = tk.Frame(right, bg=BG_MAIN)
        detail_actions.pack(fill="x", pady=(3, 0))
        # “查看详情”：直接打开 Pipeline._pick_detail_url 选出的一条报道
        # 链接（可靠来源优先、较新文章优先，仅 http/https），无编号弹窗；
        # 无选中或无有效链接时禁用，双击列表行走同一 _open_detail_url。
        # 原“打开选中来源链接”保留编号选择。
        self.detail_open_button = tk.Button(detail_actions, text="查看详情",
                                            command=self._open_detail_url,
                                            bg=BG_DEEP, fg=FG_MAIN, relief="flat",
                                            state="disabled")
        self.detail_open_button.pack(side="left")
        # 操作提示贴在详情按钮旁，帮助发现入口；不挤占顶部工具栏。
        tk.Label(detail_actions, text="选中新闻后查看详情；双击列表可直接打开",
                 bg=BG_MAIN, fg=FG_MUTED, justify="left",
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=6)

        bottom = tk.Frame(right, bg=BG_MAIN)
        bottom.pack(fill="x", pady=3)
        tk.Button(bottom, text="♡ 喜欢", command=lambda: self._feedback_selected(1),
                  bg=BG_DEEP, fg=FG_MAIN, relief="flat").pack(side="left")
        tk.Button(bottom, text="不感兴趣", command=lambda: self._feedback_selected(-1),
                  bg=BG_DEEP, fg=FG_MAIN, relief="flat").pack(side="left", padx=4)
        tk.Button(bottom, text="打开选中来源链接", command=self._open_selected_link,
                  bg=BG_DEEP, fg=FG_MAIN, relief="flat").pack(side="left", padx=4)
        tk.Button(bottom, text="不再提醒此事件", command=self._mute_selected,
                  bg=BG_DEEP, fg=FG_MAIN, relief="flat").pack(side="left", padx=4)
        tk.Button(bottom, text="关闭", command=self._close, bg=BG_DEEP, fg=FG_MAIN,
                  relief="flat").pack(side="right")

        self.events: list[m.EventState] = []
        self._event_ids: list[str] = []
        self._selected_event: m.EventState | None = None
        self._links: list[tuple[str, str]] = []
        self.refresh()
        self.win.lift()
        self.win.focus_set()

    # SentinelApp 以 history_win.winfo_exists()/lift()/destroy() 判定与操作
    # 窗口生命周期，包装类必须转发到内部 Toplevel（否则二次打开会静默失败）。
    def winfo_exists(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def lift(self) -> None:
        try:
            self.win.lift()
        except tk.TclError:
            pass

    def destroy(self) -> None:
        try:
            self.win.destroy()
        except tk.TclError:
            pass

    def refresh(self) -> None:
        status_key = STATUS_KEY_BY_LABEL.get(self.status_var.get())
        view = self.view_var.get()
        self.events = self.app.store.load_events()
        shown: list[m.EventState] = []
        for ev in self.events:
            if status_key and ev.status != status_key:
                continue
            if view == VIEW_ALERTED and not ev.alerted:
                continue
            # 排队事件（已过评审、等待实际展示）只留在“全部事件”：
            # 不算已推送，也不是未推送候选。
            if view == VIEW_CANDIDATE and (ev.alerted or ev.alert_pending):
                continue
            shown.append(ev)
        if view == VIEW_ALERTED:
            # 最近推送倒序（无时间戳/0 排最后），先看到刚推送的事件。
            shown.sort(key=lambda e: (not e.last_alert_at, -(e.last_alert_at or 0.0)))
        # 刷新清空旧选择/详情/链接：列表重填后旧选择可能已不在当前筛选结果
        # 里，残留会让“打开链接/查看详情”作用到看不见的事件上。
        self.listbox.delete(0, "end")
        self._event_ids = []
        self._selected_event = None
        for ev in shown:
            status = m.STATUS_LABELS.get(ev.status, ev.status)
            demo_mark = "【虚构演示】" if ev.demo else ""
            push_mark = ""
            if view == VIEW_ALERTED:
                push_mark = (f"｜推送 {m.format_local_time(ev.last_alert_at)}"
                             if ev.last_alert_at else "｜推送时间未知")
            elif view == VIEW_ALL and ev.alert_pending:
                # 通过评审、等待实际弹窗展示的排队事件（只出现在全部事件）。
                push_mark = "｜待弹出"
            self.listbox.insert("end", f"{demo_mark}[{status}] {ev.title[:44]}{push_mark}")
            self._event_ids.append(ev.event_id)
        self._clear_detail()

    def _clear_detail(self) -> None:
        """清空详情区与来源链接，并把“查看详情”按钮置回禁用。"""
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.configure(state="disabled")
        self._links = []
        self._set_detail_button(False)

    def _set_detail_button(self, enabled: bool) -> None:
        try:
            self.detail_open_button.configure(state="normal" if enabled else "disabled")
        except tk.TclError:
            pass

    def _current_detail_url(self) -> str:
        """当前选中事件的“查看详情”链接（_pick_detail_url：可靠来源优
        先、较新文章优先），无选中或无 http/https 链接时返回空串。"""
        ev = getattr(self, "_selected_event", None)
        if ev is None:
            return ""
        try:
            return (Pipeline._pick_detail_url(ev) or "").strip()
        except Exception:
            log.exception("选择新闻详情链接失败")
            return ""

    def _reveal_event(self, event_id: str) -> None:
        """刷新清空选择后，若该事件仍在当前视图则恢复选中与详情显示。"""
        if event_id not in self._event_ids:
            return
        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(self._event_ids.index(event_id))
        self._on_select()

    def _on_select(self, _event=None) -> None:
        sel = self.listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        if idx >= len(self._event_ids):
            return
        event_id = self._event_ids[idx]
        ev = next((e for e in self.events if e.event_id == event_id), None)
        if ev is None:
            return
        self._selected_event = ev
        lines = []
        demo_mark = "【虚构演示】" if ev.demo else ""
        lines.append(f"{demo_mark}{ev.title}")
        lines.append("")
        lines.append(f"领域：{m.DOMAIN_LABELS.get(ev.domain, ev.domain)}｜"
                     f"状态：{m.STATUS_LABELS.get(ev.status, ev.status)}｜"
                     f"最近更新：{m.format_local_time(ev.last_update)}")
        lines.append(f"最近评分：H={ev.scores_h:.1f}（出圈）  I={ev.scores_i:.1f}（重要）  "
                     f"R={ev.scores_r:.1f}（相关·含个性化）")
        tag_names = self.app.tag_registry.displays(ev.tags)
        lines.append("标签：" + ("、".join(tag_names) if tag_names else "（未打标：模型未配置或打标失败）"))
        fb = self.app.store.get_feedback(ev.event_id)
        if fb:
            mark = "♥ 喜欢" if fb[0] > 0 else "✗ 不感兴趣"
            lines.append(f"我的反馈：{mark}（作用于全部标签；再次点击同方向按钮可撤销）")
        else:
            lines.append("我的反馈：无（无操作视为中性）")
        # 推送状态三态：排队中（已过评审未展示）不冒充任何一种已推送结果；
        # 已展示过又有更新排队的事件仍按已推送显示（保留旧 last_alert_at）。
        if getattr(ev, "alert_pending", False) and not ev.alerted:
            push_state = "等待弹窗展示"
        elif ev.alerted:
            push_state = "已推送"
        else:
            push_state = "未推送（候选）"
        lines.append(f"推送状态：{push_state}")
        lines.append("最近推送时间："
                     + (m.format_local_time(ev.last_alert_at) if ev.last_alert_at
                        else "时间未知"))
        stream_text = "、".join(m.STREAM_LABELS.get(s, s) for s in ev.last_streams) or "未记录"
        lines.append(f"最近推送通道：{stream_text}")
        origins = self.app.pipeline.compute_origins(ev.articles)
        reliable = [o for o in origins if o.reliable]
        lines.append(f"独立可靠来源：{len(reliable)} 个"
                     + ("；含地方来源归属（不参与核验）" if any(o.is_local for o in origins) else ""))
        for o in origins:
            grade = o.grade or "未知"
            mark = "（地方来源）" if o.is_local else ""
            lines.append(f"  origin: {o.name} [{grade}]{mark}｜发布方 {len(o.source_ids)} 家")
        lines.append("")
        lines.append(f"摘要：{ev.summary[:300] or '（无）'}")
        lines.append("")
        lines.append("状态时间线：")
        for ts, kind, detail in self.app.store.load_timeline(ev.event_id):
            lines.append(f"  {m.format_local_time(ts)}  {detail}")
        lines.append("")
        lines.append("文章与来源（仅点击按钮时才会打开链接）：")
        for a in ev.articles:
            lines.append(f"  [{a.source_id}] {a.title[:56]}")
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", "\n".join(lines))
        self.detail.configure(state="disabled")
        self._fill_links(ev)
        self._set_detail_button(is_openable_news_url(self._current_detail_url()))

    def _on_row_double_click(self, event) -> None:
        """双击列表行：先选中并加载该事件，再经 _open_detail_url 打开详情。

        控件级绑定先于 Listbox 类绑定触发，此时类绑定尚未完成单击选中，
        因此按双击坐标（event.y → nearest）定位行，显式恢复选中与详情
        （_on_select 加载 _selected_event / 按钮状态），再调用与“查看详情”
        按钮完全相同的 _open_detail_url。无有效链接时由 _open_detail_url
        统一提示“暂无可用报道链接”，不伪造 URL、不打开浏览器。
        """
        try:
            index = self.listbox.nearest(event.y)
        except tk.TclError:
            return
        if index < 0 or index >= len(self._event_ids):
            return
        if self.listbox.curselection() != (index,):
            self.listbox.selection_clear(0, "end")
            self.listbox.selection_set(index)
            self.listbox.activate(index)
            self._on_select()
        self._open_detail_url()

    def _open_detail_url(self) -> None:
        """“查看详情”：直接打开当前事件的一条报道链接（无编号弹窗）。

        按钮与列表双击共用此唯一入口；链接经 Pipeline._pick_detail_url
        （可靠来源优先、较新文章优先）与 is_openable_news_url 双重校验，
        只调用 webbrowser.open 打开系统浏览器，不触发采集或模型请求。
        按钮无有效链接时本就禁用，此处兜底：无链接给出明确提示（不伪造
        URL、不让 Tk 回调无提示崩溃）；浏览器调用异常记录日志并提示。
        """
        url = self._current_detail_url()
        if not is_openable_news_url(url):
            messagebox.showinfo("热点哨兵", "暂无可用报道链接。", parent=self.win)
            return
        try:
            webbrowser.open(url)
        except Exception:
            log.exception("打开新闻详情链接失败")
            messagebox.showinfo("热点哨兵", "无法打开系统浏览器，请稍后重试。",
                                parent=self.win)

    def _fill_links(self, ev: m.EventState) -> None:
        self._links: list[tuple[str, str]] = []
        for a in ev.articles:
            src = self.app.registry.get(a.source_id)
            name = src.name if src else a.source_id
            self._links.append((name, a.url))

    def _open_selected_link(self) -> None:
        links = getattr(self, "_links", [])
        if not links:
            messagebox.showinfo("热点哨兵", "请先选择一个事件。", parent=self.win)
            return
        text = "\n".join(f"{i + 1}. {name}" for i, (name, _u) in enumerate(links))
        choice = self._link_choice_var.get() if hasattr(self, "_link_choice_var") else None
        # 简单选择：弹窗列出编号，用户输入编号
        answer = _ask_number(self.win, "打开来源链接（仅在你主动选择时打开）",
                             f"选择来源编号：\n{text}", len(links))
        if answer is None:
            return
        url = links[answer - 1][1]
        if url.startswith(("http://", "https://")):
            webbrowser.open(url)

    def _feedback_selected(self, value: int) -> None:
        """历史事件补充反馈：作用于该事件全部标签；不感兴趣同时不再提醒。"""
        ev = getattr(self, "_selected_event", None)
        if ev is None:
            messagebox.showinfo("热点哨兵", "请先选择一个事件。", parent=self.win)
            return
        event_id = ev.event_id
        alert_like = m.Alert(event_id=ev.event_id, title=ev.title, summary=ev.summary,
                             domain=ev.domain, status=ev.status, origin_count=0,
                             tags=list(ev.tags))
        self.app.toggle_feedback(alert_like, value)
        self.refresh()
        self._reveal_event(event_id)

    def _mute_selected(self) -> None:
        ev = getattr(self, "_selected_event", None)
        if ev is None:
            messagebox.showinfo("热点哨兵", "请先选择一个事件。", parent=self.win)
            return
        self.app.store.set_event_muted(ev.event_id, True)
        self.app.store.add_timeline(ev.event_id, time.time(), "mute", "用户选择不再提醒此事件")
        self.refresh()
        self._reveal_event(ev.event_id)

    def _clear_history(self) -> None:
        if not messagebox.askokcancel("热点哨兵", "确认清除全部历史事件与文章记录？"):
            return
        self.app.store.clear_history()
        self.refresh()  # refresh 内部已清空详情区与“查看详情”按钮

    def _close(self) -> None:
        self.app.history_win = None
        self.win.destroy()


def _ask_number(parent, title: str, prompt: str, max_value: int) -> int | None:
    """小对话框：让用户输入来源编号（链接必须由用户主动选择才打开）。"""
    dlg = tk.Toplevel(parent)
    dlg.title(title)
    dlg.configure(bg=BG_MAIN)
    dlg.transient(parent)
    dlg.grab_set()
    result: list[int | None] = [None]

    tk.Label(dlg, text=prompt, bg=BG_MAIN, fg=FG_MAIN, justify="left",
             font=("Microsoft YaHei UI", 9)).pack(padx=12, pady=8)
    var = tk.StringVar()
    entry = tk.Entry(dlg, textvariable=var, width=8)
    entry.pack(padx=12)
    entry.focus_set()

    def confirm(_event=None):
        try:
            value = int(var.get())
            if 1 <= value <= max_value:
                result[0] = value
        except ValueError:
            pass
        dlg.destroy()

    row = tk.Frame(dlg, bg=BG_MAIN)
    row.pack(pady=8)
    tk.Button(row, text="打开", command=confirm, bg=BG_DEEP, fg=FG_MAIN,
              relief="flat").pack(side="left", padx=6)
    tk.Button(row, text="取消", command=dlg.destroy, bg=BG_DEEP, fg=FG_MAIN,
              relief="flat").pack(side="left", padx=6)
    entry.bind("<Return>", confirm)
    dlg.wait_window()
    return result[0]


class SettingsWindow:
    """设置：兴趣领域、全民热点、全局暂停、阈值、自动隐藏、免打扰、来源状态。

    设置内容高于 520x660 窗口可视高度：全部控件放入 Canvas 内嵌的内容 Frame，
    右侧垂直 Scrollbar + Windows 滚轮滚动（reload 重复调用时旧滚动容器随子
    控件销毁，不使用 bind_all，不留全局绑定）。

    底部固定操作栏：窗口底部始终可见“应用”“取消”两个按钮，位于滚动 Canvas
    外、不随内容滚动（reload 先 pack side=bottom 操作栏，再 pack 滚动 outer）。
    “应用”＝原保存链路（校验 + 原子落盘 + 同步运行参数），窗口保持打开；
    “取消”与窗口右上角关闭共用 _close：丢弃未应用的界面修改并恢复最近一次
    “应用”的主题色。
    """

    def __init__(self, app: SentinelApp):
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title("热点哨兵｜设置")
        self.win.geometry("520x660")
        self.win.configure(bg=BG_MAIN)
        self.win.protocol("WM_DELETE_WINDOW", self._close)
        self.vars: dict[str, tk.BooleanVar] = {}
        # “最近已应用主题色”哨兵：首次 reload 从已保存设置初始化，此后 reload
        # 保留现值、仅成功“应用”后由 _save 更新（见 reload/_save/_close）。
        self._applied_theme_color = None
        self.reload()

    # SentinelApp 以 settings_win.winfo_exists()/lift() 判定与置前窗口（转发）。
    def winfo_exists(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def lift(self) -> None:
        try:
            self.win.lift()
        except tk.TclError:
            pass

    def _after_ui(self, callback) -> None:
        """后台 worker 完成/失败回调统一经此投递 Tk 主线程。

        窗口已销毁（TclError）或应用退出、主循环已停（RuntimeError）时安静
        丢弃本次 UI 回调：后台搜索/提交与数据库写入此时均已完成，仅界面
        提示不再必要；除投递本身外不吞任何业务异常。
        """
        try:
            self.win.after(0, callback)
        except (tk.TclError, RuntimeError):
            pass

    def reload(self) -> None:
        for child in self.win.winfo_children():
            child.destroy()
        st = self.app.settings
        # “最近已应用主题色”：仅实例首次 reload（哨兵为 None）时从已保存设置
        # 初始化；后续 reload 保留现值，不得从内存 settings.theme_color 覆盖——
        # 预览色经 apply_theme 即时写入内存但尚未“应用”，外部操作触发 reload
        # 后取消仍应回退最近已应用色（成功“应用”后在 _save 更新，见 _close）。
        if self._applied_theme_color is None:
            self._applied_theme_color = normalize_color(st.theme_color,
                                                        default=DEFAULT_THEME_COLOR)

        # 底部固定操作栏：先 pack（side=bottom）再 pack 滚动 outer，操作栏
        # 永远占据窗口底部剩余空间之外的一条，不随内容滚动、缩窗也可见。
        # 按钮在滚动 Canvas 外，因此不参与 _bind_wheel 的滚轮递归绑定。
        actions = tk.Frame(self.win, bg=BG_MAIN)
        actions.pack(side="bottom", fill="x", padx=12, pady=(0, 10))
        self.apply_button = tk.Button(actions, text="应用", command=self._save,
                                      bg=BG_DEEP, fg=FG_MAIN, relief="flat",
                                      font=("Microsoft YaHei UI", 9))
        self.apply_button.pack(side="right")
        self.cancel_button = tk.Button(actions, text="取消", command=self._close,
                                       bg=BG_DEEP, fg=FG_MAIN, relief="flat",
                                       font=("Microsoft YaHei UI", 9))
        self.cancel_button.pack(side="right", padx=(0, 8))

        # 滚动容器：内容高于窗口可视高度。外层 Frame 承接原 12px 留白（底部
        # 留白由操作栏负责），内含 Canvas 与右侧垂直 Scrollbar；Canvas 无高亮
        # 边框、背景沿用主色。
        outer = tk.Frame(self.win, bg=BG_MAIN)
        outer.pack(fill="both", expand=True, padx=12, pady=(8, 0))
        self._scroll_canvas = tk.Canvas(outer, bg=BG_MAIN, highlightthickness=0)
        scrollbar = tk.Scrollbar(outer, orient="vertical",
                                 command=self._scroll_canvas.yview)
        self._scroll_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self._scroll_canvas.pack(side="left", fill="both", expand=True)
        frame = tk.Frame(self._scroll_canvas, bg=BG_MAIN)
        self._settings_frame = frame
        self._scroll_window_id = self._scroll_canvas.create_window(
            (0, 0), window=frame, anchor="nw")
        # 内容尺寸变化 → 刷新 scrollregion；Canvas 尺寸变化 → 内容宽度跟随
        # Canvas（无横向滚动、无右侧大片空白），内容不被挤压成固定窄宽。
        frame.bind("<Configure>",
                   lambda _e: self._scroll_canvas.configure(
                       scrollregion=self._scroll_canvas.bbox("all")))
        self._scroll_canvas.bind(
            "<Configure>",
            lambda e: self._scroll_canvas.itemconfigure(
                self._scroll_window_id, width=e.width))

        self.vars["global_paused"] = tk.BooleanVar(value=st.global_paused)
        tk.Checkbutton(frame, text="全局暂停推送（后台采集与历史保留）",
                       variable=self.vars["global_paused"], bg=BG_MAIN, fg=FG_MAIN,
                       activebackground=BG_MAIN, activeforeground=FG_MAIN,
                       selectcolor=BG_DEEP).pack(anchor="w")
        self.vars["general_enabled"] = tk.BooleanVar(value=st.general_enabled)
        tk.Checkbutton(frame, text="全民热点流", variable=self.vars["general_enabled"],
                       bg=BG_MAIN, fg=FG_MAIN, activebackground=BG_MAIN,
                       activeforeground=FG_MAIN, selectcolor=BG_DEEP).pack(anchor="w")
        # 旧固定领域（ai/radar/military/politics）复选框已移除：新用户不预置任何
        # 兴趣；底层 interests 字段仅为旧 settings.json 升级兼容保留（不再展示、
        # 不再写回），兴趣一律由“个性化兴趣”向导/手动标签提供。

        # ---- 界面主题颜色：色盘选色立即预览，点“应用”才长期保存 ----
        tk.Label(frame, text="界面主题颜色", bg=BG_MAIN, fg=FG_MAIN,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(10, 2))
        theme_row = tk.Frame(frame, bg=BG_MAIN)
        theme_row.pack(anchor="w")
        self.theme_color_var = tk.StringVar(value=normalize_color(st.theme_color))
        self.theme_swatch = tk.Button(theme_row, text="选择颜色",
                                      command=self._choose_theme_color,
                                      bg=self.theme_color_var.get(),
                                      fg=derive_palette(st.theme_color)["foreground"],
                                      relief="flat", font=("Microsoft YaHei UI", 9),
                                      padx=8)
        self.theme_swatch.pack(side="left")
        self.theme_value_label = tk.Label(theme_row, text=self.theme_color_var.get(),
                                          bg=BG_MAIN, fg=FG_MUTED,
                                          font=("Microsoft YaHei UI", 9))
        self.theme_value_label.pack(side="left", padx=8)
        self.theme_reset_button = tk.Button(theme_row, text="恢复默认",
                                            command=self._reset_theme_color,
                                            bg=BG_DEEP, fg=FG_MAIN, relief="flat",
                                            font=("Microsoft YaHei UI", 9))
        self.theme_reset_button.pack(side="left", padx=8)
        tk.Label(frame, text="点击“选择颜色”打开系统色盘，整个界面（含提醒卡片/历史/设置）"
                             "立即预览；点击“应用”后长期保存，取消/关闭未应用的预览色会被"
                             "恢复。",
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=470, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 8)).pack(anchor="w")

        tk.Label(frame, text="推送阈值（留空使用默认）", bg=BG_MAIN, fg=FG_MAIN,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(10, 2))
        row = tk.Frame(frame, bg=BG_MAIN)
        row.pack(anchor="w")
        self.threshold_vars = {}
        defaults = self.app.scorer.cfg["thresholds"]
        for key, label in (("H_push", "出圈 H≥"), ("I_push", "联合 重要 I≥"),
                           ("R_push", "联合 相关 R≥")):
            tk.Label(row, text=label, bg=BG_MAIN, fg=FG_MAIN).pack(side="left", padx=(0, 2))
            current = st.thresholds.get(key, defaults.get(key, ""))
            var = tk.StringVar(value=str(current))
            self.threshold_vars[key] = var
            tk.Entry(row, textvariable=var, width=6).pack(side="left", padx=(0, 8))
        tk.Label(frame,
                 text="出圈 H 可独立推送；重要 I 与相关 R 必须同时达到阈值，"
                      "才会联合推送。",
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=470, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 8)).pack(anchor="w")

        tk.Label(frame, text="自动隐藏秒数", bg=BG_MAIN, fg=FG_MAIN).pack(anchor="w", pady=(10, 2))
        self.auto_hide_var = tk.StringVar(value=str(st.auto_hide_seconds))
        tk.Entry(frame, textvariable=self.auto_hide_var, width=8).pack(anchor="w")

        tk.Label(frame, text="采集间隔（分钟，按来源分级；留空保持现有值）", bg=BG_MAIN, fg=FG_MAIN,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(10, 2))
        fetch_row = tk.Frame(frame, bg=BG_MAIN)
        fetch_row.pack(anchor="w")
        self.fetch_vars = {}
        for grade, label in (("S", "S 级"), ("A", "A 级"), ("B", "B 级")):
            tk.Label(fetch_row, text=f"{label}：", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
            current = st.fetch_minutes.get(grade, 15)
            var = tk.StringVar(value=str(current))
            self.fetch_vars[grade] = var
            tk.Entry(fetch_row, textvariable=var, width=5).pack(side="left", padx=(0, 8))

        tk.Label(frame, text="免打扰时段", bg=BG_MAIN, fg=FG_MAIN,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(10, 2))
        dnd_row = tk.Frame(frame, bg=BG_MAIN)
        dnd_row.pack(anchor="w")
        self.dnd_enabled = tk.BooleanVar(value=st.dnd.enabled)
        tk.Checkbutton(dnd_row, text="启用", variable=self.dnd_enabled, bg=BG_MAIN, fg=FG_MAIN,
                       activebackground=BG_MAIN, activeforeground=FG_MAIN,
                       selectcolor=BG_DEEP).pack(side="left")
        self.dnd_start = tk.StringVar(value=st.dnd.start)
        self.dnd_end = tk.StringVar(value=st.dnd.end)
        tk.Label(dnd_row, text=" 从", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        tk.Entry(dnd_row, textvariable=self.dnd_start, width=7).pack(side="left")
        tk.Label(dnd_row, text=" 到", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        tk.Entry(dnd_row, textvariable=self.dnd_end, width=7).pack(side="left")
        tk.Label(frame, text="（24 小时制 HH:MM，可跨零点，如 23:00 到 07:00）",
                 bg=BG_MAIN, fg=FG_MUTED).pack(anchor="w")

        # ---- 通用模型服务（OpenAI 兼容；DeepSeek 为默认预设之一） ----
        tk.Label(frame, text="AI 模型服务（全应用统一配置，只需配置一次）",
                 bg=BG_MAIN, fg=FG_MAIN,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(10, 2))
        tk.Label(frame,
                 text="全部 AI 功能共用这一套配置：新闻标签、兴趣扩充、手动匹配、"
                      "AI 概述，以及联网补缺/媒体名称发现。更换服务商不影响已有"
                      "标签、偏好和历史数据。",
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=470, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 8)).pack(anchor="w", pady=(0, 4))
        model = ModelConfig.from_dict(st.model)
        # 回显已保存配置：预设（DeepSeek/OpenAI）留空的 base_url/model 显示
        # resolved() 后的实际生效值，避免看起来像未配置；custom 不凭空填值。
        if model.provider == "custom":
            display_cfg = model
        else:
            display_cfg = model.resolved()
        model_row = tk.Frame(frame, bg=BG_MAIN)
        model_row.pack(anchor="w")
        tk.Label(model_row, text="服务商：", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        self.model_provider_var = tk.StringVar(
            value=MODEL_PRESETS.get(model.provider, MODEL_PRESETS[DEFAULT_PROVIDER])["label"])
        provider_labels = [p["label"] for p in MODEL_PRESETS.values()]
        provider_combo = ttk.Combobox(model_row, textvariable=self.model_provider_var,
                                      values=provider_labels, width=22, state="readonly")
        provider_combo.pack(side="left", padx=(0, 8))
        provider_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_provider_selected())
        tk.Label(model_row, text="检测状态：", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        self.model_status_var = tk.StringVar(value=self._model_status_text())
        tk.Label(model_row, textvariable=self.model_status_var, bg=BG_MAIN,
                 fg=FG_BADGE, font=("Microsoft YaHei UI", 8)).pack(side="left")
        url_row = tk.Frame(frame, bg=BG_MAIN)
        url_row.pack(anchor="w", pady=(2, 0))
        tk.Label(url_row, text="Base URL：", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        self.model_base_var = tk.StringVar(value=display_cfg.base_url)
        self.model_base_entry = tk.Entry(url_row, textvariable=self.model_base_var, width=34)
        self.model_base_entry.pack(side="left")
        tk.Label(url_row, text="（自定义服务商必填，其余留空用预设）", bg=BG_MAIN,
                 fg=FG_MUTED).pack(side="left", padx=4)
        name_row = tk.Frame(frame, bg=BG_MAIN)
        name_row.pack(anchor="w", pady=(2, 0))
        tk.Label(name_row, text="模型名：", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        self.model_name_var = tk.StringVar(value=display_cfg.model)
        self.model_name_entry = tk.Entry(name_row, textvariable=self.model_name_var, width=20)
        self.model_name_entry.pack(side="left")
        tk.Label(name_row, text="（留空用预设默认模型）", bg=BG_MAIN,
                 fg=FG_MUTED).pack(side="left", padx=4)
        key_row = tk.Frame(frame, bg=BG_MAIN)
        key_row.pack(anchor="w", pady=(2, 0))
        tk.Label(key_row, text="API Key：", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        # 只回填本机保存值（掩码显示）；环境变量密钥绝不写入输入框/文件。
        self.model_key_var = tk.StringVar(value=model.api_key or "")
        tk.Entry(key_row, textvariable=self.model_key_var, show="*", width=36
                 ).pack(side="left")
        self.model_detect_button = tk.Button(key_row, text="检测模型", command=self._detect_model,
                                             bg=BG_DEEP, fg=FG_MAIN, relief="flat")
        self.model_detect_button.pack(side="left", padx=8)
        tk.Label(frame,
                 text="检测模型只验证连接；点击“应用”才会持久化。",
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=470, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 8)).pack(anchor="w")
        tk.Label(frame,
                 text="key 可留空改用环境变量：通用覆盖 %s，DeepSeek 预设兼容旧变量 %s；"
                      "key 不写入日志。此配置为全应用唯一 AI 配置（标签/兴趣扩充/"
                      "手动匹配/AI 概述共用）；联网补缺与媒体名称发现仅 DeepSeek "
                      "预设支持（官方 Search/Fetch），其他服务商仅本地匹配。"
                      "标签、偏好与历史数据保存在本机，更换模型服务不受影响。"
                 % (MODEL_API_KEY_ENV, DEEPSEEK_API_KEY_ENV),
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=470, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 8)).pack(anchor="w")
        # 联网补缺能力（DeepSeek 官方 Search/Fetch；其他服务商仅本地匹配）。
        self.web_capability_var = tk.StringVar(value=self._web_capability_text())
        tk.Label(frame, textvariable=self.web_capability_var, bg=BG_MAIN,
                 fg=FG_BADGE, wraplength=470, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 8, "bold")).pack(anchor="w", pady=(2, 0))

        # ---- 个性化兴趣域 ----
        tk.Label(frame, text="个性化兴趣", bg=BG_MAIN, fg=FG_MAIN,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(10, 2))
        interest_row = tk.Frame(frame, bg=BG_MAIN)
        interest_row.pack(anchor="w")
        tk.Button(interest_row, text="兴趣设置向导（种子标签 + AI 扩充）…",
                  command=self.app.open_setup_wizard, bg=BG_DEEP, fg=FG_MAIN,
                  relief="flat").pack(side="left")
        tk.Button(interest_row, text="提交漏推新闻…", command=self.app.open_submit_news,
                  bg=BG_DEEP, fg=FG_MAIN, relief="flat").pack(side="left", padx=8)
        add_row = tk.Frame(frame, bg=BG_MAIN)
        add_row.pack(anchor="w", pady=(4, 0))
        tk.Label(add_row, text="手动添加标签：", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        self.manual_tag_var = tk.StringVar()
        tk.Entry(add_row, textvariable=self.manual_tag_var, width=22).pack(side="left")
        tk.Button(add_row, text="添加", command=self._add_manual_tag, bg=BG_DEEP,
                  fg=FG_MAIN, relief="flat").pack(side="left", padx=4)
        self.interest_tags_text = tk.Text(frame, bg=BG_DEEP, fg=FG_MAIN, height=4,
                                          wrap="word", font=("Microsoft YaHei UI", 8),
                                          state="disabled")
        self.interest_tags_text.pack(fill="x", pady=(2, 0))
        self._refresh_interest_tags()

        # ---- 添加媒体订阅源（名称 / 官网 / 新闻链接 / RSS） ----
        tk.Label(frame, text="添加媒体订阅源（名称 / 官网 / 新闻链接 / RSS 地址）",
                 bg=BG_MAIN, fg=FG_MAIN,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(4, 2))
        media_row = tk.Frame(frame, bg=BG_MAIN)
        media_row.pack(anchor="w", fill="x")
        self.media_var = tk.StringVar()
        self.media_entry = tk.Entry(media_row, textvariable=self.media_var, width=34)
        self.media_entry.pack(side="left")
        self.media_button = tk.Button(media_row, text="发现订阅源",
                                      command=self._discover_media,
                                      bg=BG_DEEP, fg=FG_MAIN, relief="flat")
        self.media_button.pack(side="left", padx=8)
        self.media_status_var = tk.StringVar(value="")
        tk.Label(frame, textvariable=self.media_status_var, bg=BG_MAIN, fg=FG_BADGE,
                 wraplength=470, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 8)).pack(anchor="w")
        tk.Label(frame,
                 text="官网 / 新闻链接 / RSS 地址：后台发现并真实验证后接入（自动发现来源"
                      "不评级，事件保持待核验）。纯媒体名称需 DeepSeek 搜索官网候选，"
                      "由你确认 URL 后才会接入；取消选择不写入任何来源。",
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=470, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 8)).pack(anchor="w")

        tk.Label(frame, text="来源接入状态（feed 为空表示未接入，不伪造采集）",
                 bg=BG_MAIN, fg=FG_MAIN, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        self.sources_text = tk.Text(frame, bg=BG_DEEP, fg=FG_MAIN, height=10, wrap="none",
                                    font=("Microsoft YaHei UI", 8), state="disabled")
        self.sources_text.pack(fill="both", expand=True, pady=4)
        self.refresh_sources()
        # Windows 滚轮：滚动容器与全部后代控件递归绑定同一实例处理函数
        #（add="+" 不覆盖既有绑定；不用 bind_all，控件销毁后绑定随之消失）。
        self._bind_wheel(self._scroll_canvas)

    def _bind_wheel(self, widget) -> None:
        """递归把 widget 及其全部后代绑定到设置页滚轮处理（含滚动容器本身）。"""
        widget.bind("<MouseWheel>", self._on_settings_wheel, add="+")
        for child in widget.winfo_children():
            self._bind_wheel(child)

    def _on_settings_wheel(self, event) -> str:
        """Windows 滚轮滚动设置页：按 delta/120 计算滚动单位并驱动 Canvas。

        Windows 上 delta 为 120 的倍数（向上滚为正）；canvas 纵向按 "units"
        滚动与内容移动同向，故向上滚（正 delta）取负单位。delta 非 120 整数
        倍时按符号至少滚 1 个单位。返回 "break" 阻断事件继续传播。
        """
        units = int(event.delta / 120)
        if units == 0:
            units = 1 if event.delta > 0 else -1
        self._scroll_canvas.yview_scroll(-units, "units")
        return "break"

    def refresh_sources(self) -> None:
        if not hasattr(self, "sources_text"):
            return
        statuses = self.app.store.source_statuses()
        lines = []
        for src in self.app.registry.all_sources():
            feed = src.feed_url or "未接入（无已验证公开 feed）"
            run = statuses.get(src.source_id)
            run_text = ""
            if run:
                run_text = "｜最近采集：" + ("成功 " if run[0] else "失败 ") + str(run[1])[:40]
            if getattr(src, "discovered", False):
                # 动态来源（自动发现/用户添加）：grade=None 不评级。
                lines.append(f"【自动发现】[未分级] {src.name}"
                             f"｜发现状态：{_discovery_status_text(src.feed_status)}{run_text}")
                lines.append(f"      feed: {feed}"
                             + (f"｜官网: {src.homepage}" if getattr(src, "homepage", "") else ""))
                continue
            mark = "【虚构演示】" if src.demo_only else ""
            local = "｜地方媒体（排除）" if src.excluded_local else ""
            lines.append(f"{mark}[{src.grade or '?'}] {src.name}{local}{run_text}")
            lines.append(f"      feed: {feed}")
        self.sources_text.configure(state="normal")
        self.sources_text.delete("1.0", "end")
        self.sources_text.insert("1.0", "\n".join(lines))
        self.sources_text.configure(state="disabled")

    # ---- 联网补缺能力与添加媒体（设置页） ----
    def _web_capability_text(self) -> str:
        """联网补缺能力说明：DeepSeek 且密钥有效 → 可用；否则仅本地匹配。"""
        try:
            retriever = self.app._build_web_retriever()
        except Exception:  # noqa: BLE001
            return "联网补缺：不可用（仅本地匹配）：模型配置异常"
        reason = retriever.unavailable_reason()
        if reason:
            return f"联网补缺：不可用（仅本地匹配）——{reason}"
        return "联网补缺：可用（DeepSeek 官方 Search/Fetch；提交本地未命中时自动找回）"

    def _discover_media(self) -> None:
        """添加媒体入口：URL 直接后台发现；纯名称先 DeepSeek 搜索官网候选。

        名称候选必须经 MediaCandidateDialog 由用户确认 URL；取消选择不写入
        任何来源。联网与搜索只在后台线程执行，结果经 _after_ui 安全回主
        线程（搜索完成前窗口已关闭时不报错）。
        """
        raw = self.media_var.get().strip()
        if not raw:
            messagebox.showinfo("热点哨兵",
                                "请输入媒体名称、官网、新闻链接或 RSS 地址。",
                                parent=self.win)
            return
        if raw.lower().startswith(("http://", "https://")):
            self._start_media_discovery(raw, "")
            return
        # 纯文本名称：需要 DeepSeek 搜索官网候选并由用户确认。
        try:
            retriever = self.app._build_web_retriever()
        except Exception:  # noqa: BLE001
            retriever = None
        if retriever is None or not retriever.available():
            reason = retriever.unavailable_reason() if retriever is not None else "模型配置异常"
            self.media_status_var.set(f"名称搜索不可用（{reason[:60]}）；"
                                      "可直接粘贴官网 / 新闻链接 / RSS 地址。")
            return
        self.media_button.configure(state="disabled")
        self.media_status_var.set("正在搜索官网候选…（后台执行）")

        def worker() -> None:
            try:
                candidates = search_official_sites(raw, retriever)
            except Exception as exc:  # noqa: BLE001 - 搜索失败明确提示，不写来源
                self._after_ui(lambda e=exc: self._name_search_done(None, str(e)))
                return
            self._after_ui(lambda c=candidates: self._name_search_done(c, ""))

        threading.Thread(target=worker, daemon=True, name="media-name-search").start()

    def _name_search_done(self, candidates, error: str) -> None:
        try:
            self.media_button.configure(state="normal")
        except tk.TclError:
            return
        if error:
            self.media_status_var.set(f"名称搜索失败：{error[:70]}；"
                                      "可直接粘贴官网 / RSS 地址。")
            return
        if not candidates:
            self.media_status_var.set("未搜索到官网候选，可直接粘贴官网 / RSS 地址。")
            return
        self.media_status_var.set(f"找到 {len(candidates)} 个候选，请确认官网地址")
        MediaCandidateDialog(self.win, candidates,
                             on_confirm=self._start_media_discovery,
                             on_cancel=lambda: self.media_status_var.set(
                                 "已取消：未接入任何来源"))

    def _start_media_discovery(self, url: str, site_name: str = "") -> None:
        """用户确认（或直接粘贴 URL）后启动后台发现；同源任务自动去重。"""
        started, why = self.app.start_source_discovery(url, site_name)
        if started:
            self.media_status_var.set("发现任务已在后台进行…（完成后此处与来源列表刷新）")
            self.media_var.set("")
        else:
            self.media_status_var.set(f"未启动：{why}")

    def on_discovery_done(self, result) -> None:
        """后台发现完成回调（Tk 主线程）：刷新状态文本与来源列表。"""
        try:
            if getattr(result, "ok", False) and getattr(result, "feed_url", ""):
                self.media_status_var.set("订阅源已接入：" + str(result.feed_url)[:70])
            else:
                self.media_status_var.set("暂未找到可用订阅源（"
                                          + str(getattr(result, "reason", ""))[:60]
                                          + "）；可稍后重试或换用其他地址。")
            self.refresh_sources()
        except tk.TclError:
            pass

    _TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

    # ---- 通用模型服务（设置页） ----
    def _label_to_provider(self) -> str:
        label = self.model_provider_var.get()
        for key, preset in MODEL_PRESETS.items():
            if preset["label"] == label:
                return key
        return DEFAULT_PROVIDER

    def _on_provider_selected(self) -> None:
        """切换服务商：base_url/模型名回填预设默认（custom 清空待用户填写）。"""
        provider = self._label_to_provider()
        preset = MODEL_PRESETS[provider]
        self.model_base_var.set(preset["base_url"])
        self.model_name_var.set(preset["model"])

    def _collect_model_config(self) -> ModelConfig:
        return ModelConfig(provider=self._label_to_provider(),
                           base_url=self.model_base_var.get().strip(),
                           model=self.model_name_var.get().strip(),
                           api_key=self.model_key_var.get().strip())

    def _model_status_text(self) -> str:
        """重开设置时的状态回显：明确 API Key 的保存来源，反馈不含 key 本身。

        - 本机已保存：掩码回填输入框，状态注明“已保存（掩码显示）”；
        - key 仅来自环境变量：明确提示，且绝不把环境变量密钥写入输入框/文件；
        - 两者都无：明确“尚未保存 API Key”。
        """
        cfg = ModelConfig.from_dict(self.app.settings.model)
        if (cfg.api_key or "").strip():
            return "已加载本机保存配置，API Key 已保存（掩码显示）"
        try:
            env_only = bool(cfg.effective_key())
        except Exception:
            env_only = False
        if env_only:
            return "正在使用环境变量，未在本机保存 API Key"
        return "尚未保存 API Key"

    def _detect_model(self) -> None:
        """模型检测（异步）：先列模型，再小对话探测；结果只提示，不改配置。"""
        cfg = self._collect_model_config()
        self.model_status_var.set("检测中…")
        self.model_detect_button.configure(state="disabled")

        def worker() -> None:
            client = ModelClient(cfg)
            try:
                names = client.list_models()
                detail = f"服务可用，共 {len(names)} 个模型"
                if names:
                    detail += "；示例：" + "、".join(names[:3])
            except Exception as exc:
                self.app.root.after(0, lambda: self._detect_done(False, f"列表失败：{exc}"))
                return
            try:
                client.update_config(cfg)
                reply = client.ping()
                detail += f"；对话探测回复：{reply[:12]}"
            except Exception as exc:
                detail += f"；但对话探测失败：{exc}"
            self.app.root.after(0, lambda: self._detect_done(True, detail))

        threading.Thread(target=worker, daemon=True, name="model-detect").start()

    def _detect_done(self, ok: bool, detail: str) -> None:
        try:
            self.model_detect_button.configure(state="normal")
            self.model_status_var.set(("检测通过｜" if ok else "检测失败｜") + detail[:80])
        except tk.TclError:
            pass

    def _refresh_interest_tags(self) -> None:
        """展示当前兴趣档案（按角色分组，含展示名与角色先验说明）。"""
        if not hasattr(self, "interest_tags_text"):
            return
        profile = self.app.prefs.profile()
        self.app.tag_registry.refresh()
        role_titles = {"seed_tags": "种子", "manual_tags": "手动",
                       "submission_tags": "补投", "expanded_tags": "AI扩充"}
        lines = []
        for attr, title in role_titles.items():
            tags = getattr(profile, attr)
            if tags:
                names = self.app.tag_registry.displays(tags)
                lines.append(f"{title}：{'、'.join(names)}")
        text = "\n".join(lines) if lines else "（尚未建立兴趣域：点击上方向导开始）"
        self.interest_tags_text.configure(state="normal")
        self.interest_tags_text.delete("1.0", "end")
        self.interest_tags_text.insert("1.0", text)
        self.interest_tags_text.configure(state="disabled")

    def _add_manual_tag(self) -> None:
        """手动新增标签：与 AI 标签同一套机制，但具明确兴趣先验。"""
        raw = self.manual_tag_var.get().strip()
        if not raw:
            messagebox.showinfo("热点哨兵", "请输入标签文字。", parent=self.win)
            return
        cid = self.app.tag_registry.register(raw, origin="user")
        if not cid:
            messagebox.showinfo("热点哨兵", "该标签无法规范化为有效标签。", parent=self.win)
            return
        self.app.prefs.add_tags([cid], role="manual")
        self.app.tag_registry.save()
        self.manual_tag_var.set("")
        self._refresh_interest_tags()
        messagebox.showinfo("热点哨兵",
                            f"标签“{self.app.tag_registry.display(cid)}”已加入兴趣"
                            "（手动标签具较高初始权重，即刻影响后续推荐）。", parent=self.win)

    def _choose_theme_color(self) -> None:
        """打开 Windows 系统色盘（tkinter.colorchooser）；取消则完全不变。

        选中后仅即时预览（apply_theme 不写 settings.json）；只有点击
        “应用”才把颜色写入 settings.json 长期保留。
        """
        current = normalize_color(self.theme_color_var.get(), default=DEFAULT_THEME_COLOR)
        try:
            result = colorchooser.askcolor(color=current, parent=self.win,
                                           title="选择界面主题颜色")
        except Exception:
            log.exception("打开颜色选择器失败")
            return
        if not result or not result[1]:
            return  # 用户取消：界面与设置完全不变
        new_color = normalize_color(result[1], default=current)
        self.theme_color_var.set(new_color)
        self.theme_value_label.configure(text=new_color)
        self.app.apply_theme(new_color)

    def _reset_theme_color(self) -> None:
        """恢复默认砖红色：立即预览；仍需点击“应用”才持久化。"""
        self.theme_color_var.set(DEFAULT_THEME_COLOR)
        self.theme_value_label.configure(text=DEFAULT_THEME_COLOR)
        self.app.apply_theme(DEFAULT_THEME_COLOR)

    def _save(self) -> None:
        # ---- 原子保存：界面值先写入候选副本，全部校验 + 落盘成功后才替换
        # app.settings。任何一步失败，运行内存对象与文件都不出现“半保存”
        # 状态（报错且可继续修改重试）。窗口保持打开。
        candidate = copy.deepcopy(self.app.settings)
        candidate.global_paused = self.vars["global_paused"].get()
        candidate.general_enabled = self.vars["general_enabled"].get()
        # 旧固定领域不再从设置页写回（复选框已移除）；已有旧文件中的 interests
        # 原样保留在候选.interests，仅作旧数据兼容。

        # ---- 先做全量校验，全部通过才落盘 ----
        errors: list[str] = []
        thresholds = {}
        for key, var in self.threshold_vars.items():
            raw = var.get().strip()
            if raw == "":
                continue
            try:
                thresholds[key] = float(raw)
            except ValueError:
                errors.append(f"推送阈值 {key} 不是数字：{raw!r}")
        auto_hide = candidate.auto_hide_seconds
        raw = self.auto_hide_var.get().strip()
        if raw:
            try:
                auto_hide = max(3, int(raw))
            except ValueError:
                errors.append(f"自动隐藏秒数不是整数：{raw!r}")
        fetch_minutes = {}
        for grade in ("S", "A", "B"):
            raw = self.fetch_vars[grade].get().strip()
            if raw == "":
                continue
            try:
                val = float(raw)
            except ValueError:
                errors.append(f"{grade} 级采集分钟数不是数字：{raw!r}")
                continue
            if not val > 0:
                errors.append(f"{grade} 级采集分钟数必须为正数：{raw!r}")
                continue
            fetch_minutes[grade] = int(val) if val == int(val) else val
        dnd_start = self.dnd_start.get().strip() or "23:00"
        dnd_end = self.dnd_end.get().strip() or "07:00"
        for label, value in (("免打扰开始", dnd_start), ("免打扰结束", dnd_end)):
            if not self._TIME_RE.match(value):
                errors.append(f"{label}时间格式应为 24 小时制 HH:MM（如 23:00），当前为：{value!r}")
        if errors:
            messagebox.showerror("热点哨兵｜设置无效",
                                 "以下输入有误，尚未保存：\n" + "\n".join(errors),
                                 parent=self.win)
            return

        # ---- 校验通过，全部写入候选并落盘 ----
        model_cfg = self._collect_model_config()
        if model_cfg.provider == "custom" and not model_cfg.base_url:
            messagebox.showerror("热点哨兵｜设置无效",
                                 "自定义服务商必须填写 Base URL（http/https）。",
                                 parent=self.win)
            return
        candidate.thresholds = thresholds
        candidate.auto_hide_seconds = auto_hide
        candidate.fetch_minutes.update(fetch_minutes)
        candidate.dnd.enabled = self.dnd_enabled.get()
        candidate.dnd.start, candidate.dnd.end = dnd_start, dnd_end
        candidate.model = model_cfg.to_dict()
        candidate.theme_color = normalize_color(self.theme_color_var.get(),
                                                default=DEFAULT_THEME_COLOR)
        try:
            self.app.settings_store.save(candidate)
        except Exception as exc:  # noqa: BLE001 - 落盘失败必须明确报错，不得假称成功
            log.exception("设置保存失败")
            messagebox.showerror(
                "热点哨兵｜设置保存失败",
                f"设置保存失败（{type(exc).__name__}），本次修改未持久化，"
                "请检查文件/目录权限后重试。",
                parent=self.win)
            return
        # 落盘成功才替换运行内存对象，并同步运行参数（评分立即生效，
        # 采集频率下一轮生效）；按新模型配置重建模型服务（摘要/打标/兴趣
        # 扩充共用），key 不写入日志。
        self.app.settings = candidate
        self.app._rebuild_model_services()
        self.app._update_tab_text()
        self.model_status_var.set("已保存并生效")
        self.web_capability_var.set(self._web_capability_text())
        # 主题颜色与设置一起落盘后应用（预览色与已保存色此刻一致）；
        # 同步“最近已应用主题色”，之后取消/关闭不再回退本次应用。
        self._applied_theme_color = candidate.theme_color
        self.app.apply_theme(candidate.theme_color)
        messagebox.showinfo(
            "热点哨兵",
            "设置已应用并保存：评分立即生效，采集下一轮生效；模型服务商/Base URL/"
            "模型名/API Key 已保存，模型服务已按新配置重建（标签/兴趣扩充/摘要"
            "共用），重新打开设置会回显（Key 掩码显示）；主题颜色已保存。",
            parent=self.win)

    def _close(self) -> None:
        # 取消与右上角关闭共用同一路径：先恢复“最近已应用主题色”，丢弃未
        # 应用的颜色预览（其余未应用的界面修改随窗口销毁一并丢弃）；成功
        # “应用”后再取消则保留刚应用的主题与设置。
        self.app.apply_theme(self._applied_theme_color)
        self.app.settings_win = None
        self.win.destroy()


class SetupWizard:
    """个性化初始化向导：配置模型 → 填写种子标签 → 确认 AI 扩充兴趣域。

    两步在同一窗口内顺序展示（第一步“下一步”进入第二步，可返回修改）：
    - 第一步：服务商 / Base URL / 模型名 / API Key + 检测模型。检测为可选；
      跳过模型配置时种子标签依然即时生效（旧版关键词评分继续可用），
      AI 打标/扩充/摘要可稍后在设置中配置。
    - 第二步：种子标签输入（顿号/逗号/空格分隔）→ “AI 扩充兴趣域”在后台
      线程生成候选 → 勾选确认（默认全选，取消勾选即删除）→ 完成。
    种子标签权重较高，AI 扩充标签权重较温和；旧固定领域已迁移为种子。
    """

    def __init__(self, app: SentinelApp):
        self.app = app
        self.expanded_vars: list[tuple[str, tk.BooleanVar]] = []
        self.expanding = False
        self.win = tk.Toplevel(app.root)
        self.win.title("热点哨兵｜个性化初始化")
        self.win.geometry("560x540")
        self.win.configure(bg=BG_MAIN)
        # 不 transient 到隐藏 root：root 被 withdraw 时 Windows 会让 Toplevel
        # 一并 withdrawn（用户看不到向导）；创建后显式 deiconify + lift + focus。
        self.win.protocol("WM_DELETE_WINDOW", self._close)
        self.frame = tk.Frame(self.win, bg=BG_MAIN)
        self.frame.pack(fill="both", expand=True, padx=14, pady=10)
        self._build_step1()
        self.win.deiconify()
        self.win.lift()
        self.win.focus_set()

    # SentinelApp 以 wizard_win.winfo_exists()/lift() 判定与置前窗口（转发）。
    def winfo_exists(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def lift(self) -> None:
        try:
            self.win.lift()
        except tk.TclError:
            pass

    # ---- 第一步：模型 ----
    def _build_step1(self) -> None:
        for child in self.frame.winfo_children():
            child.destroy()
        cfg = ModelConfig.from_dict(self.app.settings.model)
        tk.Label(self.frame, text="第一步：配置并选择可用模型", bg=BG_MAIN, fg=FG_MAIN,
                 font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w")
        tk.Label(self.frame,
                 text="热点哨兵支持 OpenAI 兼容格式的模型服务（DeepSeek 为默认预设之一）。"
                      "这是全应用唯一的 AI 配置，只需配置一次：新闻标签生成、初始兴趣域"
                      "扩充、手动标签匹配、AI 概述与联网补缺/媒体名称发现全部共用。"
                      "（联网补缺与媒体名称发现仅 DeepSeek 预设支持官方 Search/Fetch。）"
                      "标签、偏好与历史数据保存在本机，更换模型服务不受影响。",
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=520, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=(4, 8))
        prow = tk.Frame(self.frame, bg=BG_MAIN)
        prow.pack(anchor="w")
        tk.Label(prow, text="服务商：", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        self.provider_var = tk.StringVar(
            value=MODEL_PRESETS.get(cfg.provider, MODEL_PRESETS[DEFAULT_PROVIDER])["label"])
        combo = ttk.Combobox(prow, textvariable=self.provider_var,
                             values=[p["label"] for p in MODEL_PRESETS.values()],
                             width=24, state="readonly")
        combo.pack(side="left")
        combo.bind("<<ComboboxSelected>>", lambda _e: self._on_provider())
        urow = tk.Frame(self.frame, bg=BG_MAIN)
        urow.pack(anchor="w", pady=(6, 0))
        tk.Label(urow, text="Base URL：", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        self.base_var = tk.StringVar(value=cfg.base_url)
        tk.Entry(urow, textvariable=self.base_var, width=38).pack(side="left")
        nrow = tk.Frame(self.frame, bg=BG_MAIN)
        nrow.pack(anchor="w", pady=(6, 0))
        tk.Label(nrow, text="模型名：", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        self.name_var = tk.StringVar(value=cfg.model)
        tk.Entry(nrow, textvariable=self.name_var, width=22).pack(side="left")
        krow = tk.Frame(self.frame, bg=BG_MAIN)
        krow.pack(anchor="w", pady=(6, 0))
        tk.Label(krow, text="API Key：", bg=BG_MAIN, fg=FG_MAIN).pack(side="left")
        self.key_var = tk.StringVar(value=cfg.api_key or "")
        tk.Entry(krow, textvariable=self.key_var, show="*", width=36).pack(side="left")
        drow = tk.Frame(self.frame, bg=BG_MAIN)
        drow.pack(anchor="w", pady=(6, 0))
        self.detect_button = tk.Button(drow, text="检测模型", command=self._detect,
                                       bg=BG_DEEP, fg=FG_MAIN, relief="flat")
        self.detect_button.pack(side="left")
        self.detect_var = tk.StringVar(value="")
        tk.Label(drow, textvariable=self.detect_var, bg=BG_MAIN, fg=FG_BADGE,
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=8)
        tk.Label(self.frame,
                 text="提示：也可稍后在设置中配置模型。跳过模型配置时，种子标签依然立即"
                      "生效（旧版关键词评分继续可用），但 AI 打标/扩充/摘要暂不可用。",
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=520, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 8)).pack(anchor="w", pady=(8, 0))
        nav = tk.Frame(self.frame, bg=BG_MAIN)
        nav.pack(side="bottom", fill="x", pady=(10, 0))
        tk.Button(nav, text="下一步：填写兴趣标签 →", command=self._to_step2,
                  bg=BG_DEEP, fg=FG_MAIN, relief="flat").pack(side="right")
        tk.Button(nav, text="跳过向导（稍后在设置中配置）", command=self._skip,
                  bg=BG_DEEP, fg=FG_MAIN, relief="flat").pack(side="left")

    def _label_to_provider(self) -> str:
        label = self.provider_var.get()
        for key, preset in MODEL_PRESETS.items():
            if preset["label"] == label:
                return key
        return DEFAULT_PROVIDER

    def _on_provider(self) -> None:
        preset = MODEL_PRESETS[self._label_to_provider()]
        self.base_var.set(preset["base_url"])
        self.name_var.set(preset["model"])

    def _collect_config(self) -> ModelConfig:
        return ModelConfig(provider=self._label_to_provider(),
                           base_url=self.base_var.get().strip(),
                           model=self.name_var.get().strip(),
                           api_key=self.key_var.get().strip())

    def _detect(self) -> None:
        """模型检测（异步）：列模型 + 小对话探测；结果只提示，不改配置。"""
        cfg = self._collect_config()
        self.detect_var.set("检测中…")
        self.detect_button.configure(state="disabled")

        def worker() -> None:
            client = ModelClient(cfg)
            try:
                names = client.list_models()
                detail = f"模型列表可用（{len(names)} 个）"
            except Exception as exc:
                self.win.after(0, lambda e=exc: self._detect_done(False, f"失败：{e}"))
                return
            try:
                client.ping()
                detail += "；对话探测通过"
            except Exception as exc:
                detail += f"；对话探测失败：{exc}"
            self.win.after(0, lambda d=detail: self._detect_done(True, d))

        threading.Thread(target=worker, daemon=True, name="wizard-detect").start()

    def _detect_done(self, ok: bool, detail: str) -> None:
        try:
            self.detect_button.configure(state="normal")
            self.detect_var.set(("✓ " if ok else "✗ ") + detail[:70])
        except tk.TclError:
            pass

    def _save_model(self) -> bool:
        """把第一步的模型配置写入设置（检测为可选）；返回是否通过基础校验。"""
        cfg = self._collect_config()
        if cfg.provider == "custom" and not cfg.base_url:
            messagebox.showinfo("热点哨兵", "自定义服务商必须填写 Base URL。",
                                parent=self.win)
            return False
        self.app.settings.model = cfg.to_dict()
        return True

    def _skip(self) -> None:
        """跳过向导：只保存模型配置（若有效），标记初始化完成，不建兴趣域。"""
        self._save_model()
        self.app.settings.personalization_initialized = True
        self.app.settings_store.save(self.app.settings)
        self.app._rebuild_model_services()
        self.app.personalization_ready = True
        self._close()

    # ---- 第二步：兴趣域 ----
    def _to_step2(self) -> None:
        if not self._save_model():
            return
        self.app._rebuild_model_services()
        self._build_step2()

    def _build_step2(self) -> None:
        for child in self.frame.winfo_children():
            child.destroy()
        profile = self.app.prefs.profile()
        existing_seeds = self.app.tag_registry.displays(profile.seed_tags)
        tk.Label(self.frame, text="第二步：填写明确兴趣标签，并确认 AI 扩充兴趣域",
                 bg=BG_MAIN, fg=FG_MAIN,
                 font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w")
        tk.Label(self.frame,
                 text="种子标签是你的兴趣中心（权重较高），可用顿号、逗号或空格分隔，"
                      "支持任意专业方向（如：半导体、天文学、量化投资、排球）。",
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=520, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=(4, 6))
        self.seed_text = tk.Text(self.frame, bg=BG_DEEP, fg=FG_MAIN, height=4, wrap="word",
                                 font=("Microsoft YaHei UI", 10), insertbackground=FG_MAIN)
        self.seed_text.pack(fill="x")
        if existing_seeds:
            self.seed_text.insert("1.0", "、".join(existing_seeds))
        actions = tk.Frame(self.frame, bg=BG_MAIN)
        actions.pack(anchor="w", pady=(6, 0))
        self.expand_button = tk.Button(actions, text="AI 扩充兴趣域 →",
                                       command=self._expand_interests,
                                       bg=BG_DEEP, fg=FG_MAIN, relief="flat")
        self.expand_button.pack(side="left")
        self.expand_var = tk.StringVar(value="")
        tk.Label(actions, textvariable=self.expand_var, bg=BG_MAIN, fg=FG_BADGE,
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=8)
        tk.Label(self.frame, text="AI 扩充候选（勾选确认；取消勾选即删除该项）：",
                 bg=BG_MAIN, fg=FG_MAIN, font=("Microsoft YaHei UI", 9, "bold")
                 ).pack(anchor="w", pady=(10, 2))
        tk.Label(self.frame,
                 text="尚未生成。点击上方按钮后，AI 会围绕种子标签提出子主题与相邻方向"
                      "候选；扩充标签初始权重较温和，后续可随时在设置中调整。",
                 bg=BG_DEEP, fg=FG_MUTED, wraplength=500, justify="left",
                 anchor="w", font=("Microsoft YaHei UI", 8)).pack(fill="x")
        self.candidates_frame = tk.Frame(self.frame, bg=BG_MAIN)
        self.candidates_frame.pack(fill="both", expand=True, pady=(2, 0))
        nav = tk.Frame(self.frame, bg=BG_MAIN)
        nav.pack(side="bottom", fill="x", pady=(10, 0))
        tk.Button(nav, text="← 返回模型设置", command=self._build_step1,
                  bg=BG_DEEP, fg=FG_MAIN, relief="flat").pack(side="left")
        tk.Button(nav, text="完成，开始个性化推送", command=self._finish,
                  bg=BG_DEEP, fg=FG_MAIN, relief="flat").pack(side="right")

    def _expand_interests(self) -> None:
        """后台线程调用 AI 扩充；候选以勾选框呈现（默认全选，可删）。"""
        if self.expanding:
            return
        raw = self.seed_text.get("1.0", "end").strip()
        seeds = [s for s in re.split(r"[、,，;；\s]+", raw) if s.strip()]
        if not seeds:
            messagebox.showinfo("热点哨兵", "请先填写至少一个种子标签。", parent=self.win)
            return
        self.expanding = True
        self.expand_button.configure(state="disabled")
        self.expand_var.set("AI 扩充中…")

        def worker() -> None:
            expander = InterestExpander(self.app.model_client, self.app.tag_registry)
            try:
                canonical = expander.expand(seeds)
                names = self.app.tag_registry.displays(canonical)
                self.win.after(0, lambda n=names, c=canonical: self._expand_done(n, c))
            except Exception as exc:
                self.win.after(0, lambda e=exc: self._expand_done(None, None, str(e)))

        threading.Thread(target=worker, daemon=True, name="wizard-expand").start()

    def _expand_done(self, names, canonical, error: str = "") -> None:
        self.expanding = False
        try:
            self.expand_button.configure(state="normal")
        except tk.TclError:
            return
        if names is None:
            self.expand_var.set(f"扩充失败：{error[:60]}（可直接完成，稍后重试）")
            return
        self.expand_var.set(f"生成 {len(names)} 个候选，请勾选确认")
        for child in self.candidates_frame.winfo_children():
            child.destroy()
        self.expanded_vars = []
        for name, cid in zip(names, canonical):
            var = tk.BooleanVar(value=True)
            row = tk.Frame(self.candidates_frame, bg=BG_MAIN)
            row.pack(anchor="w")
            tk.Checkbutton(row, text=name, variable=var, bg=BG_MAIN, fg=FG_MAIN,
                           activebackground=BG_MAIN, activeforeground=FG_MAIN,
                           selectcolor=BG_DEEP).pack(anchor="w")
            self.expanded_vars.append((cid, var))

    def _finish(self) -> None:
        raw = self.seed_text.get("1.0", "end").strip()
        seeds = [s for s in re.split(r"[、,，;；\s]+", raw) if s.strip()]
        if not seeds:
            messagebox.showinfo("热点哨兵", "请至少填写一个种子标签（兴趣中心）。", parent=self.win)
            return
        seed_ids = []
        for s in seeds:
            cid = self.app.tag_registry.register(s, origin="user")
            if cid and cid not in seed_ids:
                seed_ids.append(cid)
        profile = self.app.prefs.profile()
        profile.seed_tags = seed_ids
        expanded = [cid for cid, var in self.expanded_vars if var.get()]
        profile.expanded_tags = [c for c in expanded if c not in seed_ids]
        self.app.prefs.save_profile(profile)
        self.app.tag_registry.save()
        self.app.settings.personalization_initialized = True
        self.app.settings_store.save(self.app.settings)
        self.app._rebuild_model_services()
        self.app.personalization_ready = True
        messagebox.showinfo(
            "热点哨兵",
            "个性化初始化完成：\n"
            f"· 种子标签 {len(seed_ids)} 个（兴趣中心，较高权重）\n"
            f"· AI 扩充 {len(profile.expanded_tags)} 个（较温和权重）\n"
            "推送卡片与历史事件中的爱心/不感兴趣会持续修正后续推荐；"
            "随时可在设置中添加或调整标签。",
            parent=self.win)
        if self.app.settings_win is not None and self.app.settings_win.winfo_exists():
            self.app.settings_win._refresh_interest_tags()
        self._close()

    def _close(self) -> None:
        self.app.wizard_win = None
        self.win.destroy()


class SubmitWindow:
    """手动提交漏推新闻：较强正反馈 + 漏推环节记录 + 最佳相似事件即时推送。"""

    def __init__(self, app: SentinelApp):
        self.app = app
        self.submitting = False
        self.win = tk.Toplevel(app.root)
        self.win.title("热点哨兵｜提交漏推新闻")
        self.win.geometry("540x440")
        self.win.configure(bg=BG_MAIN)
        # 不 transient 到隐藏 root：root 被 withdraw（托盘常驻）时 Windows 会让
        # Toplevel 一并进入 withdrawn（state=withdrawn、viewable=0、geometry=1x1），
        # 用户看不到任何输入栏；创建后显式 deiconify + lift + focus 保证可见。
        self.win.protocol("WM_DELETE_WINDOW", self._close)
        frame = tk.Frame(self.win, bg=BG_MAIN)
        frame.pack(fill="both", expand=True, padx=14, pady=10)
        tk.Label(frame, text="提交你发现、但软件没有推送的新闻", bg=BG_MAIN, fg=FG_MAIN,
                 font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w")
        tk.Label(frame,
                 text="提交后：本地未命中时会尝试联网找回；找回后立即推送最佳匹配，"
                      "并在后台尝试发现媒体订阅源。该新闻全部标签获得较强正反馈"
                      "（改善后续召回），同时记录漏推环节供分析；也不会因此绕过"
                      "信源与核验规则。",
                 bg=BG_MAIN, fg=FG_MUTED, wraplength=500, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=(4, 8))
        tk.Label(frame, text="新闻链接（可选）：", bg=BG_MAIN, fg=FG_MAIN).pack(anchor="w")
        self.url_var = tk.StringVar()
        tk.Entry(frame, textvariable=self.url_var, width=60).pack(fill="x")
        tk.Label(frame, text="标题（必填）：", bg=BG_MAIN, fg=FG_MAIN).pack(anchor="w", pady=(6, 0))
        self.title_var = tk.StringVar()
        tk.Entry(frame, textvariable=self.title_var, width=60).pack(fill="x")
        tk.Label(frame, text="摘要 / 内容概述（可选）：", bg=BG_MAIN, fg=FG_MAIN).pack(
            anchor="w", pady=(6, 0))
        self.summary_text = tk.Text(frame, bg=BG_DEEP, fg=FG_MAIN, height=5, wrap="word",
                                    font=("Microsoft YaHei UI", 9),
                                    insertbackground=FG_MAIN)
        self.summary_text.pack(fill="both", expand=True, pady=(2, 4))
        self.result_var = tk.StringVar(value="")
        tk.Label(frame, textvariable=self.result_var, bg=BG_MAIN, fg=FG_BADGE,
                 wraplength=500, justify="left", anchor="w",
                 font=("Microsoft YaHei UI", 8)).pack(fill="x")
        nav = tk.Frame(frame, bg=BG_MAIN)
        nav.pack(side="bottom", fill="x", pady=(8, 0))
        self.submit_button = tk.Button(nav, text="提交", command=self._submit,
                                       bg=BG_DEEP, fg=FG_MAIN, relief="flat")
        self.submit_button.pack(side="right")
        tk.Button(nav, text="关闭", command=self._close, bg=BG_DEEP, fg=FG_MAIN,
                  relief="flat").pack(side="left")
        self.win.deiconify()
        self.win.lift()
        self.win.focus_set()

    # SentinelApp 以 submit_win.winfo_exists()/lift() 判定与置前窗口（转发）。
    def winfo_exists(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def lift(self) -> None:
        try:
            self.win.lift()
        except tk.TclError:
            pass

    def _after_ui(self, callback) -> None:
        """后台 worker 完成/失败回调统一经此投递 Tk 主线程。

        窗口已销毁（TclError）或应用退出、主循环已停（RuntimeError）时安静
        丢弃本次 UI 回调：后台提交与数据库写入此时均已完成，仅界面提示
        不再必要；除投递本身外不吞任何业务异常。
        """
        try:
            self.win.after(0, callback)
        except (tk.TclError, RuntimeError):
            pass

    def _submit(self) -> None:
        if self.submitting:
            return
        url = self.url_var.get().strip()
        title = self.title_var.get().strip()
        summary = self.summary_text.get("1.0", "end").strip()
        if not title:
            messagebox.showinfo("热点哨兵",
                                "请填写新闻标题；链接可辅助定位，但不能替代标题。",
                                parent=self.win)
            return
        if url and not url.startswith(("http://", "https://")):
            messagebox.showinfo("热点哨兵", "链接需以 http:// 或 https:// 开头（可留空）。",
                                parent=self.win)
            return
        self.submitting = True
        self.submit_button.configure(state="disabled")
        self.result_var.set("分析中…（先本地检索；未命中且联网可用时尝试 DeepSeek"
                            " Search/Fetch 找回，绝不虚构新闻）")

        def worker() -> None:
            # SQLite 连接不能跨线程共用（app.store 属 Tk 主线程）：沿用
            # _create_worker_pipeline 约定，在 worker 内部创建私有 Store，
            # 成功/失败都经 with 关闭。偏好服务绑定 worker 连接读反馈/提交
            # 记录，兴趣档案复用带锁的 app.profile_store（不另建实例造成
            # 进程内档案分叉）；联网补缺同样只在 worker 线程发起；结果仍经
            # _after_ui 安全送回 Tk 主线程（提交完成前窗口已关闭时不报错）。
            try:
                with Store(Path(self.app.data_dir) / "sentinel.db") as worker_store:
                    worker_prefs = PreferenceService(
                        self.app.profile_store,
                        feedback_source=worker_store.feedback_rows,
                        submissions_source=worker_store.submission_rows)
                    service = MissedSubmissionService(
                        worker_store,
                        preference=worker_prefs,
                        tagger=self.app.tagger,
                        retriever=self._build_retriever(),
                        model_client=getattr(self.app, "model_client", None),
                        registry=getattr(self.app, "registry", None),
                        dynamic_sources=getattr(self.app, "dynamic_sources", None))
                    result = service.submit(url, title, summary)
            except Exception as exc:  # noqa: BLE001 - 提交失败在界面明确提示
                self._after_ui(lambda e=exc: self._done(False, str(e)))
                return
            self._after_ui(lambda r=result: self._done(True, "", r))

        threading.Thread(target=worker, daemon=True, name="submit-news").start()

    def _build_retriever(self):
        """构建联网补缺客户端（worker 线程内调用）；失败一律回退 None（纯本地）。"""
        builder = getattr(self.app, "_build_web_retriever", None)
        if builder is None:
            return None
        try:
            return builder()
        except Exception:  # noqa: BLE001
            log.exception("构建联网补缺客户端失败（本次提交仅本地匹配）")
            return None

    def _done(self, ok: bool, error: str = "", result: dict | None = None) -> None:
        self.submitting = False
        try:
            self.submit_button.configure(state="normal")
        except tk.TclError:
            return
        if not ok:
            self.result_var.set(f"提交失败：{error[:120]}")
            return
        result = result or {}
        matched_id = str(result.get("matched_event_id") or "")
        push_line = ""
        if matched_id:
            push_line = self._push_match(matched_id, result.get("match_score"))
        tag_names = self.app.tag_registry.displays(result.get("tags", []))
        web_status = str(result.get("web_status") or "")
        web_reason = str(result.get("web_reason") or "")
        match_kind = str(result.get("match_kind")
                         or ("duplicate" if result.get("duplicate") else "local"))
        if result.get("duplicate") and not (match_kind == "online"
                                            and web_status == "recovered"):
            # 纯重复：幂等返回既有记录，不重复加权，也不再次宣称已增强；
            # 仍按已存 matched_event_id 触发一次检索推送（push_line 已生成）。
            stage_label = result.get("stage_label", result.get("stage", ""))
            lines = [f"重复提交，未重复加权（该新闻已在早前提交中记录，环节：{stage_label}）"]
            if result.get("detail"):
                lines.append(str(result["detail"])[:180])
            if push_line:
                lines.append(push_line)
            if web_status == "unavailable":
                lines.append("联网补缺仍不可用：" + (web_reason[:80] or "未配置"))
            elif web_status in ("failed", "no_reliable_match"):
                lines.append("联网补缺重试仍未找回可靠匹配" +
                             (f"（{web_reason[:80]}）" if web_reason else ""))
            self.result_var.set("\n".join(lines))
            return
        lines = []
        if match_kind == "online" and web_status == "recovered":
            site = str(result.get("site_name") or "")[:30]
            header = "联网找回（待核验）"
            if site:
                header += f"：原文来自「{site}」（来源未分级）"
            lines.append(header)
            discovery_line = self._start_discovery_after_recover(result)
        else:
            lines.append(f"已记录（环节：{result.get('stage_label', result.get('stage', ''))}）")
            discovery_line = ""
        if result.get("detail"):
            lines.append(str(result["detail"])[:180])
        if tag_names:
            lines.append("标签正反馈：" + "、".join(tag_names))
        else:
            # 无标签时优先给出具体原因（tag_error：打标器未配置/打标抛错/
            # 模型空标签），只有没有更具体信息时才保留笼统提示。
            tag_error = str(result.get("tag_error") or "")
            if tag_error:
                lines.append(f"标签未生成：{tag_error[:120]}")
            else:
                lines.append("（未配置模型或打标失败：仅记录样本，无标签反馈）")
        if push_line:
            lines.append(push_line)
        if discovery_line:
            lines.append(discovery_line)
        self.result_var.set("\n".join(lines))
        if self.app.history_win is not None and self.app.history_win.winfo_exists():
            self.app.history_win.refresh()

    def _start_discovery_after_recover(self, result: dict) -> str:
        """联网找回后自动启动一次后台媒体源发现；返回状态文案。"""
        resolved_url = str(result.get("resolved_url") or "")
        if not resolved_url:
            return "媒体源发现未启动：缺少找回网页地址"
        started, why = self.app.start_source_discovery(
            resolved_url, str(result.get("site_name") or ""),
            str(result.get("source_id") or ""))
        if started:
            return "媒体源发现已在后台进行"
        return f"媒体源发现未启动：{why}"

    def on_discovery_done(self, result) -> None:
        """后台发现完成回调（经 ui_queue 回主线程；窗口已关闭则不调用）。"""
        try:
            if getattr(result, "ok", False) and getattr(result, "feed_url", ""):
                text = "订阅源已接入：" + str(result.feed_url)[:80]
            else:
                text = "暂未找到可用订阅源（" + str(getattr(result, "reason", ""))[:70] + "）"
            self.result_var.set(self.result_var.get() + "\n" + text)
        except tk.TclError:
            pass  # 窗口已关闭：不弹窗、不打扰

    def _push_match(self, event_id: str, match_score) -> str:
        """有匹配事件时立即推送最佳相似新闻；返回结果行文案（空串表示未推送）。"""
        try:
            pushed = self.app.push_submission_match(event_id, match_score)
        except Exception:  # noqa: BLE001 - 推送失败不得让提交结果丢失
            log.exception("手动检索推送失败（事件 %s）", event_id)
            return "已找到相似新闻，但自动推送失败"
        if not pushed:
            return "已找到相似新闻，但推送未完成（事件记录缺失）"
        title = self._event_title(event_id)
        return f"已推送最相似新闻：{title[:44]}" if title else "已推送最相似新闻"

    def _event_title(self, event_id: str) -> str:
        try:
            for ev in self.app.store.load_events():
                if ev.event_id == event_id:
                    return ev.title or ""
        except Exception:
            log.exception("读取事件标题失败（事件 %s）", event_id)
        return ""

    def _close(self) -> None:
        self.app.submit_win = None
        self.win.destroy()
