"""Double-click to start NATSLIVE Recorder; --preview runs without a network."""

import ctypes
import sqlite3
import sys
from pathlib import Path


def data_file(argv: list[str] | None = None) -> str:
    args = sys.argv[1:] if argv is None else argv
    for idx, arg in enumerate(args):
        if arg == "--data-dir" and idx + 1 < len(args):
            return str(Path(args[idx + 1]).expanduser() / "app.sqlite")
        if arg.startswith("--data-dir="):
            return str(Path(arg.split("=", 1)[1]).expanduser() / "app.sqlite")
    if "--preview" in args:
        return "（离线预览临时目录）"
    root = (
        Path(sys.executable).resolve().parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent
    )
    return str(root / ".natslive-data" / "app.sqlite")


def _safe_error_text(exc: BaseException) -> str:
    try:
        from recorder.util import redact_error

        return redact_error(exc)
    except Exception:
        return type(exc).__name__


def launch() -> int:
    sys.dont_write_bytecode = True
    try:
        from desktop.app import main

        return main()
    except (
        sqlite3.Error,
        ImportError,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        LookupError,
        AttributeError,
    ) as exc:
        if isinstance(exc, ModuleNotFoundError):
            detail = (
                f"当前 Python 缺少模块 {exc.name}。"
                "请使用已安装 requirements.txt（PySide6、psutil、urllib3）的项目环境。"
            )
        elif isinstance(exc, PermissionError):
            detail = "请检查项目数据目录的读写权限。"
        elif isinstance(exc, sqlite3.Error):
            detail = f"本地数据库读取失败：{_safe_error_text(exc)}"
        else:
            detail = f"请检查本地数据库和 Python 环境，并确认是否已有实例正在启动。\n详情：{_safe_error_text(exc)}"
        db_path = data_file()
        message = (
            f"{detail}\n数据文件：{db_path}\n错误类型：{type(exc).__name__}"
            "\n如数据文件损坏或无法读取，请先备份后再重新启动。"
        )
        ctypes.windll.user32.MessageBoxW(None, message, "NATSLIVE 启动失败", 16)
        return 1
    except Exception as exc:
        db_path = data_file()
        message = (
            f"启动时发生未预期错误：{_safe_error_text(exc)}"
            f"\n数据文件：{db_path}\n错误类型：{type(exc).__name__}"
            "\n如数据文件损坏或无法读取，请先备份后再重新启动。"
        )
        ctypes.windll.user32.MessageBoxW(None, message, "NATSLIVE 启动失败", 16)
        return 1


if __name__ == "__main__":
    raise SystemExit(launch())
