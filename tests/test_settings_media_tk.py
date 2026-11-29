"""真实 Tk 下设置页“添加媒体订阅源 + 联网补缺能力”回归（离线）：

- 设置页存在媒体输入框/“发现订阅源”按钮/状态文本，说明文案明确
  “自动发现来源不评级”“取消选择不写入任何来源”；
- 联网补缺能力文案：DeepSeek 且密钥有效 → “联网补缺：可用”；否则
  “联网补缺：不可用（仅本地匹配）——原因”；模型配置异常有明确提示；
- URL 直输入：直接后台发现（不弹候选确认）；发现被去重拒绝时显示原因；
- 纯媒体名称：联网能力不可用 → 明确提示且不启动；可用 → 后台线程搜索
  官网候选（mock search_official_sites），完成后经 win.after 弹出
  MediaCandidateDialog；确认后才启动发现（写入 media_var 清空/状态文案），
  取消选择不写任何来源、不启动发现；搜索失败/无候选均有明确状态；
- refresh_sources 显示动态来源：【自动发现】[未分级] + 发现状态 + feed/官网；
- 后台发现完成回调 on_discovery_done 刷新状态与来源列表；设置页关闭后
  回调安全（TclError 被吞掉，不报错）；
- 名称搜索 worker 完成/失败回调统一经安全辅助 _after_ui 投递：窗口存活
  时仍实际调度 after(0, callback) 且只一次；窗口销毁（TclError）/主循环
  退出（RuntimeError）时安静丢弃回调，worker 线程不抛未捕获异常；
- 保存设置后 web_capability_var 按最新模型配置刷新（点击底部“应用”）；
- 滚动容器约定不被破坏（reload 后仍只有一个 Canvas）。

约定（与 test_settings_model_tk 相同）：SentinelApp.__new__ + fake 依赖 +
真实隐藏 tk.Tk；messagebox / 搜索 / 发现全程 mock，不触网、不弹真实对话框。
"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import tkinter as tk
except ImportError:  # pragma: no cover
    tk = None

from news_sentinel import ui as ui_mod
from news_sentinel.preferences import InterestProfile
from news_sentinel.sources import (DynamicSourceStore, SourceRegistry,
                                   default_registry_dict, make_web_source,
                                   web_source_id_for_url)
from news_sentinel.storage import SettingsStore
from news_sentinel.ui import SettingsWindow, SentinelApp, _set_palette_globals
from news_sentinel.web_retrieval import WebSearchResult
from tests.helpers import make_settings

APPLY_BUTTON_TEXT = "应用"


def _current_palette():
    return {"main": ui_mod.BG_MAIN, "panel": ui_mod.BG_DEEP,
            "foreground": ui_mod.FG_MAIN, "muted": ui_mod.FG_MUTED,
            "badge": ui_mod.FG_BADGE, "active": ui_mod.BTN_ACTIVE}


def _all_widgets(w):
    for child in w.winfo_children():
        yield child
        yield from _all_widgets(child)


def _pump_until(root, predicate, timeout=15.0):
    deadline = time.time() + timeout

    def check():
        if predicate() or time.time() > deadline:
            root.quit()
        else:
            root.after(50, check)

    root.after(50, check)
    root.mainloop()
    return bool(predicate())


class _FakeRetriever:
    def __init__(self, available=True, reason=""):
        self._available = available
        self._reason = reason

    def available(self):
        return self._available

    def unavailable_reason(self):
        return "" if self._available else (self._reason or "未配置模型 API key")

    def search(self, query):
        return []


class SettingsMediaTkTests(unittest.TestCase):
    def setUp(self):
        if tk is None:
            self.skipTest("tkinter 不可用")
        self.saved = _current_palette()
        self.addCleanup(_set_palette_globals, self.saved)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.app = SentinelApp.__new__(SentinelApp)
        self.app.root = self.root
        self.app.data_dir = self.tmp_path
        self.app.settings = make_settings()
        self.app.settings_store = SettingsStore(self.tmp_path / "settings.json")
        self.app.card = None
        self.app.card_hide_job = None
        self.app.history_win = None
        self.app.submit_win = None
        self.app.wizard_win = None
        self.app.settings_win = None
        self.app.tray = None
        self.app.tab = None
        self.app._closing = False
        self.app._palette = None
        self.app._apply_saved_theme()
        self.app.store = SimpleNamespace(
            source_statuses=lambda: {},
            reset_tag_attempts=mock.Mock(return_value=0),
        )
        self.app.registry = SourceRegistry(default_registry_dict())
        self.app.scorer = SimpleNamespace(cfg={"thresholds": {}})
        self.app.summarizer = SimpleNamespace(is_configured=lambda: True, api_key="")
        self.app.model_client = SimpleNamespace(update_config=lambda cfg: None)
        self.app.tag_registry = SimpleNamespace(
            refresh=lambda: None, displays=lambda ids: [],
            register=lambda raw, origin="user": raw.strip().lower() or "x",
            display=lambda cid: cid,
        )
        self.app.prefs = SimpleNamespace(profile=lambda: InterestProfile())
        # 默认：联网补缺不可用（各测试按需覆盖）
        self.retriever = _FakeRetriever(available=False)
        self.app._build_web_retriever = lambda: self.retriever
        self.discovery_mock = mock.Mock(return_value=(True, ""))
        self.app.start_source_discovery = self.discovery_mock
        self.wins = []
        self.addCleanup(self._close_all)

    def _close_all(self):
        for win in self.wins:
            try:
                win.win.destroy()
            except tk.TclError:
                pass

    def _open(self) -> SettingsWindow:
        win = SettingsWindow(self.app)
        self.app.settings_win = win
        self.wins.append(win)
        self.root.update_idletasks()
        return win

    def _labels_text(self, win):
        return "\n".join(str(w.cget("text")) for w in _all_widgets(win.win)
                         if isinstance(w, (tk.Label, tk.Button)))

    def _apply_button(self, win):
        return next(w for w in _all_widgets(win.win)
                    if isinstance(w, tk.Button)
                    and str(w.cget("text")) == APPLY_BUTTON_TEXT)

    def _make_candidates(self):
        return [WebSearchResult(title="示例媒体官网", url="https://x.example.com/",
                                site_name="X媒体"),
                WebSearchResult(title="示例媒体新闻", url="https://news.example.com/a",
                                site_name="")]

    # ---- 控件与文案 ----
    def test_media_widgets_hint_and_capability_present(self):
        self.retriever = _FakeRetriever(available=True)
        win = self._open()
        self.assertTrue(win.media_entry.winfo_exists())
        self.assertEqual(str(win.media_button.cget("text")), "发现订阅源")
        self.assertEqual(win.media_status_var.get(), "")
        text = self._labels_text(win)
        self.assertIn("添加媒体订阅源（名称 / 官网 / 新闻链接 / RSS 地址）", text)
        self.assertIn("自动发现来源", text)
        self.assertIn("不评级", text)
        self.assertIn("取消选择不写入任何来源", text)
        self.assertIn("联网补缺：可用", win.web_capability_var.get())
        self.assertIn("DeepSeek 官方 Search/Fetch", win.web_capability_var.get())
        # 滚动容器约定未被媒体区破坏
        canvases = [w for w in _all_widgets(win.win) if isinstance(w, tk.Canvas)]
        self.assertEqual(len(canvases), 1)

    def test_capability_text_unavailable_and_config_error(self):
        self.retriever = _FakeRetriever(available=False, reason="未配置模型 API key")
        win = self._open()
        self.assertEqual(win.web_capability_var.get(),
                         "联网补缺：不可用（仅本地匹配）——未配置模型 API key")

        def broken():
            raise RuntimeError("boom")

        self.app._build_web_retriever = broken
        win2 = self._open()
        self.assertIn("联网补缺：不可用（仅本地匹配）",
                      win2.web_capability_var.get())
        self.assertIn("模型配置异常", win2.web_capability_var.get())

    # ---- URL 直输入 ----
    def test_empty_input_blocked_no_discovery(self):
        win = self._open()
        with mock.patch("news_sentinel.ui.messagebox.showinfo") as info:
            win._discover_media()
        info.assert_called_once()
        self.discovery_mock.assert_not_called()

    def test_url_input_starts_discovery_directly(self):
        win = self._open()
        win.media_var.set("https://example.com/news/article")
        win._discover_media()
        self.discovery_mock.assert_called_once_with(
            "https://example.com/news/article", "")
        self.assertIn("后台", win.media_status_var.get())
        self.assertEqual(win.media_var.get(), "", "启动后清空输入")

    def test_url_input_refusal_reason_shown(self):
        win = self._open()
        self.discovery_mock = mock.Mock(return_value=(False, "同源发现任务已在进行中"))
        self.app.start_source_discovery = self.discovery_mock
        win.media_var.set("https://example.com/news/article")
        win._discover_media()
        self.assertIn("未启动", win.media_status_var.get())
        self.assertIn("同源发现任务已在进行中", win.media_status_var.get())
        self.assertNotEqual(win.media_var.get(), "", "未启动不清空输入")

    # ---- 纯名称输入 ----
    def test_name_input_without_web_capability_blocked(self):
        win = self._open()
        win.media_var.set("某媒体")
        win._discover_media()
        self.assertIn("名称搜索不可用", win.media_status_var.get())
        self.assertIn("未配置模型 API key", win.media_status_var.get())
        self.discovery_mock.assert_not_called()
        self.assertEqual(str(win.media_button.cget("state")), "normal")

    def test_name_search_background_then_confirm_starts_discovery(self):
        self.retriever = _FakeRetriever(available=True)
        win = self._open()
        candidates = self._make_candidates()
        created = []

        class _Recording(ui_mod.MediaCandidateDialog):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        with mock.patch.object(ui_mod, "search_official_sites",
                               return_value=candidates) as search_mock, \
                mock.patch.object(ui_mod, "MediaCandidateDialog", _Recording):
            win.media_var.set("示例媒体")
            win._discover_media()
            self.assertEqual(str(win.media_button.cget("state")), "disabled",
                             "搜索进行中按钮应禁用")
            self.assertIn("正在搜索官网候选", win.media_status_var.get())
            self.assertTrue(
                _pump_until(self.root, lambda: bool(created)),
                "后台名称搜索未在时限内弹出候选确认")
        search_mock.assert_called_once_with("示例媒体", self.retriever)
        self.assertIn("找到 2 个候选", win.media_status_var.get())
        self.assertIn("请确认官网地址", win.media_status_var.get())
        self.assertEqual(str(win.media_button.cget("state")), "normal",
                         "搜索完成后按钮应恢复")
        dialog = created[0]
        dialog.choice_var.set("0")
        dialog._confirm()
        self.discovery_mock.assert_called_once_with("https://x.example.com/", "X媒体")
        self.assertIn("后台", win.media_status_var.get())
        self.assertEqual(win.media_var.get(), "")

    def test_dialog_cancel_writes_no_source(self):
        self.retriever = _FakeRetriever(available=True)
        win = self._open()
        created = []

        class _Recording(ui_mod.MediaCandidateDialog):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        with mock.patch.object(ui_mod, "search_official_sites",
                               return_value=self._make_candidates()), \
                mock.patch.object(ui_mod, "MediaCandidateDialog", _Recording):
            win.media_var.set("示例媒体")
            win._discover_media()
            self.assertTrue(_pump_until(self.root, lambda: bool(created)))
        created[0]._cancel()
        self.assertIn("已取消：未接入任何来源", win.media_status_var.get())
        self.discovery_mock.assert_not_called()
        self.assertEqual(len(self.app.registry.dynamic_sources()), 0,
                         "取消选择不得写入任何来源")

    def test_name_search_failure_and_empty_candidates(self):
        self.retriever = _FakeRetriever(available=True)
        win = self._open()
        with mock.patch.object(ui_mod, "search_official_sites",
                               side_effect=RuntimeError("搜索服务超时")):
            win.media_var.set("示例媒体")
            win._discover_media()
            self.assertTrue(
                _pump_until(self.root,
                            lambda: "名称搜索失败" in win.media_status_var.get()),
                "搜索失败状态未在时限内出现")
        self.assertIn("搜索服务超时", win.media_status_var.get())
        self.assertEqual(str(win.media_button.cget("state")), "normal")
        self.discovery_mock.assert_not_called()

        with mock.patch.object(ui_mod, "search_official_sites", return_value=[]):
            win.media_var.set("另一媒体")
            win._discover_media()
            self.assertTrue(
                _pump_until(self.root,
                            lambda: "未搜索到官网候选" in win.media_status_var.get()))
        self.discovery_mock.assert_not_called()

    # ---- 安全 UI 调度（_after_ui 生命周期回归，离线） ----
    def _watch_thread_errors(self, *thread_names):
        """记录指定名字的后台线程未捕获异常（经 threading.excepthook）。"""
        seen = []
        original_hook = threading.excepthook

        def hook(args):
            if args.thread is not None and args.thread.name in thread_names:
                seen.append(args)

        threading.excepthook = hook
        self.addCleanup(setattr, threading, "excepthook", original_hook)
        return seen

    def test_after_ui_swallows_lifecycle_errors_without_raising(self):
        win = self._open()
        executed = []
        for broken in (tk.TclError("invalid command name .!toplevel"),
                       RuntimeError("main thread is not in main loop")):
            with mock.patch.object(win.win, "after",
                                   side_effect=broken) as after_mock:
                win._after_ui(lambda: executed.append(1))  # 不得向外抛异常
            after_mock.assert_called_once()
        self.assertEqual(executed, [], "窗口失效时回调应被安静丢弃，不得执行")

    def test_after_ui_schedules_live_callback_exactly_once(self):
        win = self._open()
        executed = []
        callback = lambda: executed.append(1)
        with mock.patch.object(win.win, "after", wraps=win.win.after) as after_mock:
            win._after_ui(callback)
            self.assertEqual(after_mock.call_count, 1)
            self.assertEqual(after_mock.call_args[0], (0, callback),
                             "窗口存活时仍必须实际调度 after(0, callback)")
            self.assertTrue(_pump_until(self.root, lambda: bool(executed)),
                            "调度后的回调应在主循环中执行")
        self.assertEqual(executed, [1], "回调应恰好执行一次")

    def test_name_search_worker_schedules_result_via_after_ui(self):
        self.retriever = _FakeRetriever(available=True)
        win = self._open()
        candidates = self._make_candidates()
        scheduled = []
        original_after_ui = SettingsWindow._after_ui

        def spying_after_ui(settings_win, callback):
            scheduled.append(callback)
            return original_after_ui(settings_win, callback)

        with mock.patch.object(ui_mod, "search_official_sites",
                               return_value=candidates), \
                mock.patch.object(SettingsWindow, "_after_ui", spying_after_ui), \
                mock.patch.object(win.win, "after",
                                  wraps=win.win.after) as after_mock:
            win.media_var.set("示例媒体")
            win._discover_media()
            self.assertTrue(
                _pump_until(self.root, lambda: bool(scheduled)),
                "名称搜索 worker 完成回调未经安全辅助 _after_ui 调度")
            self.assertEqual(len(scheduled), 1)
            self.assertEqual(after_mock.call_count, 1,
                             "worker 完成路径不得再直接调用 win.after")
            self.assertEqual(after_mock.call_args[0], (0, scheduled[0]),
                             "安全辅助内部应以 after(0, callback) 实际调度")
        self.assertTrue(
            _pump_until(self.root,
                        lambda: "找到 2 个候选" in win.media_status_var.get()),
            "经 _after_ui 调度的回调未在主循环中展示结果")

    def test_name_search_worker_after_window_destroyed_does_not_raise(self):
        self.retriever = _FakeRetriever(available=True)
        win = self._open()
        release = threading.Event()
        entered = threading.Event()

        def blocking_search(query, retriever):
            entered.set()
            release.wait(timeout=10)
            return self._make_candidates()

        thread_errors = self._watch_thread_errors("media-name-search")
        with mock.patch.object(ui_mod, "search_official_sites", blocking_search):
            win.media_var.set("示例媒体")
            win._discover_media()
            self.assertTrue(entered.wait(timeout=10), "名称搜索 worker 未启动")
            worker = next(t for t in threading.enumerate()
                          if t.name == "media-name-search")
            win.win.destroy()  # 模拟用户在搜索完成前关闭设置页
            release.set()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive(), "worker 应在安全调度后退出")
        self.assertEqual(thread_errors, [],
                         "窗口销毁后 worker 回调调度不得抛未捕获异常")
        self.assertNotIn("找到", win.media_status_var.get(),
                         "窗口已销毁，完成回调应被安静丢弃")

    # ---- 动态来源展示与回调 ----
    def test_refresh_sources_shows_dynamic_source_ungraded(self):
        unverified = make_web_source("https://d1.example.com/a",
                                     site_name="D一媒体", discovered_at=100.0)
        self.app.registry.add_dynamic(unverified)
        verified_id = web_source_id_for_url("https://d2.example.com/b")
        self.app.registry.add_dynamic(
            make_web_source("https://d2.example.com/b", site_name="D二媒体",
                            feed_url="https://d2.example.com/rss",
                            discovered_at=200.0, note="已验证（direct_feed）"))
        win = self._open()
        text = win.sources_text.get("1.0", "end")
        self.assertIn("【自动发现】", text)
        self.assertIn("[未分级]", text)
        self.assertIn("D一媒体", text)
        self.assertIn("发现状态：已发现未验证", text)
        self.assertIn("D二媒体", text)
        self.assertIn("发现状态：接口已验证", text)
        self.assertIn("https://d2.example.com/rss", text)
        self.assertIn("官网: https://d2.example.com/", text)
        self.assertIn("feed:", text, "静态来源条目仍应显示")
        self.assertNotIn("[S] D二媒体", text, "动态来源不得显示信源等级")

    def test_on_discovery_done_updates_status_and_source_list(self):
        source_id = web_source_id_for_url("https://d.example.com/a")
        self.app.registry.add_dynamic(
            make_web_source("https://d.example.com/a", site_name="D媒体",
                            discovered_at=100.0))
        win = self._open()
        self.assertNotIn("接口已验证", win.sources_text.get("1.0", "end"))
        # 工作线程内 SourceDiscoveryManager._apply 已先把结果写入注册表；
        # 回调只负责刷新界面。这里按同样顺序模拟：先更新注册表再回调。
        ok_result = SimpleNamespace(ok=True, source_id=source_id,
                                    feed_url="https://d.example.com/rss",
                                    method="direct_feed", status="verified",
                                    reason="", attempts=[])
        self.app.registry.update_dynamic_feed(
            source_id, "https://d.example.com/rss", note="已验证（direct_feed）")
        win.on_discovery_done(ok_result)
        self.assertIn("订阅源已接入", win.media_status_var.get())
        self.assertIn("https://d.example.com/rss", win.media_status_var.get())
        self.assertIn("接口已验证", win.sources_text.get("1.0", "end"),
                      "回调后来源列表应刷新出已验证状态")
        fail_result = SimpleNamespace(ok=False, source_id=source_id,
                                      feed_url="", method="", status="failed",
                                      reason="站点无公开 feed", attempts=[])
        win.on_discovery_done(fail_result)
        self.assertIn("暂未找到可用订阅源", win.media_status_var.get())
        self.assertIn("站点无公开 feed", win.media_status_var.get())

    def test_callback_after_settings_closed_safe(self):
        win = self._open()
        win._close()
        result = SimpleNamespace(ok=True, feed_url="https://x/rss", reason="")
        try:
            win.on_discovery_done(result)  # TclError 应被吞掉
            self.app._on_source_discovery(result)  # settings_win/submit_win 均已关闭
        except Exception as exc:  # noqa: BLE001
            self.fail(f"设置页关闭后回调不得报错: {exc!r}")

    # ---- 保存后刷新联网能力文案 ----
    def test_save_refreshes_web_capability_text(self):
        win = self._open()
        self.assertIn("不可用", win.web_capability_var.get())
        self.retriever = _FakeRetriever(available=True)
        with mock.patch("news_sentinel.ui.messagebox.showinfo") as info, \
                mock.patch("news_sentinel.ui.messagebox.showerror") as err:
            self._apply_button(win).invoke()
        err.assert_not_called()
        info.assert_called_once()
        self.assertIn("联网补缺：可用", win.web_capability_var.get(),
                      "保存后应按最新模型配置刷新联网能力提示")
        self.assertEqual(win.model_status_var.get(), "已保存并生效")


if __name__ == "__main__":
    unittest.main()
