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
_ICON_CACHE: dict[tuple[str, str, int], G.QIcon] = {}
_RENDERER_CACHE: dict[tuple[str, str], S.QSvgRenderer] = {}


def clear_cache() -> None:
    _PIXMAP_CACHE.clear()
    _ICON_CACHE.clear()
    _RENDERER_CACHE.clear()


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
    scale: int = 2,
) -> G.QPixmap:
    hex_color = _resolve_color(color, mode)
    key = (name, hex_color, size, scale)
    cached = _PIXMAP_CACHE.get(key)
    if cached is not None:
        return cached
    pm = G.QPixmap(size * scale, size * scale)
    pm.fill(C.Qt.transparent)
    pm.setDevicePixelRatio(float(scale))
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
) -> G.QIcon:
    hex_color = _resolve_color(color, mode)
    key = (name, hex_color, size)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached
    ic = G.QIcon()
    ic.addPixmap(pixmap(name, size, color=hex_color, mode=mode, scale=2))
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
