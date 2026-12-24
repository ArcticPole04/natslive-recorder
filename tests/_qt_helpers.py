"""Shared Qt widget lifecycle helpers for offscreen desktop tests."""
from __future__ import annotations


def destroy_window(win, *, force_offline: bool = True, clear_runtime: bool = False) -> None:
    """Close, deleteLater, and synchronously flush deferred delete for a Qt widget.

    Prevents top-level QWidget / Window accumulation across tests in a single
    QApplication process, avoiding QTimer leaks and quadratic UI slowdown.
    """
    if win is None:
        return
    try:
        import shiboken6

        if not shiboken6.isValid(win):
            return
    except Exception:
        pass

    from PySide6 import QtCore as C
    from PySide6 import QtWidgets as W

    if force_offline and hasattr(win, "offline"):
        try:
            win.offline = True
        except RuntimeError:
            return
    if clear_runtime and hasattr(win, "runtime"):
        try:
            win.runtime = None
        except RuntimeError:
            return

    for attr in ("timer", "_reconcile_timer"):
        timer = getattr(win, attr, None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass

    tray = getattr(win, "tray", None)
    if tray is not None:
        try:
            tray.hide()
        except Exception:
            pass

    try:
        win.close()
    except RuntimeError:
        return

    try:
        win.deleteLater()
    except RuntimeError:
        return

    app = W.QApplication.instance()
    if app is not None:
        C.QCoreApplication.sendPostedEvents(None, C.QEvent.DeferredDelete)
        app.processEvents()
        C.QCoreApplication.sendPostedEvents(None, C.QEvent.DeferredDelete)
        app.processEvents()
