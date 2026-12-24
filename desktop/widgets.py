"""Lightweight Fluent 3 widgets and table delegates."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from . import icons, theme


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
        ("待确认",),
        StatusSpec("warning", "question_circle", False, "st-warning", "st-warning-tint"),
    ),
    (
        ("疑似出演",),
        StatusSpec("warning", "person_question", False, "st-warning", "st-warning-tint"),
    ),
    (
        ("等待回放", "等待补全", "等待补录"),
        StatusSpec("warning", "clock", False, "st-warning", "st-warning-tint"),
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
        ("已预约", "待开播"),
        StatusSpec("info", "calendar", False, "st-info", "st-info-tint"),
    ),
    (
        ("已取消", "已结束"),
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

    painter.setPen(C.Qt.NoPen)
    painter.setBrush(bg)
    painter.drawRoundedRect(pill_rect, pill_h / 2.0, pill_h / 2.0)

    cx = x + pad_x
    cy = y + pill_h / 2.0
    if spec.dot:
        dot_color = G.QColor(theme.token(m, spec.dot_token or spec.fg_token))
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
    *,
    draw_left_bar: bool = False,
) -> None:
    m = theme.current_mode()
    selected = bool(option.state & W.QStyle.State_Selected)
    hovered = bool(option.state & W.QStyle.State_MouseOver)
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
    # 3px left brand indicator bar for selected row
    if selected and draw_left_bar:
        bar_rect = C.QRect(option.rect.left(), option.rect.top() + 4, 3, option.rect.height() - 8)
        painter.setPen(C.Qt.NoPen)
        painter.setBrush(G.QColor(theme.token(m, "brand")))
        painter.drawRoundedRect(bar_rect, 1.5, 1.5)
    painter.restore()


class TimeOrReadDelegate(W.QStyledItemDelegate):
    """Column 0: monospace local/JST time (or read/unread badge on Notices tab)."""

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
            w = max(92, fm.horizontalAdvance(text) + 40)
            return C.QSize(w, 56)
        sub = str(index.data(C.Qt.UserRole + 2) or "")
        mono = G.QFont("Cascadia Mono")
        mono.setStyleHint(G.QFont.Monospace)
        mono.setPixelSize(13)
        main_w = G.QFontMetrics(mono).horizontalAdvance(text)
        sub_w = 0
        if sub:
            mono.setPixelSize(11)
            sub_w = G.QFontMetrics(mono).horizontalAdvance(sub)
        w = max(140, max(main_w, sub_w) + 36)
        return C.QSize(w, 56)

    def paint(
        self,
        painter: G.QPainter,
        option: W.QStyleOptionViewItem,
        index: C.QModelIndex,
    ) -> None:
        _paint_row_bg(painter, option, draw_left_bar=True)
        text = str(index.data(C.Qt.DisplayRole) or "")
        if text in ("未读", "已读"):
            inner = option.rect.adjusted(10, 0, -6, 0)
            paint_status_pill(painter, inner, text, height=22, align_left=True)
            return
        m = theme.current_mode()
        sub = str(index.data(C.Qt.UserRole + 2) or "")
        painter.save()
        rect = option.rect.adjusted(14, 6, -6, -6)
        mono = G.QFont("Cascadia Mono")
        mono.setStyleHint(G.QFont.Monospace)
        mono.setPixelSize(13)
        painter.setFont(mono)
        painter.setPen(G.QColor(theme.token(m, "text-primary")))
        if sub:
            top_r = C.QRect(rect.left(), rect.top() + 2, rect.width(), rect.height() // 2)
            bot_r = C.QRect(rect.left(), rect.top() + rect.height() // 2 + 2, rect.width(), rect.height() // 2)
            painter.drawText(top_r, C.Qt.AlignLeft | C.Qt.AlignVCenter, text)
            mono.setPixelSize(11)
            painter.setFont(mono)
            painter.setPen(G.QColor(theme.token(m, "text-tertiary")))
            painter.drawText(bot_r, C.Qt.AlignLeft | C.Qt.AlignVCenter, sub)
        else:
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
        _paint_row_bg(painter, option, draw_left_bar=False)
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
    """Column 2: semantic status pill badge (or action link on Notices tab).

    Strictly read-only over item.text() to preserve test contracts.
    """

    def paint(
        self,
        painter: G.QPainter,
        option: W.QStyleOptionViewItem,
        index: C.QModelIndex,
    ) -> None:
        _paint_row_bg(painter, option, draw_left_bar=False)
        text = str(index.data(C.Qt.DisplayRole) or "")
        inner = option.rect.adjusted(6, 0, -8, 0)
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
        paint_status_pill(painter, inner, text, height=22, align_left=True)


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
        return C.QSize(40 + (10 + tw if tw else 0) + 4, 28)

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
        track_rect = C.QRectF(0.5, ty, track_w, track_h)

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
        tx = (track_w - margin - thumb_d + 0.5) if checked else (margin + 0.5)
        painter.setPen(C.Qt.NoPen)
        painter.setBrush(thumb_color)
        painter.drawEllipse(C.QRectF(tx, ty + margin, thumb_d, thumb_d))

        if self.text():
            text_color = G.QColor(
                theme.token(m, "text-primary" if enabled else "text-disabled")
            )
            painter.setPen(text_color)
            text_rect = C.QRect(track_w + 10, 0, self.width() - track_w - 10, self.height())
            painter.drawText(text_rect, C.Qt.AlignLeft | C.Qt.AlignVCenter, self.text())
        painter.end()


class MetricCard(W.QFrame):
    """Clickable KPI card for the top monitor bar."""

    clicked = C.Signal()

    def __init__(
        self,
        title: str,
        icon_name: str,
        *,
        accent_token: str = "text-secondary",
        parent: W.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("metric_card")
        self.setCursor(C.Qt.PointingHandCursor)
        self._icon_name = icon_name
        self._accent_token = accent_token
        self._danger = False

        lay = W.QHBoxLayout(self)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(10)

        text_col = W.QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        top_row = W.QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)
        self._icon_lbl = W.QLabel()
        self._icon_lbl.setFixedSize(16, 16)
        top_row.addWidget(self._icon_lbl)
        self._title_lbl = W.QLabel(title)
        self._title_lbl.setObjectName("metric_label")
        top_row.addWidget(self._title_lbl)
        top_row.addStretch()
        text_col.addLayout(top_row)

        self._value_lbl = W.QLabel("0")
        self._value_lbl.setObjectName("metric_value")
        text_col.addWidget(self._value_lbl)
        lay.addLayout(text_col, 1)

        self.refresh_icons()

    def set_value(self, value: str, *, danger: bool = False) -> None:
        self._value_lbl.setText(value)
        if self._danger != danger:
            self._danger = danger
            self.setProperty("danger", "true" if danger else "false")
            self._value_lbl.setProperty("danger", "true" if danger else "false")
            for w in (self, self._value_lbl):
                w.style().unpolish(w)
                w.style().polish(w)
            self.refresh_icons()

    def refresh_icons(self) -> None:
        name = "warning" if self._danger else self._icon_name
        color = "st-danger" if self._danger else self._accent_token
        self._icon_lbl.setPixmap(icons.pixmap(name, 16, color=color))

    def mouseReleaseEvent(self, event: G.QMouseEvent) -> None:
        if event.button() == C.Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class MonitorBar(W.QFrame):
    """Collapsible monitoring KPI strip (64px expanded / 28px collapsed)."""

    card_clicked = C.Signal(str)

    def __init__(self, parent: W.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("monitor_bar")
        self._collapsed = False

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Expanded row
        self._expanded_wrap = W.QWidget()
        exp_lay = W.QHBoxLayout(self._expanded_wrap)
        exp_lay.setContentsMargins(0, 6, 0, 6)
        exp_lay.setSpacing(12)

        self.card_active = MetricCard("录制中", "record", accent_token="st-live-dot")
        self.card_pending = MetricCard("已预约", "clock", accent_token="st-warning")
        self.card_error = MetricCard("异常", "warning", accent_token="text-secondary")
        self.card_disk = MetricCard("磁盘剩余", "folder_open", accent_token="text-secondary")

        for key, card in (
            ("active", self.card_active),
            ("pending", self.card_pending),
            ("error", self.card_error),
            ("disk", self.card_disk),
        ):
            card.clicked.connect(lambda k=key: self.card_clicked.emit(k))
            exp_lay.addWidget(card, 1)

        self._collapse_btn = W.QPushButton()
        self._collapse_btn.setObjectName("icon_btn")
        self._collapse_btn.setFixedSize(26, 26)
        self._collapse_btn.setToolTip("折叠监控条")
        self._collapse_btn.setCursor(C.Qt.PointingHandCursor)
        self._collapse_btn.clicked.connect(lambda: self.set_collapsed(True))
        exp_lay.addWidget(self._collapse_btn, 0, C.Qt.AlignTop)
        outer.addWidget(self._expanded_wrap)

        # Collapsed single-line bar (28px)
        self._collapsed_wrap = W.QWidget()
        self._collapsed_wrap.setFixedHeight(28)
        col_lay = W.QHBoxLayout(self._collapsed_wrap)
        col_lay.setContentsMargins(4, 0, 0, 0)
        col_lay.setSpacing(8)
        self._dot_lbl = W.QLabel("●")
        self._dot_lbl.setObjectName("teal")
        col_lay.addWidget(self._dot_lbl)
        self._summary_lbl = W.QLabel("0 路录制中 · 0 已预约")
        self._summary_lbl.setObjectName("muted")
        col_lay.addWidget(self._summary_lbl, 1)
        self._expand_btn = W.QPushButton()
        self._expand_btn.setObjectName("icon_btn")
        self._expand_btn.setFixedSize(24, 24)
        self._expand_btn.setToolTip("展开监控条")
        self._expand_btn.setCursor(C.Qt.PointingHandCursor)
        self._expand_btn.clicked.connect(lambda: self.set_collapsed(False))
        col_lay.addWidget(self._expand_btn)
        self._collapsed_wrap.setVisible(False)
        outer.addWidget(self._collapsed_wrap)

        self.refresh_icons()

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = collapsed
        self._expanded_wrap.setVisible(not collapsed)
        self._collapsed_wrap.setVisible(collapsed)

    def update_metrics(
        self,
        *,
        active: int,
        pending: int,
        errors: int,
        disk_text: str,
    ) -> None:
        self.card_active.set_value(str(active), danger=False)
        self.card_pending.set_value(str(pending), danger=False)
        self.card_error.set_value(str(errors), danger=errors > 0)
        self.card_disk.set_value(disk_text, danger=False)
        parts = [f"{active} 路录制中", f"{pending} 已预约"]
        if errors > 0:
            parts.append(f"{errors} 异常")
        if disk_text and disk_text != "—":
            parts.append(f"磁盘 {disk_text}")
        self._summary_lbl.setText(" · ".join(parts))
        self._dot_lbl.setObjectName("alert" if errors > 0 else "teal")
        self._dot_lbl.style().unpolish(self._dot_lbl)
        self._dot_lbl.style().polish(self._dot_lbl)

    def refresh_icons(self) -> None:
        for card in (self.card_active, self.card_pending, self.card_error, self.card_disk):
            card.refresh_icons()
        self._collapse_btn.setIcon(icons.icon("chevron_up", 14, color="text-tertiary"))
        self._expand_btn.setIcon(icons.icon("chevron_down", 14, color="text-tertiary"))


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
    ) -> None:
        self._icon_name = icon_name
        self._title_lbl.setText(title)
        self._desc_lbl.setText(description)
        self._desc_lbl.setVisible(bool(description))
        self._btn.setText(action_text)
        self._btn.setVisible(bool(action_text))
        self._btn.setEnabled(action_enabled)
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


def apply_dialog_shadow(dialog: W.QDialog) -> None:
    """Attach subtle Fluent drop shadow when supported (no-op if offscreen)."""
    try:
        effect = W.QGraphicsDropShadowEffect(dialog)
        effect.setBlurRadius(24)
        effect.setOffset(0, 8)
        effect.setColor(G.QColor(0, 0, 0, 46))
        dialog.setGraphicsEffect(effect)
    except Exception:
        pass


def build_dialog_chrome(
    dlg: W.QDialog,
    title_text: str,
    *,
    min_width: int = 520,
    min_height: int = 0,
) -> tuple[W.QVBoxLayout, W.QHBoxLayout]:
    """Apply Fluent 3 dialog skeleton: 56px header + body + 64px footer."""
    dlg.setWindowTitle(title_text)
    dlg.setMinimumWidth(min_width)
    if min_height:
        dlg.setMinimumHeight(min_height)
    apply_dialog_shadow(dlg)

    outer = W.QVBoxLayout(dlg)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)

    header = W.QFrame()
    header.setObjectName("dialog_header")
    header.setFixedHeight(56)
    h_lay = W.QHBoxLayout(header)
    h_lay.setContentsMargins(24, 0, 16, 0)
    h_lay.setSpacing(8)
    title_lbl = W.QLabel(title_text)
    title_lbl.setObjectName("headline")
    title_lbl.setTextFormat(C.Qt.PlainText)
    h_lay.addWidget(title_lbl, 1)
    close_btn = W.QPushButton()
    close_btn.setObjectName("icon_btn")
    close_btn.setFixedSize(30, 30)
    close_btn.setIcon(icons.icon("dismiss", 16, color="text-secondary"))
    close_btn.setToolTip("关闭")
    close_btn.setCursor(C.Qt.PointingHandCursor)
    close_btn.setAutoDefault(False)
    close_btn.setDefault(False)
    close_btn.clicked.connect(dlg.reject)
    h_lay.addWidget(close_btn)
    outer.addWidget(header)

    body_wrap = W.QWidget()
    body_lay = W.QVBoxLayout(body_wrap)
    body_lay.setContentsMargins(24, 18, 24, 18)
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


def label(text: str = "", role: str = "muted", wrap: bool = False) -> W.QLabel:
    w = W.QLabel(text)
    w.setObjectName(role)
    w.setTextFormat(C.Qt.PlainText)
    w.setWordWrap(wrap)
    if wrap:
        w.setTextInteractionFlags(C.Qt.TextSelectableByMouse)
    return w


def button(text: str, fn, role: str = "") -> W.QPushButton:
    b = W.QPushButton(text)
    b.setObjectName(role)
    b.setAutoDefault(False)
    b.setDefault(False)
    b.clicked.connect(fn)
    b.setCursor(C.Qt.PointingHandCursor)
    return b

