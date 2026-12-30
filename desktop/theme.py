"""Fluent 3 light/dark design token system and QSS builder."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from pathlib import Path

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from . import windows

THEME_PREFERENCES = ("system", "light", "dark")

FONT_SANS = (
    '"Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", '
    '"Yu Gothic UI", sans-serif'
)
FONT_MONO = '"Cascadia Mono", "Consolas", monospace'

RADIUS = {
    "control": 6,
    "card": 8,
    "dialog": 12,
    "pill": 999,
}

SPACE = {
    1: 4,
    2: 8,
    3: 12,
    4: 16,
    5: 20,
    6: 24,
}

TOKENS: dict[str, dict[str, str]] = {
    "light": {
        # Surfaces & strokes
        "bg-canvas": "#F3F5F7",
        "bg-layer": "#FFFFFF",
        "bg-layer-alt": "#FAFBFC",
        "bg-control": "#FFFFFF",
        "bg-control-hover": "#F5F7F9",
        "bg-control-pressed": "#E9EDF0",
        "bg-selected": "#E6F2F0",
        "stroke-subtle": "#EDF0F2",
        "stroke-default": "#E0E5E9",
        "stroke-strong": "#C6CFD6",
        # Text
        "text-primary": "#111B22",
        "text-secondary": "#42525E",
        "text-tertiary": "#4E5D68",
        "text-disabled": "#66747F",
        "text-on-brand": "#FFFFFF",
        # Switch: thumb stays light in both states; the track carries the state.
        "switch-thumb": "#FFFFFF",
        # Brand
        "brand": "#0F6B63",
        "brand-hover": "#0B544E",
        "brand-pressed": "#08443F",
        "brand-tint": "#E6F2F0",
        # Status
        "st-live": "#0F6B63",
        "st-live-tint": "#E6F2F0",
        "st-live-dot": "#C4314B",
        "st-success": "#0E7A48",
        "st-success-tint": "#E4F4EB",
        "st-warning": "#9A5B00",
        "st-warning-tint": "#FDF1DC",
        "st-danger": "#C22B2B",
        "st-danger-tint": "#FCE8E8",
        "st-info": "#3D5A6C",
        "st-info-tint": "#EDF1F4",
        "st-neutral": "#5C6B76",
        "st-neutral-tint": "#F1F3F5",
    },
    "dark": {
        # Surfaces & strokes
        "bg-canvas": "#14181C",
        "bg-layer": "#1B2126",
        "bg-layer-alt": "#212930",
        "bg-control": "#262F37",
        "bg-control-hover": "#2E3841",
        "bg-control-pressed": "#36414B",
        "bg-selected": "#153A37",
        "stroke-subtle": "#252E36",
        "stroke-default": "#2F3A43",
        "stroke-strong": "#43505B",
        # Text
        "text-primary": "#EDF2F6",
        "text-secondary": "#B6C5D0",
        "text-tertiary": "#A4B4C0",
        "text-disabled": "#8494A0",
        "text-on-brand": "#04211F",
        # Switch: thumb stays light in both states; the track carries the state.
        "switch-thumb": "#FFFFFF",
        # Brand
        "brand": "#3CC9BC",
        "brand-hover": "#55D6CA",
        "brand-pressed": "#2FB3A7",
        "brand-tint": "#153A37",
        # Status
        "st-live": "#3CC9BC",
        "st-live-tint": "#153A37",
        "st-live-dot": "#FF7B8B",
        "st-success": "#5BD69A",
        "st-success-tint": "#12301F",
        "st-warning": "#F0B44C",
        "st-warning-tint": "#33270F",
        "st-danger": "#FF7A85",
        "st-danger-tint": "#3A181C",
        "st-info": "#8FB3C9",
        "st-info-tint": "#1B2B34",
        "st-neutral": "#8A99A3",
        "st-neutral-tint": "#232B32",
    },
}

_ACTIVE_MODE: str = "light"
_SYSTEM_CALLBACKS: list[Callable[[str], None]] = []
_SYSTEM_HOOKED: bool = False


def normalize_theme_pref(value: object) -> str:
    if isinstance(value, str) and value in THEME_PREFERENCES:
        return value
    return "system"


def system_mode() -> str:
    app = G.QGuiApplication.instance()
    if app is not None:
        hints = app.styleHints()
        if hints is not None and hasattr(hints, "colorScheme"):
            scheme = hints.colorScheme()
            if scheme == C.Qt.ColorScheme.Dark:
                return "dark"
            if scheme == C.Qt.ColorScheme.Light:
                return "light"
    return "light"


def resolve_mode(mode: str) -> str:
    if mode == "dark":
        return "dark"
    if mode == "light":
        return "light"
    return system_mode()


def current_mode() -> str:
    return _ACTIVE_MODE


def token(mode: str, name: str) -> str:
    resolved = resolve_mode(mode)
    return TOKENS[resolved][name]


def _on_qt_scheme_changed(*_args) -> None:
    mode = system_mode()
    for cb in list(_SYSTEM_CALLBACKS):
        try:
            cb(mode)
        except Exception:
            pass


def on_system_change(cb: Callable[[str], None]) -> None:
    global _SYSTEM_HOOKED
    if cb not in _SYSTEM_CALLBACKS:
        _SYSTEM_CALLBACKS.append(cb)
    if not _SYSTEM_HOOKED:
        app = G.QGuiApplication.instance()
        if app is not None:
            hints = app.styleHints()
            if hints is not None and hasattr(hints, "colorSchemeChanged"):
                hints.colorSchemeChanged.connect(_on_qt_scheme_changed)
                _SYSTEM_HOOKED = True


def off_system_change(cb: Callable[[str], None]) -> None:
    try:
        _SYSTEM_CALLBACKS.remove(cb)
    except ValueError:
        pass


_CHEVRON_CACHE: dict[tuple[str, str], str] = {}
_QSS_CACHE: dict[str, str] = {}
_PALETTE_CACHE: dict[str, G.QPalette] = {}


def clear_cache() -> None:
    _CHEVRON_CACHE.clear()
    _QSS_CACHE.clear()
    _PALETTE_CACHE.clear()


def _chevron_url(direction: str, mode: str) -> str:
    cache_key = (direction, mode)
    cached = _CHEVRON_CACHE.get(cache_key)
    if cached and Path(cached).is_file():
        return cached
    icons_dir = Path(__file__).resolve().parent / "assets" / "icons"
    vendored = icons_dir / f"chevron_{direction}_{mode}.svg"
    if vendored.is_file():
        url = vendored.as_posix()
        _CHEVRON_CACHE[cache_key] = url
        return url
    if direction == "down":
        return ""
    src = icons_dir / f"chevron_{direction}.svg"
    if not src.is_file():
        return ""
    color = TOKENS[mode]["text-secondary"]
    out = Path(tempfile.gettempdir()) / f"natslive_chevron_{direction}_{mode}.svg"
    tmp_path: Path | None = None
    try:
        tinted = src.read_text(encoding="utf-8").replace("currentColor", color)
        if not out.is_file() or out.read_text(encoding="utf-8") != tinted:
            fd, raw_tmp = tempfile.mkstemp(prefix=".natslive_chevron_", suffix=".tmp", dir=str(out.parent))
            tmp_path = Path(raw_tmp)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(tinted)
            os.replace(tmp_path, out)
            tmp_path = None
        url = out.as_posix()
        _CHEVRON_CACHE[cache_key] = url
        return url
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return ""


def build_qss(mode: str) -> str:
    resolved = resolve_mode(mode)
    cached = _QSS_CACHE.get(resolved)
    if cached is not None:
        return cached
    t = TOKENS[resolved]
    r_ctrl = RADIUS["control"]
    r_card = RADIUS["card"]
    chevron_down = _chevron_url("down", resolved)
    chevron_up = _chevron_url("up", resolved)
    down_arrow_rule = (
        f'QComboBox::down-arrow {{ image: url("{chevron_down}"); width: 14px; height: 14px; }}'
        if chevron_down
        else 'QComboBox::down-arrow { width: 10px; height: 10px; }'
    )
    spin_up_arrow_rule = (
        f'QSpinBox::up-arrow {{ image: url("{chevron_up}"); width: 11px; height: 11px; }}'
        if chevron_up
        else 'QSpinBox::up-arrow { width: 8px; height: 8px; }'
    )
    spin_down_arrow_rule = (
        f'QSpinBox::down-arrow {{ image: url("{chevron_down}"); width: 11px; height: 11px; }}'
        if chevron_down
        else 'QSpinBox::down-arrow { width: 8px; height: 8px; }'
    )

    qss = f"""
QWidget {{
    font-family: {FONT_SANS};
    font-size: 13px;
    color: {t["text-primary"]};
}}
QMainWindow, QWidget#root {{
    background: {t["bg-canvas"]};
}}
QDialog {{
    background: {t["bg-layer"]};
    border: 1px solid {t["stroke-default"]};
}}
QFrame#window_titlebar {{
    background: {t["bg-layer-alt"]};
    border: none;
    border-bottom: 1px solid {t["stroke-subtle"]};
}}
QLabel#window_title_lbl {{
    font-size: 13px;
    font-weight: 600;
    color: {t["text-primary"]};
}}
QFrame#window_ctrl_sep {{
    background: {t["stroke-default"]};
    border: none;
    max-width: 1px;
    min-width: 1px;
}}
QPushButton#window_ctrl_btn, QPushButton#window_close_btn {{
    background: transparent;
    border: none;
    border-radius: {r_ctrl}px;
    padding: 0px;
    min-height: 0px;
}}
QPushButton#window_ctrl_btn:hover, QPushButton#window_ctrl_btn[nc_hover="true"] {{
    background: {t["bg-control-hover"]};
}}
QPushButton#window_ctrl_btn:pressed {{
    background: {t["bg-control-pressed"]};
}}
QPushButton#window_close_btn:hover {{
    background: #C42B1C;
}}
QPushButton#window_close_btn:pressed {{
    background: #A82215;
}}
QFrame#appbar, QFrame#monitor_bar, QFrame#toolbar, QFrame#statusbar {{
    background: {t["bg-canvas"]};
    border: none;
}}
QFrame#divider {{
    background: {t["stroke-subtle"]};
    border: none;
    max-height: 1px;
    min-height: 1px;
}}
QFrame#sheet, QWidget#side, QScrollArea {{
    background: {t["bg-layer"]};
    border: none;
}}
QScrollArea#title_scroll, QWidget#title_scroll_content {{
    background: transparent;
    border: none;
}}
QFrame#sheet {{
    border: 1px solid {t["stroke-default"]};
    border-radius: {r_card}px;
}}
QFrame#nav_capsule {{
    background: {t["bg-layer-alt"]};
    border: 1px solid {t["stroke-default"]};
    border-radius: 18px;
}}
QFrame#card, QFrame#metric_card, QFrame#task_card {{
    background: {t["bg-layer"]};
    border: 1px solid {t["stroke-default"]};
    border-radius: {r_card}px;
}}
QFrame#metric_card:hover {{
    border-color: {t["brand"]};
    background: {t["bg-layer-alt"]};
}}
QFrame#metric_card[danger="true"] {{
    border: 1px solid {t["st-danger"]};
    background: {t["st-danger-tint"]};
}}
QFrame#metric_card[danger="true"]:hover {{
    border: 1.5px solid {t["st-danger"]};
}}
QFrame#info_banner {{
    background: {t["st-info-tint"]};
    border: 1px solid {t["stroke-default"]};
    border-radius: {r_ctrl}px;
}}
QFrame#info_banner[accent="brand"] {{
    background: {t["brand-tint"]};
    border: 1px solid {t["stroke-default"]};
}}
QFrame#inline_banner {{
    background: {t["st-info-tint"]};
    border: 1px solid {t["stroke-default"]};
    border-radius: {r_card}px;
}}
QFrame#inline_banner[severity="error"] {{
    background: {t["st-danger-tint"]};
    border: 1px solid {t["st-danger"]};
}}
QFrame#inline_banner[severity="warning"] {{
    background: {t["st-warning-tint"]};
    border: 1px solid {t["st-warning"]};
}}
QFrame#inline_banner[severity="success"] {{
    background: {t["st-success-tint"]};
    border: 1px solid {t["st-success"]};
}}
QFrame#inline_banner[severity="info"] {{
    background: {t["st-info-tint"]};
    border: 1px solid {t["stroke-strong"]};
}}
QLabel#feedback_msg {{
    font-size: 12px;
    color: {t["text-secondary"]};
}}
QLabel#feedback_msg[severity="error"] {{
    color: {t["st-danger"]};
    font-weight: 600;
}}
QLabel#feedback_msg[severity="warning"] {{
    color: {t["st-warning"]};
    font-weight: 600;
}}
QLabel#feedback_msg[severity="success"] {{
    color: {t["st-success"]};
    font-weight: 600;
}}
QLabel#feedback_msg[severity="info"] {{
    color: {t["st-info"]};
}}
QLabel#info_hint {{
    background: {t["st-info-tint"]};
    border: 1px solid {t["stroke-subtle"]};
    border-radius: {r_ctrl}px;
    color: {t["st-info"]};
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QLabel#metric_sub {{
    font-size: 11px;
    color: {t["text-tertiary"]};
}}
QFrame#advanced_panel {{
    background: {t["bg-layer-alt"]};
    border: 1px solid {t["stroke-subtle"]};
    border-radius: {r_ctrl}px;
}}
QFrame#inspector_header {{
    background: {t["bg-layer"]};
    border-top-left-radius: 7px;
    border-top-right-radius: 7px;
    border-bottom: 1px solid {t["stroke-subtle"]};
}}
QFrame#inspector_actions {{
    background: {t["bg-layer"]};
    border-bottom-left-radius: 7px;
    border-bottom-right-radius: 7px;
    border-top: 1px solid {t["stroke-subtle"]};
}}
QFrame#status_strip {{
    background: {t["bg-layer"]};
    border: 1px solid {t["stroke-subtle"]};
    border-radius: {r_ctrl}px;
}}
QFrame#status_chip {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: {r_ctrl}px;
}}
QFrame#status_chip:hover {{
    background: {t["bg-control-hover"]};
    border-color: {t["stroke-default"]};
}}
QFrame#status_chip[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    background: {t["bg-control-hover"]};
}}
QFrame#status_chip[danger="true"] {{
    background: {t["st-danger-tint"]};
    border-color: {t["st-danger"]};
}}
QFrame#status_chip[danger="true"][kb_focus="true"] {{
    border: 2px solid {t["st-danger"]};
    background: {t["st-danger-tint"]};
}}
QFrame#dialog_footer {{
    background: {t["bg-layer-alt"]};
    border-top: 1px solid {t["stroke-subtle"]};
}}
QFrame#dialog_nav {{
    background: {t["bg-layer-alt"]};
    border-right: 1px solid {t["stroke-subtle"]};
}}
QLabel {{
    background: transparent;
    color: {t["text-primary"]};
}}
QLabel#logo {{
    font-size: 14px;
    font-weight: 700;
    letter-spacing: 0.4px;
    color: {t["text-primary"]};
}}
QLabel#headline {{
    font-size: 18px;
    font-weight: 600;
    color: {t["text-primary"]};
}}
QLabel#subtitle {{
    font-size: 15px;
    font-weight: 600;
    color: {t["text-primary"]};
}}
QLabel#section_title {{
    font-size: 12px;
    font-weight: 600;
    color: {t["text-tertiary"]};
}}
QLabel#muted {{
    color: {t["text-secondary"]};
    font-size: 12px;
}}
QLabel#tertiary {{
    color: {t["text-tertiary"]};
    font-size: 12px;
}}
QLabel#mono {{
    font-family: {FONT_MONO};
    font-size: 12px;
    color: {t["text-secondary"]};
}}
QLabel#metric_label {{
    font-size: 12px;
    font-weight: 400;
    color: {t["text-secondary"]};
}}
QLabel#metric_value {{
    font-family: {FONT_MONO};
    font-size: 24px;
    font-weight: 600;
    color: {t["text-primary"]};
}}
QLabel#metric_value[danger="true"] {{
    color: {t["st-danger"]};
}}
QLabel#teal {{
    color: {t["brand"]};
    font-weight: 600;
}}
QLabel#alert {{
    color: {t["st-danger"]};
    font-weight: 600;
}}
QLabel#tz_tag {{
    background: {t["bg-layer-alt"]};
    border: 1px solid {t["stroke-default"]};
    border-radius: 4px;
    padding: 1px 6px;
    font-size: 11px;
    font-weight: 600;
    color: {t["text-tertiary"]};
}}
QLabel#empty_title {{
    font-size: 15px;
    font-weight: 600;
    color: {t["text-primary"]};
}}
QLabel#empty_desc {{
    font-size: 13px;
    color: {t["text-secondary"]};
}}

/* Buttons */
QPushButton {{
    border: 1px solid {t["stroke-default"]};
    background: {t["bg-control"]};
    color: {t["text-primary"]};
    border-radius: {r_ctrl}px;
    min-height: 20px;
    padding: 5px 12px;
    font-weight: 500;
}}
QPushButton:hover {{
    background: {t["bg-control-hover"]};
    border-color: {t["stroke-strong"]};
}}
QPushButton:pressed {{
    background: {t["bg-control-pressed"]};
}}
QPushButton:disabled {{
    background: {t["bg-layer-alt"]};
    color: {t["text-disabled"]};
    border-color: {t["stroke-subtle"]};
}}
QPushButton[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 4px 11px;
}}

QPushButton#primary {{
    background: {t["brand"]};
    color: {t["text-on-brand"]};
    border: 1px solid {t["brand"]};
    font-weight: 600;
    padding: 6px 16px;
}}
QPushButton#primary:hover {{
    background: {t["brand-hover"]};
    border-color: {t["brand-hover"]};
}}
QPushButton#primary:pressed {{
    background: {t["brand-pressed"]};
    border-color: {t["brand-pressed"]};
}}
QPushButton#primary:disabled {{
    background: {t["bg-layer-alt"]};
    color: {t["text-disabled"]};
    border-color: {t["stroke-subtle"]};
}}
QPushButton#primary[kb_focus="true"] {{
    background: {t["brand-hover"]};
    border: 2px solid {t["text-on-brand"]};
    padding: 5px 15px;
}}

QPushButton#subtle {{
    background: transparent;
    border: 1px solid transparent;
    color: {t["text-secondary"]};
    padding: 5px 10px;
}}
QPushButton#subtle:hover {{
    background: {t["bg-control-hover"]};
    color: {t["text-primary"]};
}}
QPushButton#subtle:pressed {{
    background: {t["bg-control-pressed"]};
}}
QPushButton#subtle:disabled {{
    color: {t["text-disabled"]};
    background: transparent;
}}
QPushButton#subtle[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 4px 9px;
}}

QPushButton#danger {{
    background: {t["bg-control"]};
    border: 1px solid {t["st-danger"]};
    color: {t["st-danger"]};
    font-weight: 600;
}}
QPushButton#danger:hover {{
    background: {t["st-danger-tint"]};
}}
QPushButton#danger:pressed {{
    background: {t["st-danger"]};
    color: {t["text-on-brand"]};
}}
QPushButton#danger:disabled {{
    background: {t["bg-layer-alt"]};
    color: {t["text-disabled"]};
    border-color: {t["stroke-subtle"]};
}}
QPushButton#danger[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 4px 11px;
}}

QPushButton#subtle_danger {{
    background: transparent;
    border: 1px solid {t["stroke-default"]};
    color: {t["st-danger"]};
    font-weight: 500;
}}
QPushButton#subtle_danger:hover {{
    background: {t["st-danger-tint"]};
    border-color: {t["st-danger"]};
}}
QPushButton#subtle_danger:pressed {{
    background: {t["st-danger"]};
    color: {t["text-on-brand"]};
}}
QPushButton#subtle_danger:disabled {{
    background: transparent;
    color: {t["text-disabled"]};
    border-color: {t["stroke-subtle"]};
}}
QPushButton#subtle_danger[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 4px 11px;
}}

QPushButton#tab {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 14px;
    padding: 4px 7px;
    min-height: 20px;
    font-size: 12px;
    color: {t["text-secondary"]};
    font-weight: 500;
}}
QPushButton#tab:hover {{
    color: {t["text-primary"]};
    background: {t["bg-control-hover"]};
}}
QPushButton#tab:checked {{
    background: {t["bg-layer"]};
    border: 1px solid {t["stroke-default"]};
    color: {t["text-primary"]};
    font-weight: 600;
}}
QPushButton#tab[kb_focus="true"],
QPushButton#tab:checked[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 3px 6px;
}}

QFrame#subtab_bar {{
    background: {t["bg-layer-alt"]};
    border-top-left-radius: 7px;
    border-top-right-radius: 7px;
    border-bottom: 1px solid {t["stroke-subtle"]};
}}
QPushButton#subtab {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 13px;
    padding: 3px 11px;
    min-height: 20px;
    font-size: 12px;
    color: {t["text-secondary"]};
    font-weight: 500;
}}
QPushButton#subtab:hover {{
    color: {t["text-primary"]};
    background: {t["bg-control-hover"]};
}}
QPushButton#subtab:checked {{
    background: {t["brand-tint"]};
    border: 1px solid {t["brand"]};
    color: {t["brand"]};
    font-weight: 600;
}}
QPushButton#subtab[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 2px 10px;
}}
QPushButton#subtab[danger="true"] {{
    color: {t["st-danger"]};
}}
QPushButton#subtab[danger="true"]:checked {{
    background: {t["st-danger-tint"]};
    border: 1px solid {t["st-danger"]};
    color: {t["st-danger"]};
}}
QPushButton#subtab[danger="true"][kb_focus="true"],
QPushButton#subtab[danger="true"]:checked[kb_focus="true"] {{
    border: 2px solid {t["st-danger"]};
    padding: 2px 10px;
}}

QPushButton#follow_toggle {{
    border: 1px solid {t["stroke-default"]};
    background: {t["bg-control"]};
    color: {t["text-primary"]};
    border-radius: 15px;
    padding: 4px 12px;
    min-height: 20px;
    font-weight: 500;
}}
QPushButton#follow_toggle:hover {{
    background: {t["bg-control-hover"]};
    border-color: {t["stroke-strong"]};
}}
QPushButton#follow_toggle[followed="true"] {{
    background: {t["brand-tint"]};
    border: 1px solid {t["brand"]};
    color: {t["brand"]};
    font-weight: 600;
}}
QPushButton#follow_toggle[followed="true"]:hover {{
    background: {t["st-danger-tint"]};
    border-color: {t["st-danger"]};
    color: {t["st-danger"]};
}}
QPushButton#follow_toggle:disabled {{
    background: {t["bg-layer-alt"]};
    color: {t["text-disabled"]};
    border-color: {t["stroke-subtle"]};
}}
QPushButton#follow_toggle[kb_focus="true"],
QPushButton#follow_toggle[followed="true"][kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 3px 11px;
}}

QProgressBar#task_progress {{
    border: none;
    border-radius: 3px;
    background: {t["stroke-subtle"]};
    height: 6px;
    max-height: 6px;
    text-align: center;
}}
QProgressBar#task_progress::chunk {{
    background: {t["brand"]};
    border-radius: 3px;
}}

QPushButton#auth_pill {{
    background: {t["bg-layer"]};
    border: 1px solid {t["stroke-default"]};
    border-radius: 15px;
    padding: 4px 8px;
    font-size: 12px;
    color: {t["text-primary"]};
    font-weight: 500;
}}
QPushButton#auth_pill:hover {{
    background: {t["bg-control-hover"]};
    border-color: {t["stroke-strong"]};
}}
QPushButton#auth_pill:disabled {{
    background: {t["bg-layer-alt"]};
    color: {t["text-disabled"]};
    border-color: {t["stroke-subtle"]};
}}
QPushButton#auth_pill[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 3px 7px;
}}

QPushButton#advanced_toggle {{
    background: transparent;
    border: 1px solid transparent;
    color: {t["text-secondary"]};
    text-align: left;
    padding: 4px 8px;
    font-size: 12px;
}}
QPushButton#advanced_toggle:hover {{
    background: {t["bg-control-hover"]};
    color: {t["text-primary"]};
}}
QPushButton#advanced_toggle[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 3px 7px;
}}

QPushButton#nav_item {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: {r_ctrl}px;
    text-align: left;
    padding: 7px 12px;
    color: {t["text-secondary"]};
}}
QPushButton#nav_item:hover {{
    background: {t["bg-control-hover"]};
    color: {t["text-primary"]};
}}
QPushButton#nav_item:checked {{
    background: {t["brand-tint"]};
    color: {t["brand"]};
    font-weight: 600;
}}
QPushButton#nav_item[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 6px 11px;
}}

QPushButton#icon_btn, QToolButton#icon_btn {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: {r_ctrl}px;
    padding: 4px;
    min-height: 20px;
    min-width: 20px;
}}
QPushButton#icon_btn:hover, QToolButton#icon_btn:hover {{
    background: {t["bg-control-hover"]};
}}
QPushButton#icon_btn[kb_focus="true"], QToolButton#icon_btn[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 3px;
}}
QPushButton#icon_btn:disabled, QToolButton#icon_btn:disabled {{
    background: transparent;
    color: {t["text-disabled"]};
}}
QPushButton#icon_btn[alert="true"] {{
    background: {t["st-danger-tint"]};
    border: 1px solid {t["st-danger"]};
}}
QPushButton#icon_btn[alert="true"][kb_focus="true"],
QToolButton#icon_btn[alert="true"][kb_focus="true"] {{
    border: 2px solid {t["st-danger"]};
    padding: 3px;
}}

/* Inputs, Combos, SpinBoxes */
QLineEdit, QComboBox, QSpinBox {{
    border: 1px solid {t["stroke-default"]};
    background: {t["bg-control"]};
    color: {t["text-primary"]};
    border-radius: {r_ctrl}px;
    min-height: 22px;
    padding: 5px 12px;
    selection-background-color: {t["brand"]};
    selection-color: {t["text-on-brand"]};
}}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover {{
    border-color: {t["stroke-strong"]};
    background: {t["bg-control-hover"]};
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {{
    border: 2px solid {t["brand"]};
    padding: 4px 11px;
    background: {t["bg-control"]};
}}
QLineEdit[invalid="true"], QComboBox[invalid="true"], QSpinBox[invalid="true"], QPlainTextEdit[invalid="true"] {{
    border: 2px solid {t["st-danger"]};
    padding: 4px 11px;
    background: {t["bg-control"]};
}}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled {{
    background: {t["bg-layer-alt"]};
    color: {t["text-disabled"]};
    border-color: {t["stroke-subtle"]};
}}
QSpinBox {{
    padding: 4px 28px 4px 0px;
}}
QSpinBox:focus {{
    padding: 3px 27px 3px 0px;
}}
QSpinBox QLineEdit {{
    border: none;
    background: transparent;
    padding: 0px;
    margin: 0px;
    min-height: 0px;
}}
QSpinBox::up-button {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 22px;
    border-left: 1px solid {t["stroke-subtle"]};
    border-bottom: 1px solid {t["stroke-subtle"]};
    border-top-right-radius: {r_ctrl}px;
    background: transparent;
}}
QSpinBox::down-button {{
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 22px;
    border-left: 1px solid {t["stroke-subtle"]};
    border-bottom-right-radius: {r_ctrl}px;
    background: transparent;
}}
QSpinBox::up-button:hover, QSpinBox::down-button:hover {{
    background: {t["bg-control-hover"]};
}}
QSpinBox::up-button:pressed, QSpinBox::down-button:pressed {{
    background: {t["bg-control-pressed"]};
}}
{spin_up_arrow_rule}
{spin_down_arrow_rule}
QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 26px;
    border: none;
}}
{down_arrow_rule}
QComboBox QAbstractItemView {{
    background: {t["bg-layer"]};
    color: {t["text-primary"]};
    border: 1px solid {t["stroke-default"]};
    border-radius: {r_ctrl}px;
    selection-background-color: {t["bg-selected"]};
    selection-color: {t["text-primary"]};
    outline: 0;
    padding: 4px;
}}

/* Filter chip checkbox */
QCheckBox {{
    spacing: 8px;
    min-height: 28px;
    color: {t["text-primary"]};
}}
QCheckBox:disabled {{
    color: {t["text-disabled"]};
}}
QCheckBox#filter_chip {{
    spacing: 0px;
    border: 1px solid {t["stroke-default"]};
    background: {t["bg-control"]};
    color: {t["text-secondary"]};
    border-radius: 15px;
    padding: 4px 12px;
    min-height: 22px;
    font-weight: 500;
}}
QCheckBox#filter_chip:hover {{
    border-color: {t["stroke-strong"]};
    background: {t["bg-control-hover"]};
    color: {t["text-primary"]};
}}
QCheckBox#filter_chip:checked {{
    background: {t["brand-tint"]};
    border-color: {t["brand"]};
    color: {t["brand"]};
    font-weight: 600;
}}
QCheckBox#filter_chip[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    padding: 3px 11px;
}}
QCheckBox#filter_chip::indicator {{
    width: 0px;
    height: 0px;
    border: none;
    background: transparent;
    margin: 0px;
    padding: 0px;
}}

/* Table & List: no outer focus box on QTableWidget (keyboard row focus is drawn pixel-aligned by delegates) */
QTableWidget, QListWidget {{
    border: none;
    background: {t["bg-layer"]};
    color: {t["text-primary"]};
    selection-background-color: {t["bg-selected"]};
    selection-color: {t["text-primary"]};
    outline: 0;
}}
QListWidget[kb_focus="true"] {{
    border: 2px solid {t["brand"]};
    border-radius: {r_ctrl}px;
}}
QTableWidget::item {{
    padding: 6px 10px;
    border-bottom: 1px solid {t["stroke-subtle"]};
}}
QTableWidget::item:hover:!selected {{
    background: {t["bg-layer-alt"]};
}}
QTableWidget::item:selected {{
    background: {t["bg-selected"]};
    color: {t["text-primary"]};
}}
QListWidget::item {{
    padding: 7px 10px;
    border-bottom: 1px solid {t["stroke-subtle"]};
    border-radius: 4px;
}}
QListWidget::item:hover:!selected {{
    background: {t["bg-layer-alt"]};
}}
QListWidget::item:selected {{
    background: {t["bg-selected"]};
    color: {t["text-primary"]};
}}
QHeaderView::section {{
    background: {t["bg-layer-alt"]};
    color: {t["text-secondary"]};
    padding: 8px 10px;
    font-size: 12px;
    font-weight: 600;
    border: none;
    border-bottom: 1px solid {t["stroke-default"]};
}}
QSplitter::handle {{
    background: transparent;
    width: 10px;
    height: 10px;
}}
QTextEdit, QPlainTextEdit {{
    border: 1px solid {t["stroke-subtle"]};
    border-radius: {r_ctrl}px;
    background: {t["bg-layer-alt"]};
    color: {t["text-primary"]};
    padding: 8px 10px;
    selection-background-color: {t["brand"]};
    selection-color: {t["text-on-brand"]};
}}
QTextEdit:focus, QPlainTextEdit:focus {{
    border: 2px solid {t["brand"]};
    padding: 7px 9px;
}}

/* Menus */
QMenu {{
    background: {t["bg-layer"]};
    color: {t["text-primary"]};
    border: 1px solid {t["stroke-default"]};
    border-radius: {r_card}px;
    padding: 4px;
}}
QMenu::item {{
    padding: 7px 16px;
    border-radius: 4px;
}}
QMenu::item:selected {{
    background: {t["bg-selected"]};
    color: {t["text-primary"]};
}}
QMenu::item:disabled {{
    color: {t["text-disabled"]};
}}
QMenu::separator {{
    height: 1px;
    background: {t["stroke-subtle"]};
    margin: 4px 8px;
}}

/* QMessageBox unified theme */
QMessageBox {{
    background: {t["bg-layer"]};
    color: {t["text-primary"]};
}}
QMessageBox QLabel {{
    color: {t["text-primary"]};
    font-size: 13px;
}}
QMessageBox QPushButton {{
    min-width: 76px;
    min-height: 22px;
    padding: 5px 14px;
}}

/* Scrollbars */
QScrollBar:vertical {{
    background: transparent;
    width: 6px;
    margin: 2px 0;
}}
QScrollBar::handle:vertical {{
    background: {t["stroke-strong"]};
    border-radius: 3px;
    min-height: 28px;
}}
QScrollBar::handle:vertical:hover {{
    background: {t["text-tertiary"]};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 6px;
    margin: 0 2px;
}}
QScrollBar::handle:horizontal {{
    background: {t["stroke-strong"]};
    border-radius: 3px;
    min-width: 28px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: transparent;
    width: 0px;
}}

/* ToolTip */
QToolTip {{
    background: {t["bg-layer"]};
    color: {t["text-primary"]};
    border: 1px solid {t["stroke-default"]};
    border-radius: {r_ctrl}px;
    padding: 5px 8px;
    font-size: 12px;
}}
"""
    _QSS_CACHE[resolved] = qss
    return qss


def _build_palette(mode: str) -> G.QPalette:
    resolved = resolve_mode(mode)
    cached = _PALETTE_CACHE.get(resolved)
    if cached is not None:
        return G.QPalette(cached)
    t = TOKENS[resolved]
    pal = G.QPalette()
    pal.setColor(G.QPalette.Window, G.QColor(t["bg-canvas"]))
    pal.setColor(G.QPalette.WindowText, G.QColor(t["text-primary"]))
    pal.setColor(G.QPalette.Base, G.QColor(t["bg-layer"]))
    pal.setColor(G.QPalette.AlternateBase, G.QColor(t["bg-layer-alt"]))
    pal.setColor(G.QPalette.Text, G.QColor(t["text-primary"]))
    pal.setColor(G.QPalette.Button, G.QColor(t["bg-control"]))
    pal.setColor(G.QPalette.ButtonText, G.QColor(t["text-primary"]))
    pal.setColor(G.QPalette.Highlight, G.QColor(t["brand"]))
    pal.setColor(G.QPalette.HighlightedText, G.QColor(t["text-on-brand"]))
    pal.setColor(G.QPalette.PlaceholderText, G.QColor(t["text-tertiary"]))
    pal.setColor(G.QPalette.ToolTipBase, G.QColor(t["bg-layer"]))
    pal.setColor(G.QPalette.ToolTipText, G.QColor(t["text-primary"]))
    pal.setColor(G.QPalette.Disabled, G.QPalette.Text, G.QColor(t["text-disabled"]))
    pal.setColor(G.QPalette.Disabled, G.QPalette.ButtonText, G.QColor(t["text-disabled"]))
    pal.setColor(G.QPalette.Disabled, G.QPalette.WindowText, G.QColor(t["text-disabled"]))
    _PALETTE_CACHE[resolved] = pal
    return G.QPalette(pal)


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int] | None:
    h = str(hex_color or "").strip().lstrip("#")
    if len(h) != 6:
        return None
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return None


def sync_window_titlebar(widget: W.QWidget | None, mode: str | None = None) -> bool:
    """Sync Win10/11 native DWM chrome (dark mode, rounded corners, border, frameless frame)."""
    if widget is None or os.name != "nt":
        return False
    try:
        app = G.QGuiApplication.instance()
        if app is not None and app.platformName().lower() == "offscreen":
            return False
        if not widget.isWindow():
            return False
        hwnd = int(widget.winId())
    except Exception:
        return False
    resolved = resolve_mode(mode or _ACTIVE_MODE)
    border_rgb = _hex_to_rgb(TOKENS[resolved]["stroke-default"])
    opts_fn = getattr(widget, "frameless_chrome_options", None)
    opts = opts_fn() if callable(opts_fn) else {"frameless": False}
    return windows.apply_window_dwm_chrome(
        hwnd,
        dark=(resolved == "dark"),
        border_rgb=border_rgb,
        rounded=True,
        **opts,
    )


class _KeyboardFocusFilter(C.QObject):
    """App-wide :focus-visible tracker separating keyboard navigation from mouse clicks."""

    _NAV_KEYS = frozenset(
        {
            C.Qt.Key_Tab,
            C.Qt.Key_Backtab,
            C.Qt.Key_Up,
            C.Qt.Key_Down,
            C.Qt.Key_Left,
            C.Qt.Key_Right,
            C.Qt.Key_Home,
            C.Qt.Key_End,
            C.Qt.Key_PageUp,
            C.Qt.Key_PageDown,
            C.Qt.Key_Space,
            C.Qt.Key_Return,
            C.Qt.Key_Enter,
        }
    )

    def __init__(self, parent: C.QObject | None = None) -> None:
        super().__init__(parent)
        self._keyboard_mode = False

    @staticmethod
    def _set_kb_focus(widget: W.QWidget | None, active: bool) -> None:
        if widget is None:
            return
        want = "true" if active else "false"
        if widget.property("kb_focus") == want:
            return
        widget.setProperty("kb_focus", want)
        try:
            st = widget.style()
            if st is not None:
                st.unpolish(widget)
                st.polish(widget)
            widget.update()
            if isinstance(widget, W.QAbstractItemView) and widget.viewport() is not None:
                widget.viewport().update()
        except RuntimeError:
            pass

    def eventFilter(self, obj: C.QObject, event: C.QEvent) -> bool:
        etype = event.type()
        if etype == C.QEvent.MouseButtonPress:
            self._keyboard_mode = False
            fw = W.QApplication.focusWidget()
            if fw is not None:
                self._set_kb_focus(fw, False)
            if isinstance(obj, W.QWidget):
                self._set_kb_focus(obj, False)
        elif etype == C.QEvent.KeyPress and isinstance(event, G.QKeyEvent):
            if event.key() in self._NAV_KEYS:
                self._keyboard_mode = True
                fw = W.QApplication.focusWidget()
                if fw is not None:
                    self._set_kb_focus(fw, True)
        elif etype == C.QEvent.FocusIn and isinstance(obj, W.QWidget) and isinstance(event, G.QFocusEvent):
            reason = event.reason()
            if reason in (
                C.Qt.FocusReason.TabFocusReason,
                C.Qt.FocusReason.BacktabFocusReason,
                C.Qt.FocusReason.ShortcutFocusReason,
            ):
                self._keyboard_mode = True
                self._set_kb_focus(obj, True)
            elif reason == C.Qt.FocusReason.MouseFocusReason:
                self._keyboard_mode = False
                self._set_kb_focus(obj, False)
            else:
                self._set_kb_focus(obj, self._keyboard_mode)
        elif etype == C.QEvent.FocusOut and isinstance(obj, W.QWidget):
            self._set_kb_focus(obj, False)
        return False


def ensure_keyboard_focus_filter(app: W.QApplication | None) -> None:
    """Install the idempotent app-wide :focus-visible filter once per QApplication."""
    if app is None or not isinstance(app, C.QObject):
        return
    if getattr(app, "_natslive_kb_focus_filter", None) is not None:
        return
    flt = _KeyboardFocusFilter(app)
    app.installEventFilter(flt)
    app._natslive_kb_focus_filter = flt  # type: ignore[attr-defined]


def apply_theme(app: W.QApplication | None, mode: str) -> str:
    global _ACTIVE_MODE
    resolved = resolve_mode(mode)
    _ACTIVE_MODE = resolved
    if app is not None:
        ensure_keyboard_focus_filter(app)
        # Tolerate duck-typed app objects (test doubles) that only expose part of
        # the QApplication surface; a real QApplication always has both setters.
        set_palette = getattr(app, "setPalette", None)
        if callable(set_palette):
            set_palette(_build_palette(resolved))
        set_stylesheet = getattr(app, "setStyleSheet", None)
        if callable(set_stylesheet):
            set_stylesheet(build_qss(resolved))
        top_levels = getattr(app, "topLevelWidgets", None)
        if callable(top_levels):
            for w in top_levels():
                sync_window_titlebar(w, resolved)
                refresh_chrome = getattr(w, "refresh_chrome_theme", None)
                if callable(refresh_chrome):
                    refresh_chrome(resolved)
    return resolved


def _relative_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4))

    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    l1 = _relative_luminance(fg_hex)
    l2 = _relative_luminance(bg_hex)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)
