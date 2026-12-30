"""Lightweight Fluent 3 widgets and table delegates."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from . import chrome, icons, theme

BOOKING_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("自动判断（推荐）", "auto"),
    ("直播录制", "live"),
    ("回放补录", "vod"),
)

BOOKING_CAMERA_OPTIONS: tuple[tuple[str, str], ...] = (
    ("双机位（主+副）", "both"),
    ("仅主机位", "main"),
    ("仅副机位", "secondary"),
)

DIALOG_SIZE_PRESETS: dict[str, tuple[int, int]] = {
    "compact": (500, 360),
    "standard": (700, 520),
    "wide": (760, 560),
}
MAX_DIALOG_HEIGHT = 600


@dataclass(frozen=True)
class StatusSpec:
    semantic: str
    icon: str
    dot: bool
    fg_token: str
    bg_token: str
    dot_token: str = ""


_STATUS_RULES: tuple[tuple[tuple[str, ...], StatusSpec], ...] = (
    (
        ("已失效",),
        StatusSpec("danger", "warning", False, "st-danger", "st-danger-tint"),
    ),
    (
        ("未完成", "失败"),
        StatusSpec("danger", "dismiss_circle", False, "st-danger", "st-danger-tint"),
    ),
    (
        ("待核对",),
        StatusSpec("warning", "question_circle", False, "st-warning", "st-warning-tint"),
    ),
    (
        ("待确认", "已中断"),
        StatusSpec("warning", "question_circle", False, "st-warning", "st-warning-tint"),
    ),
    (
        ("疑似出演",),
        StatusSpec("warning", "person_question", False, "st-warning", "st-warning-tint"),
    ),
    (
        ("等待回放", "等待补全", "等待补录", "排队等待", "回放转码中"),
        StatusSpec("warning", "clock", False, "st-warning", "st-warning-tint"),
    ),
    (
        ("需 Gold 会员",),
        StatusSpec("warning", "person_key", False, "st-warning", "st-warning-tint"),
    ),
    (
        ("部分完成", "可用"),
        StatusSpec("warning", "circle_half", False, "st-warning", "st-warning-tint"),
    ),
    (
        ("录制中", "补录中", "直播中"),
        StatusSpec("live", "", True, "st-live", "st-live-tint", "st-live-dot"),
    ),
    (
        ("已核验", "完整", "已补全", "已完成"),
        StatusSpec("success", "checkmark_circle", False, "st-success", "st-success-tint"),
    ),
    (
        ("可补录回放",),
        StatusSpec("info", "film", False, "st-info", "st-info-tint"),
    ),
    (
        ("已预约",),
        StatusSpec("info", "calendar", False, "st-info", "st-info-tint"),
    ),
    (
        ("待开播", "待定档"),
        StatusSpec("neutral", "", False, "st-neutral", "st-neutral-tint"),
    ),
    (
        ("已取消", "场次已取消", "无可用回放", "已结束"),
        StatusSpec("neutral", "subtract_circle", False, "st-neutral", "st-neutral-tint"),
    ),
    (
        ("未读",),
        StatusSpec("info", "", True, "st-info", "st-info-tint", "brand"),
    ),
    (
        ("已读",),
        StatusSpec("neutral", "", False, "st-neutral", "st-neutral-tint"),
    ),
)

_FALLBACK_SPEC = StatusSpec("neutral", "info", False, "st-neutral", "st-neutral-tint")


def semantic_for_status(text: str) -> StatusSpec:
    """Pure priority mapping from status column text to Fluent semantic spec."""
    s = text or ""
    for needles, spec in _STATUS_RULES:
        if any(n in s for n in needles):
            return spec
    return _FALLBACK_SPEC


def paint_status_pill(
    painter: G.QPainter,
    rect: C.QRect,
    text: str,
    *,
    height: int = 22,
    align_left: bool = True,
    mode: str | None = None,
    selected: bool = False,
) -> None:
    if not text:
        return
    m = theme.resolve_mode(mode or theme.current_mode())
    spec = semantic_for_status(text)
    fg = G.QColor(theme.token(m, spec.fg_token))
    bg = G.QColor(theme.token(m, spec.bg_token))

    painter.save()
    painter.setRenderHint(G.QPainter.Antialiasing)

    font = painter.font()
    font.setPixelSize(12)
    font.setWeight(G.QFont.DemiBold)
    painter.setFont(font)
    fm = G.QFontMetrics(font)

    pad_x = 8
    icon_size = 14
    dot_size = 7
    gap = 4
    prefix_w = 0
    if spec.dot:
        prefix_w = dot_size + gap + 1
    elif spec.icon:
        prefix_w = icon_size + gap

    max_pill_w = max(40, rect.width() - 8)
    avail_text_w = max(16, max_pill_w - pad_x * 2 - prefix_w)
    elided = fm.elidedText(text, C.Qt.ElideRight, avail_text_w)
    text_w = fm.horizontalAdvance(elided)
    pill_w = min(max_pill_w, pad_x * 2 + prefix_w + text_w + 2)
    pill_h = min(height, rect.height() - 4)

    x = rect.left() + (4 if align_left else max(0, (rect.width() - pill_w) // 2))
    y = rect.top() + (rect.height() - pill_h) // 2
    pill_rect = C.QRectF(x, y, pill_w, pill_h)

    if selected:
        border_col = G.QColor(fg)
        border_col.setAlpha(115)
        painter.setPen(G.QPen(border_col, 1.0))
    else:
        painter.setPen(C.Qt.NoPen)
    painter.setBrush(bg)
    painter.drawRoundedRect(pill_rect, pill_h / 2.0, pill_h / 2.0)

    cx = x + pad_x
    cy = y + pill_h / 2.0
    if spec.dot:
        dot_color = G.QColor(theme.token(m, spec.dot_token or spec.fg_token))
        painter.setPen(C.Qt.NoPen)
        painter.setBrush(dot_color)
        painter.drawEllipse(C.QRectF(cx, cy - dot_size / 2.0, dot_size, dot_size))
        cx += dot_size + gap + 1
    elif spec.icon:
        icon_rect = C.QRectF(cx, cy - icon_size / 2.0, icon_size, icon_size)
        icons.paint(painter, spec.icon, icon_rect, color=spec.fg_token, mode=m)
        cx += icon_size + gap

    painter.setPen(fg)
    text_rect = C.QRectF(cx, y, max(10, pill_w - (cx - x) - pad_x + 2), pill_h)
    painter.drawText(text_rect, C.Qt.AlignVCenter | C.Qt.AlignLeft, elided)
    painter.restore()


def _paint_row_bg(
    painter: G.QPainter,
    option: W.QStyleOptionViewItem,
    index: C.QModelIndex | None = None,
    *,
    draw_left_bar: bool = False,
) -> None:
    m = theme.current_mode()
    selected = bool(option.state & W.QStyle.State_Selected)
    hovered = bool(option.state & W.QStyle.State_MouseOver)
    if not hovered and index is not None and option.widget is not None:
        hovered_row = option.widget.property("_hovered_row")
        if isinstance(hovered_row, int) and hovered_row == index.row():
            hovered = True
    if selected:
        bg = G.QColor(theme.token(m, "bg-selected"))
    elif hovered:
        bg = G.QColor(theme.token(m, "bg-layer-alt"))
    else:
        bg = G.QColor(theme.token(m, "bg-layer"))
    painter.save()
    painter.fillRect(option.rect, bg)
    # 1px subtle bottom divider
    painter.setPen(G.QColor(theme.token(m, "stroke-subtle")))
    y = option.rect.bottom()
    painter.drawLine(option.rect.left(), y, option.rect.right(), y)
    # Compute keyboard focus state first so left selection bar never thickens the 2px focus frame
    tbl = option.widget
    draw_kb_focus = (
        index is not None
        and isinstance(tbl, W.QAbstractItemView)
        and tbl.hasFocus()
        and tbl.property("kb_focus") == "true"
        and tbl.currentIndex().isValid()
        and tbl.currentIndex().row() == index.row()
    )
    # 3px left brand indicator bar for selected row (suppressed while 2px keyboard focus ring is active)
    if selected and draw_left_bar and not draw_kb_focus:
        bar_rect = C.QRect(option.rect.left(), option.rect.top() + 4, 3, option.rect.height() - 8)
        painter.setPen(C.Qt.NoPen)
        painter.setBrush(G.QColor(theme.token(m, "brand")))
        painter.drawRoundedRect(bar_rect, 1.5, 1.5)
    # Uniform device-pixel-aligned 2px row focus frame when navigating table via keyboard (:focus-visible)
    if draw_kb_focus:
        r = option.rect
        fc = G.QColor(theme.token(m, "brand"))
        bw = 2
        painter.fillRect(C.QRect(r.left(), r.top(), r.width(), bw), fc)
        painter.fillRect(C.QRect(r.left(), r.bottom() - bw + 1, r.width(), bw), fc)
        if index.column() == 0:
            painter.fillRect(C.QRect(r.left(), r.top(), bw, r.height()), fc)
        model = tbl.model()
        last_col = (model.columnCount() - 1) if model is not None else 2
        if index.column() == last_col:
            painter.fillRect(C.QRect(r.right() - bw + 1, r.top(), bw, r.height()), fc)
    painter.restore()


class TimeOrReadDelegate(W.QStyledItemDelegate):
    """Column 0: single-line monospace local time (JST in tooltip) or read/unread badge."""

    def sizeHint(
        self,
        option: W.QStyleOptionViewItem,
        index: C.QModelIndex,
    ) -> C.QSize:
        text = str(index.data(C.Qt.DisplayRole) or "")
        if text in ("未读", "已读"):
            f = G.QFont(option.font)
            f.setPixelSize(12)
            f.setWeight(G.QFont.DemiBold)
            fm = G.QFontMetrics(f)
            w = max(84, fm.horizontalAdvance(text) + 36)
            return C.QSize(w, 52)
        mono = G.QFont("Cascadia Mono")
        mono.setStyleHint(G.QFont.Monospace)
        mono.setPixelSize(13)
        main_w = G.QFontMetrics(mono).horizontalAdvance(text)
        w = max(116, main_w + 26)
        return C.QSize(w, 52)

    def paint(
        self,
        painter: G.QPainter,
        option: W.QStyleOptionViewItem,
        index: C.QModelIndex,
    ) -> None:
        _paint_row_bg(painter, option, index, draw_left_bar=True)
        text = str(index.data(C.Qt.DisplayRole) or "")
        if text in ("未读", "已读"):
            inner = option.rect.adjusted(10, 0, -6, 0)
            selected = bool(option.state & W.QStyle.State_Selected)
            paint_status_pill(painter, inner, text, height=22, align_left=True, selected=selected)
            return
        m = theme.current_mode()
        painter.save()
        rect = option.rect.adjusted(12, 4, -6, -4)
        mono = G.QFont("Cascadia Mono")
        mono.setStyleHint(G.QFont.Monospace)
        mono.setPixelSize(13)
        painter.setFont(mono)
        painter.setPen(G.QColor(theme.token(m, "text-primary")))
        painter.drawText(rect, C.Qt.AlignLeft | C.Qt.AlignVCenter, text)
        painter.restore()


class EpisodeDelegate(W.QStyledItemDelegate):
    """Column 1: clickable inline star + 2-line cast (13/600) + series/title (12/400)."""

    @staticmethod
    def star_rect(rect: C.QRect) -> C.QRect:
        sz = 24
        x = rect.left() + 8
        y = rect.top() + (rect.height() - sz) // 2
        return C.QRect(x, y, sz, sz)

    def paint(
        self,
        painter: G.QPainter,
        option: W.QStyleOptionViewItem,
        index: C.QModelIndex,
    ) -> None:
        _paint_row_bg(painter, option, index, draw_left_bar=False)
        raw = str(index.data(C.Qt.DisplayRole) or "")
        important = bool(index.data(C.Qt.UserRole + 1))
        show_star = index.data(C.Qt.UserRole + 3) is not False
        lines = raw.split("\n", 1)
        line1 = lines[0]
        line2 = lines[1] if len(lines) > 1 else ""
        if show_star and line1.startswith("★"):
            important = True
            line1 = line1.lstrip("★").strip()

        m = theme.current_mode()
        painter.save()
        painter.setRenderHint(G.QPainter.Antialiasing)

        if show_star:
            sr = self.star_rect(option.rect)
            star_sz = 16
            sx = sr.left() + (sr.width() - star_sz) / 2.0
            sy = sr.top() + (sr.height() - star_sz) / 2.0
            icons.paint(
                painter,
                "star_filled" if important else "star",
                C.QRectF(sx, sy, star_sz, star_sz),
                color="st-warning" if important else "text-tertiary",
                mode=m,
            )
            text_left = sr.right() + 6
        else:
            text_left = option.rect.left() + 12
        text_top = option.rect.top() + 6
        text_w = max(10, option.rect.right() - 10 - text_left)
        text_h = max(16, option.rect.height() - 12)
        half = text_h // 2

        f1 = G.QFont(option.font)
        f1.setPixelSize(13)
        f1.setWeight(G.QFont.DemiBold)
        painter.setFont(f1)
        fm1 = G.QFontMetrics(f1)
        top_rect = C.QRect(text_left, text_top + 1, text_w, half)
        painter.setPen(G.QColor(theme.token(m, "text-primary")))
        elided1 = fm1.elidedText(line1, C.Qt.ElideRight, text_w)
        painter.drawText(top_rect, C.Qt.AlignLeft | C.Qt.AlignVCenter, elided1)

        if line2:
            f2 = G.QFont(option.font)
            f2.setPixelSize(12)
            f2.setWeight(G.QFont.Normal)
            painter.setFont(f2)
            fm2 = G.QFontMetrics(f2)
            bot_rect = C.QRect(text_left, text_top + half + 1, text_w, half)
            painter.setPen(G.QColor(theme.token(m, "text-secondary")))
            elided2 = fm2.elidedText(line2, C.Qt.ElideRight, text_w)
            painter.drawText(bot_rect, C.Qt.AlignLeft | C.Qt.AlignVCenter, elided2)

        painter.restore()


class StatusBadgeDelegate(W.QStyledItemDelegate):
    """Column 2: semantic status pill badge, right-aligned timestamp, or action link."""

    def sizeHint(
        self,
        option: W.QStyleOptionViewItem,
        index: C.QModelIndex,
    ) -> C.QSize:
        text = str(index.data(C.Qt.DisplayRole) or "")
        role_kind = index.data(C.Qt.UserRole + 4)
        if role_kind in ("timestamp", "telemetry"):
            mono = G.QFont("Cascadia Mono")
            mono.setStyleHint(G.QFont.Monospace)
            mono.setPixelSize(12)
            min_w = 152 if role_kind == "telemetry" else 124
            w = max(min_w, G.QFontMetrics(mono).horizontalAdvance(text) + 24)
            return C.QSize(w, 52)
        f = G.QFont(option.font)
        f.setPixelSize(12)
        f.setWeight(G.QFont.DemiBold)
        fm = G.QFontMetrics(f)
        spec = semantic_for_status(text)
        prefix_w = 18 if spec.icon else (12 if spec.dot else 0)
        w = max(152, fm.horizontalAdvance(text) + prefix_w + 40)
        return C.QSize(w, 52)

    def paint(
        self,
        painter: G.QPainter,
        option: W.QStyleOptionViewItem,
        index: C.QModelIndex,
    ) -> None:
        _paint_row_bg(painter, option, index, draw_left_bar=False)
        text = str(index.data(C.Qt.DisplayRole) or "")
        inner = option.rect.adjusted(6, 0, -10, 0)
        role_kind = index.data(C.Qt.UserRole + 4)
        if role_kind in ("timestamp", "telemetry"):
            m = theme.current_mode()
            painter.save()
            mono = G.QFont("Cascadia Mono")
            mono.setStyleHint(G.QFont.Monospace)
            mono.setPixelSize(12)
            painter.setFont(mono)
            color_tok = "brand" if role_kind == "telemetry" else "text-secondary"
            painter.setPen(G.QColor(theme.token(m, color_tok)))
            fm = G.QFontMetrics(mono)
            elided = fm.elidedText(text, C.Qt.ElideRight, max(20, inner.width()))
            painter.drawText(inner, C.Qt.AlignRight | C.Qt.AlignVCenter, elided)
            painter.restore()
            return
        if text == "查看详情":
            m = theme.current_mode()
            painter.save()
            painter.setRenderHint(G.QPainter.Antialiasing)
            f = G.QFont(option.font)
            f.setPixelSize(12)
            f.setWeight(G.QFont.DemiBold)
            painter.setFont(f)
            fm = G.QFontMetrics(f)
            tw = fm.horizontalAdvance(text)
            painter.setPen(G.QColor(theme.token(m, "brand")))
            painter.drawText(inner, C.Qt.AlignLeft | C.Qt.AlignVCenter, text)
            icon_sz = 14
            ix = inner.left() + tw + 4
            iy = inner.top() + (inner.height() - icon_sz) / 2.0
            icons.paint(
                painter,
                "arrow_right",
                C.QRectF(ix, iy, icon_sz, icon_sz),
                color="brand",
                mode=m,
            )
            painter.restore()
            return
        selected = bool(option.state & W.QStyle.State_Selected)
        paint_status_pill(painter, inner, text, height=22, align_left=True, selected=selected)


class StatusPill(W.QWidget):
    """Large status pill (24px) for the inspector header."""

    def __init__(self, text: str = "", parent: W.QWidget | None = None) -> None:
        super().__init__(parent)
        self._text = text
        self.setFixedHeight(26)
        self.setSizePolicy(W.QSizePolicy.Maximum, W.QSizePolicy.Fixed)

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        if self._text != text:
            self._text = text
            self.updateGeometry()
            self.update()

    def sizeHint(self) -> C.QSize:
        if not self._text:
            return C.QSize(0, 26)
        font = G.QFont(self.font())
        font.setPixelSize(12)
        font.setWeight(G.QFont.DemiBold)
        fm = G.QFontMetrics(font)
        w = fm.horizontalAdvance(self._text) + 46
        return C.QSize(max(72, w), 26)

    def paintEvent(self, _event: G.QPaintEvent) -> None:
        if not self._text:
            return
        painter = G.QPainter(self)
        paint_status_pill(painter, self.rect(), self._text, height=24, align_left=True)
        painter.end()


class Divider(W.QFrame):
    """1px subtle horizontal divider."""

    def __init__(self, parent: W.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("divider")
        self.setFrameShape(W.QFrame.HLine)
        self.setFixedHeight(1)


class SwitchCheckBox(W.QCheckBox):
    """Fluent 3 toggle switch that remains a QCheckBox subclass for test compatibility."""

    def __init__(self, text: str = "", parent: W.QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setCursor(C.Qt.PointingHandCursor)
        self.setMinimumHeight(28)

    def sizeHint(self) -> C.QSize:
        fm = self.fontMetrics()
        tw = fm.horizontalAdvance(self.text()) if self.text() else 0
        return C.QSize(44 + (10 + tw if tw else 0) + 4, 28)

    def hitButton(self, pos: C.QPoint) -> bool:
        return self.rect().contains(pos)

    def paintEvent(self, _event: G.QPaintEvent) -> None:
        painter = G.QPainter(self)
        painter.setRenderHint(G.QPainter.Antialiasing)
        m = theme.current_mode()
        checked = self.isChecked()
        enabled = self.isEnabled()

        track_w, track_h = 40, 20
        thumb_d = 14
        ty = (self.height() - track_h) / 2.0
        track_rect = C.QRectF(2.5, ty, track_w, track_h)

        if self.hasFocus() and self.property("kb_focus") == "true":
            focus_pen = G.QPen(G.QColor(theme.token(m, "brand")), 2.0)
            painter.setPen(focus_pen)
            painter.setBrush(C.Qt.NoBrush)
            focus_rect = track_rect.adjusted(-1.5, -1.5, 1.5, 1.5)
            painter.drawRoundedRect(focus_rect, (track_h + 3.0) / 2.0, (track_h + 3.0) / 2.0)

        if not enabled:
            track_bg = G.QColor(theme.token(m, "bg-layer-alt"))
            track_border = G.QColor(theme.token(m, "stroke-subtle"))
            thumb_color = G.QColor(theme.token(m, "text-disabled"))
        elif checked:
            track_bg = G.QColor(theme.token(m, "brand"))
            track_border = track_bg
            thumb_color = G.QColor(theme.token(m, "switch-thumb"))
        else:
            # Off track must stay visible against bg-layer; bg-control is the same
            # white as the inspector panel, which made the switch collapse into a
            # lone dot. Fluent 3 keeps the thumb light and lets the track carry state.
            track_bg = G.QColor(theme.token(m, "stroke-strong"))
            track_border = track_bg
            thumb_color = G.QColor(theme.token(m, "switch-thumb"))

        painter.setPen(G.QPen(track_border, 1.0))
        painter.setBrush(track_bg)
        painter.drawRoundedRect(track_rect, track_h / 2.0, track_h / 2.0)

        margin = (track_h - thumb_d) / 2.0
        tx = (track_rect.left() + track_w - margin - thumb_d) if checked else (track_rect.left() + margin)
        painter.setPen(C.Qt.NoPen)
        painter.setBrush(thumb_color)
        painter.drawEllipse(C.QRectF(tx, ty + margin, thumb_d, thumb_d))

        if self.text():
            text_color = G.QColor(
                theme.token(m, "text-primary" if enabled else "text-disabled")
            )
            painter.setPen(text_color)
            text_x = int(track_rect.right()) + 10
            text_rect = C.QRect(text_x, 0, self.width() - text_x, self.height())
            painter.drawText(text_rect, C.Qt.AlignLeft | C.Qt.AlignVCenter, self.text())
        painter.end()


class MetricCard(W.QFrame):
    """Compact single-line clickable status chip inside the top status strip."""

    clicked = C.Signal()

    def __init__(
        self,
        title: str,
        icon_name: str,
        *,
        accent_token: str = "text-secondary",
        tooltip: str = "",
        parent: W.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("status_chip")
        self.setCursor(C.Qt.PointingHandCursor)
        self.setFocusPolicy(C.Qt.StrongFocus)
        self.setFixedHeight(28)
        if tooltip:
            self.setToolTip(tooltip)
        self._title_text = title
        self._icon_name = icon_name
        self._accent_token = accent_token
        self._danger = False
        self.setAccessibleName(f"{title}：0")

        lay = W.QHBoxLayout(self)
        lay.setContentsMargins(8, 0, 8, 0)
        lay.setSpacing(5)

        self._icon_lbl = W.QLabel()
        self._icon_lbl.setFixedSize(14, 14)
        lay.addWidget(self._icon_lbl)

        self._title_lbl = W.QLabel(title)
        self._title_lbl.setObjectName("muted")
        lay.addWidget(self._title_lbl)

        self._value_lbl = W.QLabel("0")
        self._value_lbl.setObjectName("subtitle")
        lay.addWidget(self._value_lbl)

        self._sub_lbl = W.QLabel("")
        self._sub_lbl.setObjectName("tertiary")
        self._sub_lbl.setVisible(False)
        lay.addWidget(self._sub_lbl)

        self.refresh_icons()

    def set_value(
        self,
        value: str,
        *,
        danger: bool = False,
        sub_text: str = "",
    ) -> None:
        self._value_lbl.setText(value)
        self._sub_lbl.setText(f"({sub_text})" if sub_text else "")
        self._sub_lbl.setVisible(bool(sub_text))
        acc_text = f"{self._title_text}：{value}" + (f"（{sub_text}）" if sub_text else "")
        self.setAccessibleName(acc_text)
        if self._danger != danger:
            self._danger = danger
            self.setProperty("danger", "true" if danger else "false")
            self._value_lbl.setObjectName("alert" if danger else "subtitle")
            for w in (self, self._value_lbl):
                w.style().unpolish(w)
                w.style().polish(w)
            self.refresh_icons()

    def refresh_icons(self) -> None:
        name = "warning" if self._danger else self._icon_name
        color = "st-danger" if self._danger else self._accent_token
        self._icon_lbl.setPixmap(icons.pixmap(name, 14, color=color))

    def mouseReleaseEvent(self, event: G.QMouseEvent) -> None:
        if event.button() == C.Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: G.QKeyEvent) -> None:
        if event.key() in (C.Qt.Key_Return, C.Qt.Key_Enter, C.Qt.Key_Space):
            self.clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class MonitorBar(W.QFrame):
    """Single-line compact status strip (replaces the 4 large KPI cards, UX-08)."""

    card_clicked = C.Signal(str)

    def __init__(self, parent: W.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("status_strip")
        self.setFixedHeight(34)

        lay = W.QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 10, 0)
        lay.setSpacing(6)

        self._dot_lbl = W.QLabel("●")
        self._dot_lbl.setObjectName("teal")
        lay.addWidget(self._dot_lbl)

        self.card_active = MetricCard(
            "录制中",
            "record",
            accent_token="st-live-dot",
            tooltip="点击前往任务中心查看正在录制的任务",
        )
        self.card_pending = MetricCard(
            "待录/排队",
            "clock",
            accent_token="st-warning",
            tooltip="点击前往任务中心查看预约守候与排队下载任务",
        )
        self.card_error = MetricCard(
            "异常",
            "warning",
            accent_token="text-secondary",
            tooltip="点击查看异常任务或同步异常详情",
        )
        self.card_disk = MetricCard(
            "磁盘剩余",
            "folder_open",
            accent_token="text-secondary",
            tooltip="点击查看成片与存储占用",
        )

        chips = (
            ("active", self.card_active),
            ("pending", self.card_pending),
            ("error", self.card_error),
            ("disk", self.card_disk),
        )
        for idx, (key, chip) in enumerate(chips):
            chip.clicked.connect(lambda k=key: self.card_clicked.emit(k))
            lay.addWidget(chip)
            if idx < len(chips) - 1:
                sep = W.QLabel("·")
                sep.setObjectName("tertiary")
                lay.addWidget(sep)

        lay.addStretch(1)

        # Hidden summary label retained for accessibility & programmatic inspection.
        self._summary_lbl = W.QLabel("0 路录制中 · 0 场队列")
        self._summary_lbl.setVisible(False)
        lay.addWidget(self._summary_lbl)

        self.refresh_icons()

    def update_metrics(
        self,
        *,
        active: int,
        pending: int,
        pending_jobs: int | None = None,
        pending_sub: str = "",
        errors: int,
        disk_text: str,
    ) -> None:
        active_sub = "路" if active > 0 else ""
        if pending_sub:
            resolved_pending_sub = pending_sub
        elif pending_jobs is not None and pending_jobs > pending:
            resolved_pending_sub = f"{pending_jobs} 路"
        else:
            resolved_pending_sub = ""
        err_sub = "查看" if errors > 0 else ""

        self.card_active.set_value(str(active), danger=False, sub_text=active_sub)
        self.card_pending.set_value(str(pending), danger=False, sub_text=resolved_pending_sub)
        self.card_error.set_value(str(errors), danger=errors > 0, sub_text=err_sub)
        self.card_disk.set_value(disk_text, danger=False)

        pending_part = (
            f"{pending} 项待录（{resolved_pending_sub}）"
            if resolved_pending_sub
            else f"{pending} 项待录"
        )
        parts = [f"{active} 路录制中", pending_part]
        if errors > 0:
            parts.append(f"{errors} 异常")
        if disk_text and disk_text != "—":
            parts.append(f"磁盘 {disk_text}")
        self._summary_lbl.setText(" · ".join(parts))
        self._dot_lbl.setObjectName("alert" if errors > 0 else "teal")
        self._dot_lbl.style().unpolish(self._dot_lbl)
        self._dot_lbl.style().polish(self._dot_lbl)

    def refresh_icons(self) -> None:
        for chip in (self.card_active, self.card_pending, self.card_error, self.card_disk):
            chip.refresh_icons()


class InlineBanner(W.QFrame):
    """Actionable, dismissible top-level alert banner (error/warning/info/success)."""

    dismissed = C.Signal()

    def __init__(self, parent: W.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("inline_banner")
        self._severity = "info"
        self.setVisible(False)

        lay = W.QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 10, 8)
        lay.setSpacing(10)

        self._icon_lbl = W.QLabel()
        self._icon_lbl.setFixedSize(18, 18)
        lay.addWidget(self._icon_lbl, 0, C.Qt.AlignVCenter)

        text_col = W.QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        self._summary_lbl = W.QLabel("")
        self._summary_lbl.setObjectName("feedback_msg")
        self._summary_lbl.setTextFormat(C.Qt.PlainText)
        self._summary_lbl.setWordWrap(True)
        text_col.addWidget(self._summary_lbl)

        self._suggestion_lbl = W.QLabel("")
        self._suggestion_lbl.setObjectName("muted")
        self._suggestion_lbl.setTextFormat(C.Qt.PlainText)
        self._suggestion_lbl.setWordWrap(True)
        self._suggestion_lbl.setVisible(False)
        text_col.addWidget(self._suggestion_lbl)
        lay.addLayout(text_col, 1)

        self._actions_lay = W.QHBoxLayout()
        self._actions_lay.setContentsMargins(0, 0, 0, 0)
        self._actions_lay.setSpacing(6)
        lay.addLayout(self._actions_lay)

        self._close_btn = W.QPushButton()
        self._close_btn.setObjectName("icon_btn")
        self._close_btn.setFixedSize(26, 26)
        self._close_btn.setToolTip("关闭提示")
        self._close_btn.setAccessibleName("关闭提示")
        self._close_btn.setCursor(C.Qt.PointingHandCursor)
        self._close_btn.clicked.connect(self._on_dismiss)
        lay.addWidget(self._close_btn, 0, C.Qt.AlignVCenter)

    def _on_dismiss(self, _checked: bool = False) -> None:
        self.setVisible(False)
        self.dismissed.emit()

    def set_content(
        self,
        severity: str,
        summary: str,
        *,
        suggestion: str = "",
        tooltip: str = "",
        actions: Sequence[tuple[str, Callable[..., object]]] = (),
        dismissible: bool = True,
    ) -> None:
        sev = severity if severity in ("info", "warning", "error", "success") else "info"
        self._severity = sev
        self.setProperty("severity", sev)
        self._summary_lbl.setProperty("severity", sev)
        for w in (self, self._summary_lbl):
            w.style().unpolish(w)
            w.style().polish(w)

        self._summary_lbl.setText(summary)
        self._suggestion_lbl.setText(suggestion)
        self._suggestion_lbl.setVisible(bool(suggestion))
        self.setToolTip(tooltip)

        while self._actions_lay.count():
            item = self._actions_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        for text, cb in actions:
            btn = button(text, cb)
            self._actions_lay.addWidget(btn)

        self._close_btn.setVisible(dismissible)
        self.refresh_icons()
        self.setVisible(True)

    def clear_banner(self) -> None:
        self.setVisible(False)
        self._summary_lbl.setText("")
        self._suggestion_lbl.setText("")
        self.setToolTip("")

    def summary_text(self) -> str:
        return self._summary_lbl.text()

    def refresh_icons(self) -> None:
        icon_map = {
            "error": ("dismiss_circle", "st-danger"),
            "warning": ("warning", "st-warning"),
            "success": ("checkmark_circle", "st-success"),
            "info": ("info", "st-info"),
        }
        icon_name, color = icon_map.get(self._severity, ("info", "st-info"))
        self._icon_lbl.setPixmap(icons.pixmap(icon_name, 16, color=color))
        self._close_btn.setIcon(icons.icon("dismiss", 14, color="text-secondary"))


class FieldFeedbackLabel(W.QWidget):
    """Severity-graded inline form feedback widget (info/warning/error/success)."""

    def __init__(self, parent: W.QWidget | None = None) -> None:
        super().__init__(parent)
        self._severity = "info"
        lay = W.QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(6)

        self._icon_lbl = W.QLabel()
        self._icon_lbl.setFixedSize(16, 16)
        self._icon_lbl.setVisible(False)
        lay.addWidget(self._icon_lbl, 0, C.Qt.AlignTop)

        self._text_lbl = W.QLabel("")
        self._text_lbl.setObjectName("feedback_msg")
        self._text_lbl.setTextFormat(C.Qt.PlainText)
        self._text_lbl.setWordWrap(True)
        self._text_lbl.setTextInteractionFlags(C.Qt.TextSelectableByMouse)
        lay.addWidget(self._text_lbl, 1)

    def set_feedback(
        self,
        text: str,
        severity: str = "info",
        *,
        tooltip: str = "",
    ) -> None:
        sev = severity if severity in ("info", "warning", "error", "success") else "info"
        self._severity = sev
        self._text_lbl.setProperty("severity", sev)
        self._text_lbl.style().unpolish(self._text_lbl)
        self._text_lbl.style().polish(self._text_lbl)
        self._text_lbl.setText(text)
        self._text_lbl.setToolTip(tooltip)
        self.setToolTip(tooltip)
        if text:
            icon_map = {
                "error": ("dismiss_circle", "st-danger"),
                "warning": ("warning", "st-warning"),
                "success": ("checkmark_circle", "st-success"),
                "info": ("info", "st-info"),
            }
            icon_name, color = icon_map[sev]
            self._icon_lbl.setPixmap(icons.pixmap(icon_name, 15, color=color))
            self._icon_lbl.setVisible(True)
        else:
            self._icon_lbl.setVisible(False)

    def clear_feedback(self) -> None:
        self.set_feedback("", "info", tooltip="")

    def severity(self) -> str:
        return self._severity

    # QLabel-compatible accessors for existing tests/callers
    def text(self) -> str:
        return self._text_lbl.text()

    def setText(self, text: str) -> None:
        self.set_feedback(text, self._severity)


def set_field_invalid(widget: W.QWidget | None, invalid: bool) -> None:
    """Highlight or clear an invalid form input using the theme's [invalid=true] rule."""
    if widget is None:
        return
    widget.setProperty("invalid", "true" if invalid else "false")
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    if invalid:
        widget.setFocus()


class EmptyStateWidget(W.QWidget):
    """Centered empty state with 48px icon, title, description, and optional action."""

    action_triggered = C.Signal()

    def __init__(self, parent: W.QWidget | None = None) -> None:
        super().__init__(parent)
        self._icon_name = "calendar_search"
        lay = W.QVBoxLayout(self)
        lay.setAlignment(C.Qt.AlignCenter)
        lay.setContentsMargins(24, 32, 24, 32)
        lay.setSpacing(8)

        self._icon_lbl = W.QLabel()
        self._icon_lbl.setAlignment(C.Qt.AlignCenter)
        lay.addWidget(self._icon_lbl)

        self._title_lbl = W.QLabel("")
        self._title_lbl.setObjectName("empty_title")
        self._title_lbl.setAlignment(C.Qt.AlignCenter)
        lay.addWidget(self._title_lbl)

        self._desc_lbl = W.QLabel("")
        self._desc_lbl.setObjectName("empty_desc")
        self._desc_lbl.setAlignment(C.Qt.AlignCenter)
        self._desc_lbl.setWordWrap(True)
        lay.addWidget(self._desc_lbl)

        lay.addSpacing(6)
        self._btn = W.QPushButton()
        self._btn.setCursor(C.Qt.PointingHandCursor)
        self._btn.clicked.connect(self.action_triggered.emit)
        self._btn.setVisible(False)
        btn_row = W.QHBoxLayout()
        btn_row.setAlignment(C.Qt.AlignCenter)
        btn_row.addWidget(self._btn)
        lay.addLayout(btn_row)

    def configure(
        self,
        icon_name: str,
        title: str,
        description: str = "",
        action_text: str = "",
        action_enabled: bool = True,
        action_role: str = "",
    ) -> None:
        self._icon_name = icon_name
        self._title_lbl.setText(title)
        self._desc_lbl.setText(description)
        self._desc_lbl.setVisible(bool(description))
        self._btn.setObjectName(action_role)
        self._btn.setText(action_text)
        self._btn.setVisible(bool(action_text))
        self._btn.setEnabled(action_enabled)
        self._btn.style().unpolish(self._btn)
        self._btn.style().polish(self._btn)
        self.refresh_icons()

    def refresh_icons(self) -> None:
        self._icon_lbl.setPixmap(icons.pixmap(self._icon_name, 48, color="text-tertiary"))

    def text(self) -> str:
        t = self._title_lbl.text()
        d = self._desc_lbl.text()
        return f"{t}\n{d}" if d else t


class TaskCard(W.QFrame):
    """Inspector card for a single recording task (camera + badge + detail + alert)."""

    def __init__(
        self,
        cam_label: str,
        status_text: str,
        detail: str = "",
        alert: str = "",
        parent: W.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("task_card")
        lay = W.QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)

        head = W.QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        cam_lbl = W.QLabel(cam_label)
        cam_lbl.setObjectName("subtitle")
        cam_lbl.setTextFormat(C.Qt.PlainText)
        head.addWidget(cam_lbl)
        head.addStretch()
        pill = StatusPill(status_text)
        head.addWidget(pill)
        lay.addLayout(head)

        if detail:
            det_lbl = W.QLabel(detail)
            det_lbl.setObjectName("muted")
            det_lbl.setTextFormat(C.Qt.PlainText)
            det_lbl.setWordWrap(True)
            det_lbl.setTextInteractionFlags(C.Qt.TextSelectableByMouse)
            lay.addWidget(det_lbl)

        if alert:
            alert_box = W.QFrame()
            alert_box.setObjectName("metric_card")
            alert_box.setProperty("danger", "true")
            al = W.QHBoxLayout(alert_box)
            al.setContentsMargins(8, 6, 8, 6)
            al.setSpacing(6)
            ic = W.QLabel()
            ic.setPixmap(icons.pixmap("warning", 14, color="st-danger"))
            al.addWidget(ic, 0, C.Qt.AlignTop)
            al_txt = W.QLabel(alert)
            al_txt.setObjectName("alert")
            al_txt.setTextFormat(C.Qt.PlainText)
            al_txt.setWordWrap(True)
            al.addWidget(al_txt, 1)
            lay.addWidget(alert_box)


def _screen_max_dialog_height(parent: W.QWidget | None = None) -> int:
    screen = None
    if parent is not None:
        try:
            screen = parent.screen()
        except Exception:
            screen = None
    if screen is None:
        app = G.QGuiApplication.instance()
        if app is not None:
            screen = app.primaryScreen()
    if screen is not None:
        avail_h = int(screen.availableGeometry().height())
        if avail_h > 300:
            return min(MAX_DIALOG_HEIGHT, max(360, avail_h - 48))
    return MAX_DIALOG_HEIGHT


def build_dialog_chrome(
    dlg: W.QDialog,
    title_text: str,
    *,
    min_width: int = 520,
    min_height: int = 0,
    preset: str | None = None,
) -> tuple[W.QVBoxLayout, W.QHBoxLayout]:
    """Apply frameless Fluent 3 dialog skeleton with single compact titlebar & zero black corners."""
    dlg.setWindowTitle(title_text)
    max_h = _screen_max_dialog_height(dlg.parentWidget())
    if preset and preset in DIALOG_SIZE_PRESETS:
        pw, ph = DIALOG_SIZE_PRESETS[preset]
        target_w = max(min_width, pw)
        target_h = min(max_h, max(min_height, ph))
        dlg.setMinimumWidth(min(target_w, 640))
        dlg.setMinimumHeight(min(target_h, max_h))
        dlg.resize(target_w, target_h)
    else:
        dlg.setMinimumWidth(min_width)
        if min_height:
            dlg.setMinimumHeight(min(min_height, max_h))
    dlg.setMaximumHeight(max_h)

    outer = W.QVBoxLayout(dlg)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)

    # Single compact integrated titlebar (replaces OS caption cleanly without double headers).
    titlebar = chrome.DialogTitleBar(title_text, dlg)
    outer.addWidget(titlebar)
    dlg.titlebar = titlebar  # type: ignore[attr-defined]
    set_tb = getattr(dlg, "set_frameless_titlebar", None)
    if callable(set_tb):
        set_tb(titlebar)

    body_wrap = W.QWidget()
    body_lay = W.QVBoxLayout(body_wrap)
    body_lay.setContentsMargins(24, 14, 24, 16)
    body_lay.setSpacing(12)
    outer.addWidget(body_wrap, 1)

    footer = W.QFrame()
    footer.setObjectName("dialog_footer")
    footer.setFixedHeight(64)
    f_lay = W.QHBoxLayout(footer)
    f_lay.setContentsMargins(24, 12, 24, 12)
    f_lay.setSpacing(10)
    outer.addWidget(footer)

    return body_lay, f_lay


def build_message_dialog(
    parent: W.QWidget | None,
    title: str,
    text: str,
    *,
    severity: str = "info",
    confirm_text: str = "确定",
    cancel_text: str = "",
    danger: bool = False,
) -> W.QDialog:
    """Build a localized frameless Fluent 3 alert/confirm dialog (zero native QMessageBox)."""
    dlg = chrome.FramelessDialog(parent if isinstance(parent, W.QWidget) else None, resizable=False)
    dlg.setAttribute(C.Qt.WidgetAttribute.WA_DeleteOnClose, True)
    dlg.setObjectName("fluent_message_dialog")
    body_lay, footer_lay = build_dialog_chrome(dlg, title, min_width=420, min_height=0)

    row = W.QHBoxLayout()
    row.setSpacing(12)
    icon_map = {
        "error": ("dismiss_circle", "st-danger"),
        "warning": ("warning", "st-warning"),
        "question": ("question_circle", "st-info"),
        "info": ("info", "st-info"),
    }
    icon_name, color = icon_map.get(severity, ("info", "st-info"))
    icon_lbl = W.QLabel()
    icon_lbl.setFixedSize(24, 24)
    icon_lbl.setPixmap(icons.pixmap(icon_name, 22, color=color))
    row.addWidget(icon_lbl, 0, C.Qt.AlignTop)

    msg_lbl = label(text, "", wrap=True)
    msg_lbl.setObjectName("fluent_message_text")
    row.addWidget(msg_lbl, 1)
    body_lay.addLayout(row)

    footer_lay.addStretch()
    cancel_btn: W.QPushButton | None = None
    if cancel_text:
        cancel_btn = button(cancel_text, dlg.reject)
        cancel_btn.setObjectName("fluent_cancel_btn")
        footer_lay.addWidget(cancel_btn)
    ok_role = "danger" if danger else "primary"
    ok_btn = button(confirm_text, dlg.accept, ok_role)
    ok_btn.setObjectName(ok_role)
    if danger and cancel_btn is not None:
        cancel_btn.setDefault(True)
    else:
        ok_btn.setDefault(True)
    footer_lay.addWidget(ok_btn)

    dlg.message_lbl = msg_lbl  # type: ignore[attr-defined]
    dlg.ok_btn = ok_btn  # type: ignore[attr-defined]
    dlg.cancel_btn = cancel_btn  # type: ignore[attr-defined]
    return dlg


def build_input_dialog(
    parent: W.QWidget | None,
    title: str,
    prompt: str,
    *,
    initial_text: str = "",
    placeholder: str = "",
    confirm_text: str = "保存",
    cancel_text: str = "取消",
) -> W.QDialog:
    """Build a localized frameless Fluent 3 single-line text input dialog (zero native QInputDialog)."""
    dlg = chrome.FramelessDialog(parent if isinstance(parent, W.QWidget) else None, resizable=False)
    dlg.setAttribute(C.Qt.WidgetAttribute.WA_DeleteOnClose, True)
    dlg.setObjectName("fluent_input_dialog")
    body_lay, footer_lay = build_dialog_chrome(dlg, title, min_width=440, min_height=0)

    body_lay.addWidget(label(prompt, "muted", wrap=True))
    text_edit = W.QLineEdit(initial_text)
    text_edit.setObjectName("fluent_input_edit")
    if placeholder:
        text_edit.setPlaceholderText(placeholder)
    body_lay.addWidget(text_edit)

    footer_lay.addStretch()
    cancel_btn = button(cancel_text, dlg.reject)
    footer_lay.addWidget(cancel_btn)
    ok_btn = button(confirm_text, dlg.accept, "primary")
    ok_btn.setDefault(True)
    text_edit.returnPressed.connect(dlg.accept)
    footer_lay.addWidget(ok_btn)

    dlg.text_edit = text_edit  # type: ignore[attr-defined]
    dlg.ok_btn = ok_btn  # type: ignore[attr-defined]
    dlg.cancel_btn = cancel_btn  # type: ignore[attr-defined]
    return dlg


def build_close_confirm_dialog(parent: W.QWidget | None) -> W.QDialog:
    """Build frameless close-window action prompt (Minimize to tray vs Quit + Remember)."""
    dlg = chrome.FramelessDialog(parent if isinstance(parent, W.QWidget) else None, resizable=False)
    dlg.setAttribute(C.Qt.WidgetAttribute.WA_DeleteOnClose, True)
    dlg.setObjectName("close_confirm_dialog")
    body_lay, footer_lay = build_dialog_chrome(dlg, "关闭主窗口", min_width=440, min_height=0)

    row = W.QHBoxLayout()
    row.setSpacing(12)
    icon_lbl = W.QLabel()
    icon_lbl.setFixedSize(24, 24)
    icon_lbl.setPixmap(icons.pixmap("question_circle", 22, color="st-info"))
    row.addWidget(icon_lbl, 0, C.Qt.AlignTop)

    col = W.QVBoxLayout()
    col.setSpacing(6)
    col.addWidget(
        label(
            "点击关闭按钮时，希望软件最小化到右下角系统托盘继续后台待录，还是彻底退出？",
            "",
            wrap=True,
        )
    )
    remember_chk = W.QCheckBox("记住我的选择（后续可在「设置 → 常规」修改）")
    remember_chk.setObjectName("close_remember_chk")
    col.addWidget(remember_chk)
    row.addLayout(col, 1)
    body_lay.addLayout(row)

    dlg.chosen_action = "cancel"  # type: ignore[attr-defined]
    dlg.remember_choice = False  # type: ignore[attr-defined]

    def _choose(act: str) -> None:
        dlg.chosen_action = act  # type: ignore[attr-defined]
        dlg.remember_choice = bool(remember_chk.isChecked())  # type: ignore[attr-defined]
        dlg.accept()

    footer_lay.addStretch()
    cancel_btn = button("取消", dlg.reject)
    quit_btn = button("彻底退出", lambda _c=False: _choose("quit"), "subtle_danger")
    tray_btn = button("最小化到托盘", lambda _c=False: _choose("tray"), "primary")
    tray_btn.setDefault(True)
    footer_lay.addWidget(cancel_btn)
    footer_lay.addWidget(quit_btn)
    footer_lay.addWidget(tray_btn)

    dlg.remember_chk = remember_chk  # type: ignore[attr-defined]
    dlg.tray_btn = tray_btn  # type: ignore[attr-defined]
    dlg.quit_btn = quit_btn  # type: ignore[attr-defined]
    dlg.cancel_btn = cancel_btn  # type: ignore[attr-defined]
    return dlg


def password_field_row(
    edit: W.QLineEdit,
    *,
    accessible_label: str = "显示或隐藏输入",
) -> tuple[W.QWidget, W.QToolButton]:
    """Wrap a masked QLineEdit with a keyboard-focusable >= 28x28 visibility toggle."""
    wrap = W.QWidget()
    lay = W.QHBoxLayout(wrap)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(6)
    lay.addWidget(edit, 1)

    toggle_btn = W.QToolButton()
    toggle_btn.setObjectName("icon_btn")
    toggle_btn.setFixedSize(30, 30)
    toggle_btn.setIcon(icons.icon("eye", 16, color="text-tertiary"))
    toggle_btn.setIconSize(C.QSize(16, 16))
    toggle_btn.setToolTip("显示 / 隐藏输入")
    toggle_btn.setAccessibleName(accessible_label)
    toggle_btn.setFocusPolicy(C.Qt.StrongFocus)
    toggle_btn.setCursor(C.Qt.PointingHandCursor)

    def _toggle(_checked: bool = False) -> None:
        if edit.echoMode() == W.QLineEdit.Password:
            edit.setEchoMode(W.QLineEdit.Normal)
            toggle_btn.setIcon(icons.icon("eye_off", 16, color="text-secondary"))
        else:
            edit.setEchoMode(W.QLineEdit.Password)
            toggle_btn.setIcon(icons.icon("eye", 16, color="text-tertiary"))

    toggle_btn.clicked.connect(_toggle)
    lay.addWidget(toggle_btn)
    return wrap, toggle_btn


def add_password_toggle(edit: W.QLineEdit) -> None:
    """Add trailing eye/eye_off toggle button to a masked QLineEdit."""
    action = edit.addAction(
        icons.icon("eye", 16, color="text-tertiary"),
        W.QLineEdit.TrailingPosition,
    )
    action.setToolTip("显示 / 隐藏输入")

    def toggle() -> None:
        if edit.echoMode() == W.QLineEdit.Password:
            edit.setEchoMode(W.QLineEdit.Normal)
            action.setIcon(icons.icon("eye_off", 16, color="text-secondary"))
        else:
            edit.setEchoMode(W.QLineEdit.Password)
            action.setIcon(icons.icon("eye", 16, color="text-tertiary"))

    action.triggered.connect(toggle)


class ElidedLabel(W.QLabel):
    """Single-line label that elides dynamically against polished font metrics and actual width."""

    def __init__(
        self,
        role: str = "subtitle",
        *,
        elide_mode: C.Qt.TextElideMode = C.Qt.ElideMiddle,
        parent: W.QWidget | None = None,
    ) -> None:
        super().__init__("", parent)
        self.setObjectName(role)
        self.setTextFormat(C.Qt.PlainText)
        self.setWordWrap(False)
        self.setMinimumWidth(0)
        self.setSizePolicy(W.QSizePolicy.Expanding, W.QSizePolicy.Preferred)
        self._elide_mode = elide_mode
        self._prefix = ""
        self._body = ""

    def set_elided_text(
        self,
        body: str,
        *,
        prefix: str = "",
        tooltip: str | None = None,
    ) -> None:
        self._prefix = str(prefix)
        self._body = str(body)
        self.setToolTip(self._body if tooltip is None else str(tooltip))
        self._update_elided()

    def minimumSizeHint(self) -> C.QSize:
        hint = super().minimumSizeHint()
        return C.QSize(0, hint.height())

    def sizeHint(self) -> C.QSize:
        hint = super().sizeHint()
        return C.QSize(min(hint.width(), 240), hint.height())

    def _update_elided(self) -> None:
        self.ensurePolished()
        avail = int(self.contentsRect().width())
        if avail <= 0:
            avail = int(self.width()) - self.contentsMargins().left() - self.contentsMargins().right()
        full = f"{self._prefix}{self._body}"
        if avail <= 0:
            if self.text() != full:
                super().setText(full)
            return
        fm = self.fontMetrics()
        budget = max(20, avail - 4)
        if fm.horizontalAdvance(full) <= budget:
            rendered = full
        elif self._prefix:
            prefix_w = fm.horizontalAdvance(self._prefix)
            body_budget = budget - prefix_w
            if body_budget >= 48:
                elided_body = fm.elidedText(self._body, self._elide_mode, body_budget)
                rendered = f"{self._prefix}{elided_body}"
                if fm.horizontalAdvance(rendered) > budget:
                    rendered = fm.elidedText(full, self._elide_mode, budget)
            else:
                rendered = fm.elidedText(full, self._elide_mode, budget)
        else:
            rendered = fm.elidedText(full, self._elide_mode, budget)
        if self.text() != rendered:
            super().setText(rendered)

    def showEvent(self, event: G.QShowEvent) -> None:
        super().showEvent(event)
        self._update_elided()

    def resizeEvent(self, event: G.QResizeEvent) -> None:
        super().resizeEvent(event)
        self._update_elided()

    def changeEvent(self, event: C.QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (
            C.QEvent.Type.StyleChange,
            C.QEvent.Type.FontChange,
            C.QEvent.Type.Polish,
        ):
            self._update_elided()


def label(text: str = "", role: str = "muted", wrap: bool = False) -> W.QLabel:
    w = W.QLabel(text)
    w.setObjectName(role)
    w.setTextFormat(C.Qt.PlainText)
    w.setWordWrap(wrap)
    if wrap:
        w.setTextInteractionFlags(C.Qt.TextSelectableByMouse)
    return w


def spinbox(
    minimum: int,
    maximum: int,
    value: int,
    *,
    suffix: str = "",
    object_name: str = "",
) -> W.QSpinBox:
    """Create a QSpinBox whose text inset aligns pixel-for-pixel with QComboBox."""
    sp = W.QSpinBox()
    if object_name:
        sp.setObjectName(object_name)
    sp.setRange(minimum, maximum)
    sp.setValue(max(minimum, min(maximum, int(value))))
    if suffix:
        sp.setSuffix(suffix)
    le = sp.lineEdit()
    if le is not None:
        le.setTextMargins(11, 0, 0, 0)
    return sp


def button(text: str, fn, role: str = "") -> W.QPushButton:
    b = W.QPushButton(text)
    b.setObjectName(role)
    b.setAutoDefault(False)
    b.setDefault(False)
    b.clicked.connect(fn)
    b.setCursor(C.Qt.PointingHandCursor)
    return b

