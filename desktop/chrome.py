"""Native-grade frameless DWM chrome for main window and dialogs (Win10/11 + offscreen fallback)."""

from __future__ import annotations

import sys

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from . import icons, theme, windows

_INTERACTIVE_TYPES = (
    W.QAbstractButton,
    W.QLineEdit,
    W.QComboBox,
    W.QCheckBox,
    W.QAbstractSpinBox,
    W.QTabBar,
    W.QSlider,
)


def is_win32_gui() -> bool:
    """Return True when running on a live Windows desktop (never offscreen)."""
    if sys.platform != "win32":
        return False
    app = G.QGuiApplication.instance()
    if app is not None and app.platformName().lower() == "offscreen":
        return False
    return True


def _is_interactive_descendant(root: W.QWidget, child: W.QWidget | None) -> bool:
    cur = child
    while cur is not None and cur is not root:
        if isinstance(cur, _INTERACTIVE_TYPES):
            return True
        cur = cur.parentWidget()
    return False


class _CaptionCloseButton(W.QPushButton):
    """Caption close button that swaps its X icon to crisp white on red hover/press."""

    def __init__(self, parent: W.QWidget | None = None) -> None:
        super().__init__(parent)
        self._hovered = False
        self._mode: str | None = None
        self.setObjectName("window_close_btn")
        self.setFixedSize(36, 30)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setFocusPolicy(C.Qt.NoFocus)
        self.setToolTip("关闭")
        self.setAccessibleName("关闭")
        self.setCursor(C.Qt.PointingHandCursor)
        self.refresh_icon()

    def refresh_icon(self, mode: str | None = None) -> None:
        if mode is not None:
            self._mode = mode
        m = theme.resolve_mode(self._mode or theme.current_mode())
        color = "#FFFFFF" if (self._hovered or self.isDown()) else "text-secondary"
        self.setIcon(icons.icon("dismiss", 14, color=color, mode=m))

    def enterEvent(self, event: G.QEnterEvent) -> None:
        self._hovered = True
        self.refresh_icon()
        super().enterEvent(event)

    def leaveEvent(self, event: C.QEvent) -> None:
        self._hovered = False
        self.refresh_icon()
        super().leaveEvent(event)

    def mousePressEvent(self, event: G.QMouseEvent) -> None:
        super().mousePressEvent(event)
        self.refresh_icon()

    def mouseReleaseEvent(self, event: G.QMouseEvent) -> None:
        super().mouseReleaseEvent(event)
        self.refresh_icon()


class WindowControlsBar(W.QWidget):
    """Compact Win11-style Minimize / Maximize-Restore / Close caption controls."""

    def __init__(
        self,
        window: W.QWidget,
        *,
        minimizable: bool = True,
        maximizable: bool = True,
        parent: W.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._win = window
        self._maximized = False
        self.setObjectName("window_controls")
        lay = W.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)

        self.min_btn: W.QPushButton | None = None
        if minimizable:
            min_btn = W.QPushButton()
            min_btn.setObjectName("window_ctrl_btn")
            min_btn.setFixedSize(36, 30)
            min_btn.setAutoDefault(False)
            min_btn.setDefault(False)
            min_btn.setFocusPolicy(C.Qt.NoFocus)
            min_btn.setToolTip("最小化")
            min_btn.setAccessibleName("最小化")
            min_btn.setCursor(C.Qt.PointingHandCursor)
            min_btn.clicked.connect(window.showMinimized)
            lay.addWidget(min_btn)
            self.min_btn = min_btn

        self.max_btn: W.QPushButton | None = None
        if maximizable:
            max_btn = W.QPushButton()
            max_btn.setObjectName("window_ctrl_btn")
            max_btn.setFixedSize(36, 30)
            max_btn.setAutoDefault(False)
            max_btn.setDefault(False)
            max_btn.setFocusPolicy(C.Qt.NoFocus)
            max_btn.setToolTip("最大化")
            max_btn.setAccessibleName("最大化")
            max_btn.setCursor(C.Qt.PointingHandCursor)
            max_btn.clicked.connect(self._toggle_maximize)
            lay.addWidget(max_btn)
            self.max_btn = max_btn

        self.close_btn = _CaptionCloseButton(self)
        self.close_btn.clicked.connect(window.close)
        lay.addWidget(self.close_btn)

        self.refresh_icons()

    def _toggle_maximize(self, _checked: bool = False) -> None:
        if self._win.isMaximized():
            self._win.showNormal()
        else:
            self._win.showMaximized()
        self.sync_maximized(self._win.isMaximized())

    def sync_maximized(self, maximized: bool) -> None:
        self._maximized = bool(maximized)
        if self.max_btn is not None:
            self.max_btn.setToolTip("还原" if self._maximized else "最大化")
            self.max_btn.setAccessibleName("还原" if self._maximized else "最大化")
        self.refresh_icons()

    def set_max_hover(self, hovered: bool) -> None:
        if self.max_btn is None:
            return
        cur = self.max_btn.property("nc_hover") == "true"
        if cur != hovered:
            self.max_btn.setProperty("nc_hover", "true" if hovered else "false")
            self.max_btn.style().unpolish(self.max_btn)
            self.max_btn.style().polish(self.max_btn)

    def refresh_icons(self, mode: str | None = None) -> None:
        m = theme.resolve_mode(mode or theme.current_mode())
        if self.min_btn is not None:
            self.min_btn.setIcon(icons.icon("window_minimize", 14, color="text-secondary", mode=m))
        if self.max_btn is not None:
            icon_name = "window_restore" if self._maximized else "window_maximize"
            self.max_btn.setIcon(icons.icon(icon_name, 14, color="text-secondary", mode=m))
        self.close_btn.refresh_icon(m)


class DialogTitleBar(W.QFrame):
    """Single compact 36px integrated title bar for frameless dialogs (replaces OS caption)."""

    def __init__(self, title: str, dialog: W.QDialog, parent: W.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("window_titlebar")
        self.setFixedHeight(36)

        lay = W.QHBoxLayout(self)
        lay.setContentsMargins(16, 0, 4, 0)
        lay.setSpacing(8)

        self.title_lbl = W.QLabel(title)
        self.title_lbl.setObjectName("window_title_lbl")
        self.title_lbl.setTextFormat(C.Qt.PlainText)
        lay.addWidget(self.title_lbl, 1)

        self.close_btn = _CaptionCloseButton(self)
        self.close_btn.clicked.connect(dialog.reject)
        lay.addWidget(self.close_btn)

        self.refresh_icons()

    def set_title(self, title: str) -> None:
        self.title_lbl.setText(title)

    def refresh_icons(self, mode: str | None = None) -> None:
        m = theme.resolve_mode(mode or theme.current_mode())
        self.close_btn.refresh_icon(m)


class _FramelessChromeMixin:
    """Shared Win32 DWM frameless + offscreen/non-Windows drag behavior."""

    def _init_frameless_state(
        self,
        *,
        resizable: bool = True,
        minimizable: bool = True,
        maximizable: bool = True,
    ) -> None:
        self._frameless_resizable = bool(resizable)
        self._frameless_minimizable = bool(minimizable)
        self._frameless_maximizable = bool(maximizable)
        self._frameless_titlebar: W.QWidget | None = None
        self._frameless_controls: WindowControlsBar | None = None
        self._drag_origin: C.QPoint | None = None
        self._nc_max_pressed = False
        self._dwm_applied = False
        self._last_normal_geometry: C.QRect | None = None
        # Always set FramelessWindowHint before native HWND creation so Qt's QWindowsWindow
        # initializes with zero frameMargins (prevents +15/+37 first-frame inflation & restore drift).
        self.setWindowFlag(C.Qt.WindowType.FramelessWindowHint, True)  # type: ignore[attr-defined]

    def frameless_chrome_options(self) -> dict[str, bool]:
        return {
            "frameless": True,
            "resizable": self._frameless_resizable,
            "minimizable": self._frameless_minimizable,
            "maximizable": self._frameless_maximizable,
            "force_frame_change": not self._dwm_applied,
        }

    def mark_dwm_applied(self) -> None:
        self._dwm_applied = True

    def refresh_chrome_theme(self, mode: str | None = None) -> None:
        if self._frameless_controls is not None:
            self._frameless_controls.refresh_icons(mode)
        if isinstance(self._frameless_titlebar, DialogTitleBar):
            self._frameless_titlebar.refresh_icons(mode)

    def set_frameless_titlebar(
        self,
        titlebar: W.QWidget,
        *,
        controls: WindowControlsBar | None = None,
    ) -> None:
        self._frameless_titlebar = titlebar
        self._frameless_controls = controls

    def _local_point_from_win32_screen(self, hwnd: int, sx: int, sy: int) -> C.QPoint | None:
        client = windows.screen_to_client_win32(hwnd, sx, sy)
        if client is None:
            return None
        dpr = float(self.devicePixelRatioF() or 1.0)  # type: ignore[attr-defined]
        return C.QPoint(int(round(client[0] / dpr)), int(round(client[1] / dpr)))

    def _point_in_widget_local(self, widget: W.QWidget | None, local_pt: C.QPoint) -> bool:
        if widget is None or not widget.isVisible():
            return False
        tl = widget.mapTo(self, C.QPoint(0, 0))  # type: ignore[arg-type]
        return C.QRect(tl, widget.size()).contains(local_pt)

    def _is_drag_caption_local_pos(self, local_pt: C.QPoint) -> bool:
        tb = self._frameless_titlebar
        if tb is None or not tb.isVisible():
            return False
        tb_tl = tb.mapTo(self, C.QPoint(0, 0))  # type: ignore[arg-type]
        tb_local = local_pt - tb_tl
        if not tb.rect().contains(tb_local):
            return False
        hit = tb.childAt(tb_local)
        return not _is_interactive_descendant(tb, hit)

    def _is_drag_caption_pos(self, global_pos: C.QPoint) -> bool:
        tb = self._frameless_titlebar
        if tb is None or not tb.isVisible():
            return False
        tb_local = tb.mapFromGlobal(global_pos)
        if not tb.rect().contains(tb_local):
            return False
        hit = tb.childAt(tb_local)
        return not _is_interactive_descendant(tb, hit)

    def _handle_win32_native_event(self, event_type, message) -> tuple[bool, int]:
        if not is_win32_gui():
            return False, 0
        if event_type not in (b"windows_generic_MSG", "windows_generic_MSG"):
            return False, 0
        try:
            msg_ptr = int(message)
        except (TypeError, ValueError):
            return False, 0
        parsed = windows.read_win32_msg(msg_ptr)
        if parsed is None:
            return False, 0
        hwnd, msg_id, wparam, lparam = parsed

        if msg_id == windows.WM_NCCALCSIZE:
            return windows.handle_win32_frameless_nccalcsize(msg_ptr)

        if msg_id == windows.WM_NCHITTEST:
            sx, sy = windows.unpack_win32_signed_xy(lparam)
            edge_ht = windows.hit_test_win32_resize_border(
                hwnd, sx, sy, resizable=self._frameless_resizable
            )
            if edge_ht is not None:
                return True, edge_ht

            # Always map WM_NCHITTEST lParam via ScreenToClient (never QCursor.pos()) so
            # out-of-process Windows 11 Snap Layouts bounding-box sweeps get exact button bounds.
            local_pt = self._local_point_from_win32_screen(hwnd, sx, sy)
            if local_pt is None:
                return False, 0

            max_btn = self._frameless_controls.max_btn if self._frameless_controls else None
            if self._frameless_maximizable and self._point_in_widget_local(max_btn, local_pt):
                return True, windows.HTMAXBUTTON

            if self._is_drag_caption_local_pos(local_pt):
                return True, windows.HTCAPTION
            return False, 0

        if msg_id == windows.WM_NCMOUSEMOVE:
            if self._frameless_controls is not None:
                self._frameless_controls.set_max_hover(wparam == windows.HTMAXBUTTON)
            return False, 0

        if msg_id == windows.WM_MOUSEMOVE:
            if self._frameless_controls is not None:
                self._frameless_controls.set_max_hover(False)
            return False, 0

        if msg_id == windows.WM_NCLBUTTONDOWN and wparam == windows.HTMAXBUTTON:
            self._nc_max_pressed = True
            return True, 0

        if msg_id == windows.WM_NCLBUTTONUP and wparam == windows.HTMAXBUTTON:
            was_pressed = self._nc_max_pressed
            self._nc_max_pressed = False
            if was_pressed and self._frameless_controls is not None:
                cmd = windows.SC_RESTORE if self.isMaximized() else windows.SC_MAXIMIZE  # type: ignore[attr-defined]
                if not windows.post_syscommand_win32(hwnd, cmd):
                    self._frameless_controls._toggle_maximize()
            return True, 0

        if msg_id == windows.WM_NCMOUSELEAVE:
            self._nc_max_pressed = False
            if self._frameless_controls is not None:
                self._frameless_controls.set_max_hover(False)
            return False, 0

        return False, 0

    def _fallback_mouse_press(self, event: G.QMouseEvent) -> bool:
        if is_win32_gui() or event.button() != C.Qt.LeftButton:
            return False
        gpos = event.globalPosition().toPoint()
        if self._is_drag_caption_pos(gpos):
            self._drag_origin = gpos - self.frameGeometry().topLeft()  # type: ignore[attr-defined]
            return True
        return False

    def _fallback_mouse_move(self, event: G.QMouseEvent) -> bool:
        if self._drag_origin is None or not (event.buttons() & C.Qt.LeftButton):
            return False
        self.move(event.globalPosition().toPoint() - self._drag_origin)  # type: ignore[attr-defined]
        return True

    def _fallback_mouse_release(self) -> None:
        self._drag_origin = None

    def _fallback_mouse_double_click(self, event: G.QMouseEvent) -> bool:
        if is_win32_gui() or not self._frameless_maximizable or event.button() != C.Qt.LeftButton:
            return False
        if self._is_drag_caption_pos(event.globalPosition().toPoint()):
            if self._frameless_controls is not None:
                self._frameless_controls._toggle_maximize()
            return True
        return False


class FramelessMainWindow(_FramelessChromeMixin, W.QMainWindow):
    """QMainWindow with native Win32 DWM frameless chrome and offscreen fallback."""

    def __init__(self, parent: W.QWidget | None = None) -> None:
        super().__init__(parent)
        self._init_frameless_state(resizable=True, minimizable=True, maximizable=True)

    def nativeEvent(self, event_type, message):
        handled, result = self._handle_win32_native_event(event_type, message)
        if handled:
            return True, result
        return super().nativeEvent(event_type, message)

    def set_saved_normal_geometry(self, rect: C.QRect) -> None:
        if rect.isValid() and rect.width() > 0 and rect.height() > 0:
            self._last_normal_geometry = C.QRect(rect)

    def saved_normal_geometry(self) -> C.QRect:
        if not self.isMaximized() and not self.isMinimized():
            return C.QRect(self.geometry())
        if self._last_normal_geometry is not None and self._last_normal_geometry.isValid():
            return C.QRect(self._last_normal_geometry)
        ng = self.normalGeometry()
        return C.QRect(ng) if ng.isValid() else C.QRect(self.geometry())

    def showEvent(self, event: G.QShowEvent) -> None:
        super().showEvent(event)
        if theme.sync_window_titlebar(self):
            self.mark_dwm_applied()
        if not self.isMaximized() and not self.isMinimized():
            self.set_saved_normal_geometry(self.geometry())
        if self._frameless_controls is not None:
            self._frameless_controls.sync_maximized(self.isMaximized())

    def resizeEvent(self, event: G.QResizeEvent) -> None:
        super().resizeEvent(event)
        if self.isVisible() and not self.isMaximized() and not self.isMinimized():
            self.set_saved_normal_geometry(self.geometry())

    def moveEvent(self, event: G.QMoveEvent) -> None:
        super().moveEvent(event)
        if self.isVisible() and not self.isMaximized() and not self.isMinimized():
            self.set_saved_normal_geometry(self.geometry())

    def changeEvent(self, event: C.QEvent) -> None:
        super().changeEvent(event)
        if event.type() == C.QEvent.Type.WindowStateChange and self._frameless_controls is not None:
            self._frameless_controls.sync_maximized(self.isMaximized())

    def mousePressEvent(self, event: G.QMouseEvent) -> None:
        if self._fallback_mouse_press(event):
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: G.QMouseEvent) -> None:
        if self._fallback_mouse_move(event):
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: G.QMouseEvent) -> None:
        self._fallback_mouse_release()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: G.QMouseEvent) -> None:
        if self._fallback_mouse_double_click(event):
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class FramelessDialog(_FramelessChromeMixin, W.QDialog):
    """QDialog with native Win32 DWM frameless chrome, zero black corners, and offscreen fallback."""

    def __init__(
        self,
        parent: W.QWidget | None = None,
        *,
        resizable: bool = True,
    ) -> None:
        super().__init__(parent)
        self._init_frameless_state(resizable=resizable, minimizable=False, maximizable=False)

    def nativeEvent(self, event_type, message):
        handled, result = self._handle_win32_native_event(event_type, message)
        if handled:
            return True, result
        return super().nativeEvent(event_type, message)

    def showEvent(self, event: G.QShowEvent) -> None:
        super().showEvent(event)
        if theme.sync_window_titlebar(self):
            self.mark_dwm_applied()

    def mousePressEvent(self, event: G.QMouseEvent) -> None:
        if self._fallback_mouse_press(event):
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: G.QMouseEvent) -> None:
        if self._fallback_mouse_move(event):
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: G.QMouseEvent) -> None:
        self._fallback_mouse_release()
        super().mouseReleaseEvent(event)
