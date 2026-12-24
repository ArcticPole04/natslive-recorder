"""V2 desktop entry point: portable .natslive-data/ + isolated --preview sandbox."""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

from PySide6 import QtCore as C
from PySide6 import QtNetwork as N
from PySide6 import QtWidgets as W

from . import services, theme
from .window import Window


class Instance(C.QObject):
    """Single-instance lock. A second launch activates the existing window."""

    activated = C.Signal()

    def __init__(self, directory: Path) -> None:
        super().__init__()
        self.lock = C.QLockFile(str(directory / "desktop.lock"))
        self.lock.setStaleLockTime(0)
        self.name = (
            "NatsLive-"
            + hashlib.sha256(str(directory.resolve()).casefold().encode()).hexdigest()[:24]
        )
        self.server = N.QLocalServer(self)
        self.server.setSocketOptions(N.QLocalServer.UserAccessOption)
        self.server.newConnection.connect(self._accept)

    def _accept(self) -> None:
        while self.server.hasPendingConnections():
            conn = self.server.nextPendingConnection()
            conn.disconnectFromServer()
            conn.deleteLater()
            self.activated.emit()

    def acquire(self) -> bool:
        if not self.lock.tryLock(0):
            other = N.QLocalSocket()
            other.connectToServer(self.name)
            if not other.waitForConnected(1500):
                raise OSError("无法连接已启动的实例")
            other.disconnectFromServer()
            return False
        if not self.server.listen(self.name):
            self.lock.unlock()
            raise OSError("无法开启单实例服务")
        return True

    def close(self) -> None:
        self.server.close()
        if self.lock.isLocked():
            self.lock.unlock()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NATSLIVE Recorder Desktop (V2)")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--tray", action="store_true", help="启动到系统托盘")
    mode_group.add_argument("--preview", action="store_true", help="启动离线演示沙盒")
    parser.add_argument("--data-dir", type=str, default="", help="覆盖默认便携数据目录")
    args = parser.parse_args(argv)

    app = W.QApplication([sys.argv[0]])
    app.setApplicationName("NATSLIVE Recorder")
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(bool(args.preview))

    temp_dir: C.QTemporaryDir | None = None
    if args.preview:
        temp_dir = C.QTemporaryDir()
        if not temp_dir.isValid():
            raise OSError("预览临时目录不可用")
        data_dir = Path(temp_dir.path())
    elif args.data_dir.strip():
        data_dir = Path(args.data_dir.strip()).resolve()
    else:
        data_dir = services.default_data_dir()

    data_dir.mkdir(parents=True, exist_ok=True)
    guard = Instance(data_dir)
    if not guard.acquire():
        return 0

    try:
        backend = services.DesktopBackend(data_dir, offline=bool(args.preview))
        if args.preview:
            backend.seed_preview()
        ui_theme = str(backend.get_setting("ui_theme") or "system")
        theme.apply_theme(app, ui_theme)
        window = Window(backend, offline=bool(args.preview))
        app.setQuitOnLastWindowClosed(bool(args.preview or window.tray is None))
        guard.activated.connect(window.restore)
        app.aboutToQuit.connect(window.shutdown_backend)
        if not args.tray or window.tray is None:
            window.show()
        return app.exec()
    finally:
        guard.close()
