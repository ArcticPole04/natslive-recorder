"""Double-click to start NATSLIVE Recorder; --preview runs without a network."""

import ctypes
import sys
from pathlib import Path


def plan_file() -> str:
    try:
        from PySide6 import QtCore as C

        location = C.QStandardPaths.writableLocation(C.QStandardPaths.AppLocalDataLocation)
        if location:
            return str(Path(location) / "plan.json")
    except Exception:
        pass
    return "应用数据目录下的 plan.json"


def launch() -> int:
    sys.dont_write_bytecode = True
    try:
        from desktop.app import main

        return main()
    except (
        ImportError,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        LookupError,
        AttributeError,
    ) as exc:
        if isinstance(exc, ModuleNotFoundError):
            detail = f"当前 Python 缺少模块 {exc.name}。请使用已配置 PySide6 和 psutil 的项目环境。"
        elif isinstance(exc, PermissionError):
            detail = "请检查本地应用数据目录和项目目录的读写权限。"
        else:
            detail = "请检查预约数据和 Python 环境，并确认是否已有实例正在启动。"
        plan = plan_file()
        message = (
            f"{detail}\n预约数据文件：{plan}\n错误类型：{type(exc).__name__}"
            "\n如预约文件损坏或无法读取，请将其改名备份后重新启动。"
        )
        ctypes.windll.user32.MessageBoxW(None, message, "NATSLIVE 启动失败", 16)
        return 1


if __name__ == "__main__":
    raise SystemExit(launch())
