"""主题颜色工具：规范化用户选择的颜色并派生整套界面配色。

- 纯字符串/数学计算，不依赖 Tk，可在无 GUI 环境下测试。
- normalize_color 只接受 #RRGGBB（大小写均可、去首尾空格）；非法/空值回退
  默认砖红色，绝不让设置加载崩溃。
- derive_palette 依据 WCAG 相对亮度与对比度，在浅色文字/深色文字中自动选择
  更清晰者（浅色背景自动深字、深色背景自动浅字）；面板色与按钮激活色从主色
  向黑或白适度混合，保证与主背景可区分。白色/黑色/纯蓝等极端颜色下文字
  对比度仍不低于 4.5:1。
"""
from __future__ import annotations

import re

DEFAULT_THEME_COLOR = "#7B1112"

# 旧版砖红主题的固定配色：用户未自定义（theme_color 仍为默认值）时界面与
# 历史版本逐值一致，行为完全不变。
LEGACY_PALETTE = {
    "main": "#7B1112",
    "panel": "#5A0B0C",
    "foreground": "#F7EFE6",
    "muted": "#EFC9BC",
    "badge": "#FFD9A0",
    "active": "#B04A45",
}

_HEX_RE = re.compile(r"#[0-9a-fA-F]{6}")

_WHITE = (255, 255, 255)
_BLACK = (0, 0, 0)
_DARK_TEXT = (17, 17, 17)  # #111111：深色文字候选

_READABILITY_MIN = 4.5         # 文字与背景的最低 WCAG 对比度
_PANEL_DISTINCTION_MIN = 1.10  # 面板与主背景的最低对比度（保证可区分）
_PANEL_MIX = 0.30              # 面板色向黑/白混合比例
_MUTED_MIX_STEPS = (0.40, 0.25, 0.10)   # 次要文字：逐步贴近主色，仍保持可读
_BADGE_MIX_STEPS = (0.75, 0.60, 0.45)   # 徽标色：主色向黑/白大幅提亮/压暗
_ACTIVE_MIX_STEPS = (0.35, 0.25, 0.15, 0.0)  # 按钮激活色：逐步收敛回主色


def normalize_color(value, default: str = DEFAULT_THEME_COLOR) -> str:
    """把任意输入规范化为 #RRGGBB 大写形式；非法/空值回退默认，绝不抛异常。

    默认值本身也经过同一校验；连默认值都非法时回退内置砖红色。
    """
    if isinstance(value, str):
        candidate = value.strip()
        if _HEX_RE.fullmatch(candidate):
            return candidate.upper()
    if isinstance(default, str):
        fallback = default.strip()
        if _HEX_RE.fullmatch(fallback):
            return fallback.upper()
    return DEFAULT_THEME_COLOR


def _parse(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _to_hex(rgb: tuple[float, ...]) -> str:
    clamped = (max(0, min(255, round(c))) for c in rgb)
    return "#%02X%02X%02X" % tuple(clamped)


def _relative_luminance_rgb(rgb: tuple[int, int, int]) -> float:
    """WCAG 2.x 相对亮度：sRGB 分量线性化后按 0.2126/0.7152/0.0722 加权。"""

    def linearize(c: int) -> float:
        c = c / 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (linearize(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def relative_luminance(color: str) -> float:
    return _relative_luminance_rgb(_parse(normalize_color(color)))


def contrast_ratio(color1: str, color2: str) -> float:
    """两色之间的 WCAG 对比度（(较亮+0.05)/(较暗+0.05)）。"""
    l1 = relative_luminance(color1)
    l2 = relative_luminance(color2)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def _contrast(rgb1, rgb2) -> float:
    l1 = _relative_luminance_rgb(rgb1)
    l2 = _relative_luminance_rgb(rgb2)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def _mix(rgb: tuple[int, int, int], target: tuple[int, int, int],
         t: float) -> tuple[int, int, int]:
    return tuple(round(c * (1.0 - t) + tc * t) for c, tc in zip(rgb, target))


def _pick_foreground(main_rgb: tuple[int, int, int]) -> str:
    """浅色（白）与深色（#111111）文字二选一：取与主背景对比度更高者。"""
    light = _contrast(main_rgb, _WHITE)
    dark = _contrast(main_rgb, _DARK_TEXT)
    return "#FFFFFF" if light >= dark else "#111111"


def _pick_panel(main_rgb: tuple[int, int, int], fg_rgb: tuple[int, int, int],
                fg_is_light: bool) -> str:
    """面板/文本框底色：首选与文字同向混合（深底加深/浅底提亮，文字对比度
    只增不减）；极端颜色（黑/白主色）同向混合会与主背景重合，改用另一向。"""
    toward_black = _mix(main_rgb, _BLACK, _PANEL_MIX)
    toward_white = _mix(main_rgb, _WHITE, _PANEL_MIX)
    candidates = (toward_black, toward_white) if fg_is_light else (toward_white, toward_black)
    for cand in candidates:
        if (_contrast(cand, main_rgb) >= _PANEL_DISTINCTION_MIN
                and _contrast(cand, fg_rgb) >= _READABILITY_MIN):
            return _to_hex(cand)
    # 兜底（对比度逼近交叉点的中性灰等极端输入）：取文字对比度更高的候选。
    return _to_hex(max(candidates, key=lambda c: _contrast(c, fg_rgb)))


def _pick_muted(main_rgb: tuple[int, int, int], fg_rgb: tuple[int, int, int]) -> str:
    """次要文字：前景色向主色适度混合制造层次，逐步收敛直到对比度达标。"""
    for t in _MUTED_MIX_STEPS:
        cand = _mix(fg_rgb, main_rgb, t)
        if _contrast(cand, main_rgb) >= _READABILITY_MIN:
            return _to_hex(cand)
    return _to_hex(fg_rgb)


def _pick_badge(main_rgb: tuple[int, int, int], fg_rgb: tuple[int, int, int],
                fg_is_light: bool) -> str:
    """演示/AI 徽标文字：主色向黑/白大幅混合得到的强调色，必须保持可读。"""
    target = _WHITE if fg_is_light else _BLACK
    for t in _BADGE_MIX_STEPS:
        cand = _mix(main_rgb, target, t)
        if _contrast(cand, main_rgb) >= _READABILITY_MIN:
            return _to_hex(cand)
    return _to_hex(fg_rgb)


def _pick_active(main_rgb: tuple[int, int, int], fg_rgb: tuple[int, int, int],
                 fg_is_light: bool) -> str:
    """按钮悬停/按下色与列表选中色：主色向黑/白轻度混合，文字保持可读。"""
    target = _WHITE if fg_is_light else _BLACK
    for t in _ACTIVE_MIX_STEPS:
        cand = _mix(main_rgb, target, t)
        if _contrast(cand, fg_rgb) >= _READABILITY_MIN:
            return _to_hex(cand)
    return _to_hex(main_rgb)


def derive_palette(main_color: str) -> dict[str, str]:
    """从主色派生六色配色：main/panel/foreground/muted/badge/active。

    默认砖红色直接返回旧版固定配色，保证用户未自定义时行为与历史版本一致。
    """
    main = normalize_color(main_color)
    if main == DEFAULT_THEME_COLOR:
        return dict(LEGACY_PALETTE)
    main_rgb = _parse(main)
    foreground = _pick_foreground(main_rgb)
    fg_rgb = _parse(foreground)
    fg_is_light = foreground == "#FFFFFF"
    return {
        "main": main,
        "panel": _pick_panel(main_rgb, fg_rgb, fg_is_light),
        "foreground": foreground,
        "muted": _pick_muted(main_rgb, fg_rgb),
        "badge": _pick_badge(main_rgb, fg_rgb, fg_is_light),
        "active": _pick_active(main_rgb, fg_rgb, fg_is_light),
    }
