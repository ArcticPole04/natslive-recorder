"""Vendored Fluent UI System Icons loader with theme-token tinting."""

from __future__ import annotations

from pathlib import Path

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtSvg as S

from . import theme

ICONS_DIR = Path(__file__).resolve().parent / "assets" / "icons"

_RAW_CACHE: dict[str, str] = {}
_PIXMAP_CACHE: dict[tuple[str, str, int, int], G.QPixmap] = {}
_ICON_CACHE: dict[tuple[str, str, str, int, int], G.QIcon] = {}
_RENDERER_CACHE: dict[tuple[str, str], S.QSvgRenderer] = {}


def clear_cache() -> None:
    _PIXMAP_CACHE.clear()
    _ICON_CACHE.clear()
    _RENDERER_CACHE.clear()


def _effective_dpr(
    scale: float | None = None,
    *,
    widget: object | None = None,
    screen: G.QScreen | None = None,
) -> float:
    if scale is not None:
        return max(1.0, min(4.0, float(scale)))
    if screen is not None:
        return max(1.0, min(4.0, float(screen.devicePixelRatio())))
    if widget is not None:
        scr_fn = getattr(widget, "screen", None)
        if callable(scr_fn):
            w_scr = scr_fn()
            if w_scr is not None:
                return max(1.0, min(4.0, float(w_scr.devicePixelRatio())))
        dpr_fn = getattr(widget, "devicePixelRatioF", None)
        if callable(dpr_fn):
            return max(1.0, min(4.0, float(dpr_fn())))
    app = G.QGuiApplication.instance()
    dpr = 1.0
    if app is not None:
        active_fn = getattr(app, "activeWindow", None)
        active_win = active_fn() if callable(active_fn) else None
        win_scr_fn = getattr(active_win, "screen", None) if active_win is not None else None
        win_scr = win_scr_fn() if callable(win_scr_fn) else None
        if win_scr is not None:
            dpr = float(win_scr.devicePixelRatio())
        else:
            scr = app.primaryScreen()
            if scr is not None:
                dpr = float(scr.devicePixelRatio())
            else:
                dpr = float(app.devicePixelRatio())
    return max(1.0, min(4.0, dpr))


def _raw_svg(name: str) -> str:
    raw = _RAW_CACHE.get(name)
    if raw is not None:
        return raw
    path = ICONS_DIR / f"{name}.svg"
    if not path.is_file():
        return ""
    raw = path.read_text(encoding="utf-8")
    _RAW_CACHE[name] = raw
    return raw


def _resolve_color(color: str | None, mode: str | None = None) -> str:
    m = theme.resolve_mode(mode or theme.current_mode())
    if not color:
        return theme.token(m, "text-secondary")
    if color.startswith("#"):
        return color
    return theme.token(m, color)


def _renderer(name: str, hex_color: str) -> S.QSvgRenderer | None:
    key = (name, hex_color)
    cached = _RENDERER_CACHE.get(key)
    if cached is not None:
        return cached
    raw = _raw_svg(name)
    if not raw:
        return None
    tinted = raw.replace("currentColor", hex_color)
    renderer = S.QSvgRenderer(C.QByteArray(tinted.encode("utf-8")))
    if not renderer.isValid():
        return None
    _RENDERER_CACHE[key] = renderer
    return renderer


def pixmap(
    name: str,
    size: int = 16,
    *,
    color: str | None = None,
    mode: str | None = None,
    scale: float | None = None,
    widget: object | None = None,
    screen: G.QScreen | None = None,
) -> G.QPixmap:
    hex_color = _resolve_color(color, mode)
    dpr = _effective_dpr(scale, widget=widget, screen=screen)
    dpr_key = int(round(dpr * 100))
    key = (name, hex_color, size, dpr_key)
    cached = _PIXMAP_CACHE.get(key)
    if cached is not None:
        return cached
    px = max(1, int(round(size * dpr)))
    pm = G.QPixmap(px, px)
    pm.fill(C.Qt.transparent)
    pm.setDevicePixelRatio(dpr)
    renderer = _renderer(name, hex_color)
    if renderer is not None:
        painter = G.QPainter(pm)
        painter.setRenderHint(G.QPainter.Antialiasing)
        renderer.render(painter, C.QRectF(0, 0, size, size))
        painter.end()
    _PIXMAP_CACHE[key] = pm
    return pm


def icon(
    name: str,
    size: int = 16,
    *,
    color: str | None = None,
    mode: str | None = None,
    scale: float | None = None,
    widget: object | None = None,
    screen: G.QScreen | None = None,
) -> G.QIcon:
    resolved_mode = theme.resolve_mode(mode or theme.current_mode())
    hex_color = _resolve_color(color, resolved_mode)
    disabled_hex = theme.token(resolved_mode, "text-disabled")
    dpr = _effective_dpr(scale, widget=widget, screen=screen)
    dpr_key = int(round(dpr * 100))
    key = (name, hex_color, disabled_hex, size, dpr_key)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached
    ic = G.QIcon()
    ic.addPixmap(
        pixmap(name, size, color=hex_color, mode=resolved_mode, scale=dpr),
        G.QIcon.Mode.Normal,
        G.QIcon.State.Off,
    )
    ic.addPixmap(
        pixmap(name, size, color=disabled_hex, mode=resolved_mode, scale=dpr),
        G.QIcon.Mode.Disabled,
        G.QIcon.State.Off,
    )
    _ICON_CACHE[key] = ic
    return ic


def paint(
    painter: G.QPainter,
    name: str,
    rect: C.QRectF,
    *,
    color: str | None = None,
    mode: str | None = None,
) -> None:
    hex_color = _resolve_color(color, mode)
    renderer = _renderer(name, hex_color)
    if renderer is not None:
        renderer.render(painter, rect)
