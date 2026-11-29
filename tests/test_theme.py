"""theme.py 纯逻辑测试：颜色规范化、派生配色可读性、设置往返与旧文件兼容。

全部离线、不依赖 Tk、不访问真实 data/ 目录（临时目录落盘）。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from news_sentinel import theme
from news_sentinel.storage import Settings, SettingsStore
from news_sentinel.theme import (DEFAULT_THEME_COLOR, LEGACY_PALETTE,
                                 contrast_ratio, derive_palette, normalize_color)

# 旧版 ui.py 模块全局的固定值（用户未自定义主题时必须逐值一致）。
LEGACY_UI_COLORS = {
    "main": "#7B1112", "panel": "#5A0B0C", "foreground": "#F7EFE6",
    "muted": "#EFC9BC", "badge": "#FFD9A0", "active": "#B04A45",
}


class NormalizeColorTests(unittest.TestCase):
    def test_accepts_and_uppercases_valid_hex(self):
        self.assertEqual(normalize_color("#ff0000"), "#FF0000")
        self.assertEqual(normalize_color("#AaBbCc"), "#AABBCC")
        self.assertEqual(normalize_color("  #7b1112  "), "#7B1112")
        self.assertEqual(normalize_color(DEFAULT_THEME_COLOR), DEFAULT_THEME_COLOR)

    def test_invalid_values_fall_back_to_default(self):
        for bad in ("", "   ", "red", "#12345", "#1234567", "7B1112", "#GGGGGG",
                    "#ff00", None, 123, ("#ff0000",), {"c": "#ff0000"}):
            with self.subTest(value=bad):
                self.assertEqual(normalize_color(bad), DEFAULT_THEME_COLOR)

    def test_custom_default_used_when_invalid(self):
        self.assertEqual(normalize_color("nope", default="#00ff00"), "#00FF00")
        self.assertEqual(normalize_color(None, default=" #0a0b0c "), "#0A0B0C")

    def test_invalid_custom_default_falls_back_to_builtin_default(self):
        self.assertEqual(normalize_color("nope", default="xxx"), DEFAULT_THEME_COLOR)
        self.assertEqual(normalize_color("", default=None), DEFAULT_THEME_COLOR)

    def test_normalize_never_raises(self):
        # 任意对象输入都必须安全回退，绝不让设置加载崩溃。
        class Weird:
            def strip(self):  # 故意抛错的畸形输入
                raise RuntimeError("boom")

        self.assertEqual(normalize_color(Weird()), DEFAULT_THEME_COLOR)
        self.assertEqual(normalize_color(object()), DEFAULT_THEME_COLOR)


class SettingsThemeTests(unittest.TestCase):
    def test_default_theme_color_is_brick_red(self):
        st = Settings()
        self.assertEqual(st.theme_color, DEFAULT_THEME_COLOR)
        self.assertEqual(st.to_dict()["theme_color"], DEFAULT_THEME_COLOR)

    def test_roundtrip_preserves_theme_and_existing_fields(self):
        st = Settings()
        st.theme_color = "#123456"
        st.model["api_key"] = "sk-fake-key"
        st.auto_hide_seconds = 9
        st.interests["ai"] = False
        st2 = Settings.from_dict(st.to_dict())
        self.assertEqual(st2.theme_color, "#123456")
        self.assertEqual(st2.model["api_key"], "sk-fake-key")
        self.assertEqual(st2.auto_hide_seconds, 9)
        self.assertFalse(st2.interests["ai"])

    def test_old_settings_file_without_field_defaults_to_brick_red(self):
        legacy = {"general_enabled": True, "poll_seconds": 5,
                  "deepseek_api_key": "sk-legacy"}
        st = Settings.from_dict(legacy)
        self.assertEqual(st.theme_color, DEFAULT_THEME_COLOR)
        self.assertEqual(st.deepseek_api_key, "sk-legacy")
        # v0.2 迁移：旧 DeepSeek key 迁入通用模型配置（DeepSeek 为默认预设）。
        self.assertEqual(st.model["api_key"], "sk-legacy")

    def test_invalid_stored_theme_color_is_normalized(self):
        self.assertEqual(Settings.from_dict({"theme_color": " #00ff00 "}).theme_color,
                         "#00FF00")
        self.assertEqual(Settings.from_dict({"theme_color": "not-a-color"}).theme_color,
                         DEFAULT_THEME_COLOR)
        self.assertEqual(Settings.from_dict({"theme_color": 42}).theme_color,
                         DEFAULT_THEME_COLOR)
        self.assertEqual(Settings.from_dict({"theme_color": None}).theme_color,
                         DEFAULT_THEME_COLOR)

    def test_settings_store_disk_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            store = SettingsStore(path)
            st = Settings()
            st.theme_color = "#0a6cf5"
            st.model["api_key"] = "sk-disk-key"
            store.save(st)
            # 落盘 JSON 里是规范化大写值
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw["theme_color"], "#0A6CF5")
            loaded = SettingsStore(path).load()
            self.assertEqual(loaded.theme_color, "#0A6CF5")
            self.assertEqual(loaded.model["api_key"], "sk-disk-key")

    def test_make_settings_override_supports_theme_color(self):
        from tests.helpers import make_settings
        # make_settings 原样 setattr（不规范化）；规范值在 Settings 往返/加载时保证。
        st = make_settings(theme_color="#ABCDEF")
        self.assertEqual(st.theme_color, "#ABCDEF")


class DerivePaletteTests(unittest.TestCase):
    def test_default_palette_matches_legacy_ui_colors_exactly(self):
        self.assertEqual(derive_palette(DEFAULT_THEME_COLOR), LEGACY_UI_COLORS)
        self.assertEqual(LEGACY_PALETTE, LEGACY_UI_COLORS)

    def test_palette_keys_and_main(self):
        palette = derive_palette("#123456")
        self.assertEqual(set(palette),
                         {"main", "panel", "foreground", "muted", "badge", "active"})
        self.assertEqual(palette["main"], "#123456")

    def test_extreme_colors_all_text_readable_and_panel_distinct(self):
        cases = {
            "black": "#000000", "white": "#FFFFFF", "brick": DEFAULT_THEME_COLOR,
            "pure_blue": "#0000FF", "pure_green": "#00FF00", "mid_gray": "#808080",
            "custom_blue": "#0A6CF5",
        }
        for name, main in cases.items():
            with self.subTest(color=name):
                pal = derive_palette(main)
                self.assertEqual(pal["main"], normalize_color(main))
                self.assertNotEqual(pal["panel"], pal["main"],
                                    "面板色不得与主背景完全相同")
                # 面板/激活色与主背景可区分（亮度对比）
                self.assertGreaterEqual(contrast_ratio(pal["panel"], pal["main"]), 1.10)
                # 所有承载文字的颜色都要达到 WCAG AA（4.5:1）
                for key in ("foreground", "muted", "badge"):
                    self.assertGreaterEqual(
                        contrast_ratio(pal[key], pal["main"]), 4.5,
                        f"{key} 在主背景上不可读")
                self.assertGreaterEqual(
                    contrast_ratio(pal["foreground"], pal["panel"]), 4.5,
                    "前景色在面板上不可读")
                self.assertGreaterEqual(
                    contrast_ratio(pal["foreground"], pal["active"]), 4.5,
                    "前景色在按钮激活色上不可读")

    def test_light_background_gets_dark_text_and_vice_versa(self):
        self.assertEqual(derive_palette("#FFFFFF")["foreground"], "#111111")
        self.assertEqual(derive_palette("#EEEEEE")["foreground"], "#111111")
        self.assertEqual(derive_palette("#101010")["foreground"], "#FFFFFF")
        self.assertEqual(derive_palette("#000000")["foreground"], "#FFFFFF")

    def test_derive_palette_never_crashes_on_garbage(self):
        pal = derive_palette("垃圾颜色")
        self.assertEqual(pal, LEGACY_UI_COLORS)


class ThemeModuleIndependenceTests(unittest.TestCase):
    def test_theme_module_does_not_import_storage_or_ui(self):
        # theme.py 必须独立（storage 可安全导入 theme，避免循环导入）。
        source = Path(theme.__file__).read_text(encoding="utf-8")
        for banned in ("from .storage", "from news_sentinel.storage",
                       "from .ui", "from news_sentinel.ui", "import tkinter"):
            self.assertNotIn(banned, source)


if __name__ == "__main__":
    unittest.main()
