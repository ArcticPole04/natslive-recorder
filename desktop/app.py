"""Windows entry point. Preview never constructs a production runtime."""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
from pathlib import Path

from PySide6 import QtCore as C
from PySide6 import QtNetwork as N
from PySide6 import QtWidgets as W

from .core import Episode, Planner
from .theme import apply_theme
from .window import Window


class Instance(C.QObject):
    """Lock before restoring reservations. A second launch only activates the window."""

    activated = C.Signal()

    def __init__(self, directory: Path) -> None:
        super().__init__()
        self.lock = C.QLockFile(str(directory / "desktop.lock"))
        self.lock.setStaleLockTime(0)
        self.name = (
            "NatsLive-"
            + hashlib.sha256(str(directory.resolve()).casefold().encode()).hexdigest()[
                :24
            ]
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


def preview(p: Planner, now: int) -> None:
    """Illustrative local data, not a claim about today's schedule."""
    base = (now // 3600 + 2) * 3600
    samples = [
        (
            "#32 coming soon",
            "ピリッとやぶちゃん飯",
            "薮島朱音",
            "薮島朱音のレギュラー配信。今回はピリ辛料理に挑戦します。",
        ),
        (
            "#2 タコライスでクッキングLive!",
            "結女祭SPクッキング",
            "大熊和奏 / 薮島朱音",
            "ふたりでタコライスを作ります。",
        ),
        (
            "春の特別メニュー",
            "週末キッチン",
            "小森ゆい",
            "次回のゲスト候補：薮島朱音さん。詳細は後日発表します。",
        ),
        ("チョコレートケーキ", "夜のおやつ", "三浦涼", "今夜は焼き菓子を紹介します。"),
        ("おうちで洋食", "週末キッチン", "小森ゆい", "おうちで手軽に作れるレシピ。"),
        (
            "#8 新しいレシピ",
            "ふたりの食卓",
            "江口あき / 北村あおい",
            "新しいレシピを紹介します。",
        ),
    ]
    p.update(
        [
            Episode(str(i + 1), *row, base + delta * 3600, base + (delta + 1) * 3600)
            for i, (row, delta) in enumerate(
                zip(samples, [0, 2, 24, 26, 28, 48], strict=True)
            )
        ],
        now,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--tray", action="store_true")
    options.add_argument("--preview", action="store_true")
    args = parser.parse_args(argv)
    app = W.QApplication([sys.argv[0]])
    app.setApplicationName("NATSLIVE Recorder")
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(args.preview)
    if args.preview:
        temp = C.QTemporaryDir()
        if not temp.isValid():
            raise OSError("预览临时目录不可用")
        directory = Path(temp.path())
    else:
        location = C.QStandardPaths.writableLocation(
            C.QStandardPaths.AppLocalDataLocation
        )
        if not location:
            raise OSError("无法读取本地应用数据目录")
        directory = Path(location)
    directory.mkdir(exist_ok=True, parents=True)
    guard = Instance(directory)
    if not guard.acquire():
        return 0
    try:
        planner = Planner(directory / "plan.json")
        if args.preview:
            preview(planner, int(time.time()))
        apply_theme(app, planner.ui_theme)
        window = Window(planner, offline=args.preview)
        guard.activated.connect(window.restore)
        app.aboutToQuit.connect(window.shutdown_runtime)
        if not args.tray or not window.tray or not window.runtime:
            window.show()
        return app.exec()
    finally:
        guard.close()
