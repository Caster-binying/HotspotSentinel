"""真实 Tk 下设置页模型/API 配置回归测试：

- 重新打开设置从 app.settings.model 回显：custom 显示原始值；DeepSeek 预设
  留空的 base/model 显示 resolved() 后实际生效值（custom 不凭空填值）；
- 本机已保存 API Key 掩码回填并明确提示；key 仅来自环境变量时不写入输入框
  （mock.patch.dict 模拟），保存后也不落盘；两者皆无时明确“尚未保存”；
- 模型区提示“检测模型只验证连接；点击‘应用’才会持久化”；
- 点击底部“应用”保存成功后状态“已保存并生效”、成功消息含“设置已应用并
  保存”“重新打开设置会回显”，窗口保持打开，销毁重开后 provider/base/
  model/key 全部一致；
- SettingsStore.save 抛异常时 messagebox.showerror 明确“设置保存失败”，
  不显示成功，app.settings 保持保存前状态（无半保存）。

约定（与 test_settings_scroll_tk 相同）：SentinelApp.__new__ + fake 依赖 +
真实隐藏 tk.Tk；messagebox / 模型服务全程 mock，不触网、不弹真实对话框。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import tkinter as tk
except ImportError:  # pragma: no cover
    tk = None

from news_sentinel import ui as ui_mod
from news_sentinel.model_client import MODEL_API_KEY_ENV
from news_sentinel.storage import SettingsStore
from news_sentinel.summarization import DEEPSEEK_API_KEY_ENV
from news_sentinel.ui import SettingsWindow, SentinelApp, _set_palette_globals
from tests.helpers import make_settings

APPLY_BUTTON_TEXT = "应用"
CUSTOM_LABEL = "自定义 OpenAI 兼容服务"
FAKE_KEY = "sk-local-fake-key-not-real"
ENV_KEY = "sk-env-fake-key-not-real"


def _all_widgets(w):
    for child in w.winfo_children():
        yield child
        yield from _all_widgets(child)


def _current_palette():
    return {"main": ui_mod.BG_MAIN, "panel": ui_mod.BG_DEEP,
            "foreground": ui_mod.FG_MAIN, "muted": ui_mod.FG_MUTED,
            "badge": ui_mod.FG_BADGE, "active": ui_mod.BTN_ACTIVE}


class SettingsModelTkTests(unittest.TestCase):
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
        self.app.registry = SimpleNamespace(all_sources=lambda: [])
        self.app.scorer = SimpleNamespace(cfg={"thresholds": {}})
        self.app.summarizer = SimpleNamespace(is_configured=lambda: True, api_key="")
        self.app.model_client = SimpleNamespace(update_config=lambda cfg: None)
        self.app.tag_registry = SimpleNamespace(
            refresh=lambda: None, displays=lambda ids: [],
            register=lambda raw, origin="user": raw.strip().lower() or "x",
            display=lambda cid: cid,
        )
        self.app.prefs = SimpleNamespace(profile=lambda: SimpleNamespace(
            seed_tags=[], manual_tags=[], submission_tags=[], expanded_tags=[]))
        self.wins: list[SettingsWindow] = []
        self.addCleanup(self._close_all)

    def _close_all(self):
        for win in self.wins:
            try:
                win.win.destroy()  # SettingsWindow 无 destroy 包装，销毁内部 Toplevel
            except tk.TclError:
                pass

    def _open(self) -> SettingsWindow:
        win = SettingsWindow(self.app)
        self.app.settings_win = win
        self.wins.append(win)
        return win

    def _apply_button(self, win):
        return next(w for w in _all_widgets(win.win)
                    if isinstance(w, tk.Button)
                    and str(w.cget("text")) == APPLY_BUTTON_TEXT)

    def _entry_by_var(self, win, var):
        return next(w for w in _all_widgets(win.win)
                    if isinstance(w, tk.Entry)
                    and str(w.cget("textvariable")) == str(var))

    # ---- 回显 ----
    def test_custom_config_echoes_saved_values_and_masks_key(self):
        self.app.settings.model = {"provider": "custom",
                                   "base_url": "https://api.example.com/v1",
                                   "model": "test-model", "api_key": FAKE_KEY,
                                   "timeout": 15}
        win = self._open()
        self.assertEqual(win.model_provider_var.get(), CUSTOM_LABEL)
        self.assertEqual(win.model_base_var.get(), "https://api.example.com/v1")
        self.assertEqual(win.model_name_var.get(), "test-model")
        self.assertEqual(win.model_key_var.get(), FAKE_KEY, "本机已保存 key 应掩码回填")
        key_entry = self._entry_by_var(win, win.model_key_var)
        self.assertEqual(str(key_entry.cget("show")), "*")
        self.assertEqual(win.model_status_var.get(),
                         "已加载本机保存配置，API Key 已保存（掩码显示）")

    def test_deepseek_preset_empty_base_model_show_resolved_values(self):
        self.app.settings.model = {"provider": "deepseek", "base_url": "",
                                   "model": "", "api_key": "", "timeout": 15}
        with mock.patch.dict(os.environ, {MODEL_API_KEY_ENV: "",
                                          DEEPSEEK_API_KEY_ENV: ""}):
            win = self._open()
        self.assertEqual(win.model_provider_var.get(), "DeepSeek（默认预设）")
        self.assertEqual(win.model_base_var.get(), "https://api.deepseek.com",
                         "预设留空应显示 resolved 后的实际生效 Base URL")
        self.assertEqual(win.model_name_var.get(), "deepseek-flash")
        self.assertEqual(win.model_key_var.get(), "")
        self.assertEqual(win.model_status_var.get(), "尚未保存 API Key")

    def test_custom_empty_base_stays_empty(self):
        self.app.settings.model = {"provider": "custom", "base_url": "",
                                   "model": "", "api_key": "", "timeout": 15}
        win = self._open()
        self.assertEqual(win.model_base_var.get(), "", "custom 不得凭空填值")
        self.assertEqual(win.model_name_var.get(), "")

    def test_env_only_key_not_backfilled_and_status_explicit(self):
        self.app.settings.model = {"provider": "deepseek", "base_url": "",
                                   "model": "", "api_key": "", "timeout": 15}
        with mock.patch.dict(os.environ, {DEEPSEEK_API_KEY_ENV: ENV_KEY}):
            win = self._open()
            self.assertEqual(win.model_key_var.get(), "",
                             "环境变量密钥不得写入输入框")
            self.assertEqual(win.model_status_var.get(),
                             "正在使用环境变量，未在本机保存 API Key")
            # 应用（key 留空）：环境变量密钥不得落盘
            with mock.patch("news_sentinel.ui.messagebox.showinfo") as info, \
                    mock.patch("news_sentinel.ui.messagebox.showerror") as err:
                self._apply_button(win).invoke()
        err.assert_not_called()
        info.assert_called_once()
        raw = (self.tmp_path / "settings.json").read_text(encoding="utf-8")
        self.assertNotIn(ENV_KEY, raw, "环境变量密钥不得写入设置文件")
        loaded = SettingsStore(self.tmp_path / "settings.json").load()
        self.assertEqual(loaded.model.get("api_key"), "")

    def test_model_detect_hint_present(self):
        win = self._open()
        texts = [str(w.cget("text")) for w in _all_widgets(win.win)
                 if isinstance(w, tk.Label)]
        self.assertTrue(any("检测模型只验证连接" in t and "点击“应用”才会持久化" in t
                            for t in texts))

    # ---- 应用 → 重开回显 ----
    def test_save_then_reopen_echoes_all_values(self):
        win = self._open()
        win.model_provider_var.set(CUSTOM_LABEL)
        win.model_base_var.set("https://api.example.com/v1")
        win.model_name_var.set("test-model")
        win.model_key_var.set(FAKE_KEY)
        with mock.patch("news_sentinel.ui.messagebox.showinfo") as info, \
                mock.patch("news_sentinel.ui.messagebox.showerror") as err:
            self._apply_button(win).invoke()
        err.assert_not_called()
        info.assert_called_once()
        message = str(info.call_args)
        self.assertIn("设置已应用并保存", message)
        self.assertIn("评分立即生效", message)
        self.assertIn("采集下一轮生效", message)
        self.assertIn("重新打开设置会回显", message)
        self.assertIn("Key 掩码显示", message)
        self.assertEqual(win.model_status_var.get(), "已保存并生效")
        # “应用”不是关闭窗口：窗口保持打开，供继续修改或再次验证。
        self.assertTrue(win.win.winfo_exists())
        self.assertIs(self.app.settings_win, win)
        win.win.destroy()
        self.wins.clear()
        # 销毁后重新打开：全部配置与保存值一致
        win2 = self._open()
        self.assertEqual(win2.model_provider_var.get(), CUSTOM_LABEL)
        self.assertEqual(win2.model_base_var.get(), "https://api.example.com/v1")
        self.assertEqual(win2.model_name_var.get(), "test-model")
        self.assertEqual(win2.model_key_var.get(), FAKE_KEY)
        key_entry = self._entry_by_var(win2, win2.model_key_var)
        self.assertEqual(str(key_entry.cget("show")), "*")
        self.assertEqual(win2.model_status_var.get(),
                         "已加载本机保存配置，API Key 已保存（掩码显示）")
        loaded = SettingsStore(self.tmp_path / "settings.json").load()
        self.assertEqual(loaded.model.get("provider"), "custom")
        self.assertEqual(loaded.model.get("base_url"), "https://api.example.com/v1")
        self.assertEqual(loaded.model.get("model"), "test-model")
        self.assertEqual(loaded.model.get("api_key"), FAKE_KEY)

    # ---- 保存异常 ----
    def test_save_failure_shows_error_not_success(self):
        win = self._open()
        win.model_provider_var.set(CUSTOM_LABEL)
        win.model_base_var.set("https://api.example.com/v1")
        win.model_name_var.set("test-model")
        # 同时修改一项阈值：落盘失败后运行内存对象不得出现半保存状态。
        win.threshold_vars["H_push"].set("99.9")
        with mock.patch.object(self.app.settings_store, "save",
                               side_effect=OSError("disk full")), \
                mock.patch("news_sentinel.ui.messagebox.showerror") as err, \
                mock.patch("news_sentinel.ui.messagebox.showinfo") as info:
            self._apply_button(win).invoke()
        info.assert_not_called()
        err.assert_called_once()
        self.assertIn("设置保存失败", str(err.call_args))
        self.assertFalse((self.tmp_path / "settings.json").exists(),
                         "保存失败不得写文件")
        self.assertEqual(self.app.settings.thresholds, {},
                         "落盘失败不得改动运行内存中的阈值（避免半保存）")
        self.assertEqual(self.app.settings.model.get("provider"), "deepseek",
                         "落盘失败不得改动运行内存中的模型配置")
        # 窗口保持打开，用户可修正后重试
        self.assertTrue(win.win.winfo_exists())


if __name__ == "__main__":
    unittest.main()
