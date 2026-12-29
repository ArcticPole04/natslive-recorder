"""Per-user, opt-in startup and non-persistent power requests on Windows."""

from __future__ import annotations

import ctypes as ct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
NAME = "NATSLIVE Recorder Desktop"


def startup_command() -> str:
    exe = Path(sys.executable).with_name("pythonw.exe")
    return subprocess.list2cmdline(
        [str(exe), "-B", str(ROOT / "NATSLIVE.pyw"), "--tray"]
    )


def startup() -> bool:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, NAME)[0] == startup_command()
    except FileNotFoundError:
        return False


def set_startup(enabled: bool) -> None:
    import winreg

    if enabled == startup():
        return
    if enabled and not Path(sys.executable).with_name("pythonw.exe").is_file():
        raise FileNotFoundError("未找到 pythonw.exe")
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        RUN_KEY,
        0,
        winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE,
    ) as key:
        if enabled:
            try:
                current = winreg.QueryValueEx(key, NAME)[0]
            except FileNotFoundError:
                current = None
            if current and current != startup_command():
                raise FileExistsError("已有其他目录的启动项，请先在原目录关闭")
            if len(startup_command()) > 260:
                raise ValueError("启动路径过长")
            winreg.SetValueEx(key, NAME, 0, winreg.REG_SZ, startup_command())
        elif winreg.QueryValueEx(key, NAME)[0] == startup_command():
            winreg.DeleteValue(key, NAME)


class Driver:
    def __init__(self) -> None:
        self.api = ct.WinDLL("kernel32", use_last_error=True)
        self.api.CreateWaitableTimerW.restype = ct.c_void_p
        self.handle = None

    def arm(self, epoch: int) -> None:
        if not self.handle:
            h = self.api.CreateWaitableTimerW(None, False, None)
            if not h:
                raise ct.WinError(ct.get_last_error())
            self.handle = ct.c_void_p(h)
        # Absolute UTC FILETIME counts time spent asleep; relative Windows timers may not.
        due = ct.c_int64((epoch + 11644473600) * 10_000_000)
        ct.set_last_error(0)
        ok = self.api.SetWaitableTimer(self.handle, ct.byref(due), 0, None, None, True)
        err = ct.get_last_error()
        if not ok or err == 50:
            self.disarm()
            raise ct.WinError(err)

    def hold(self, enabled: bool) -> None:
        if not self.api.SetThreadExecutionState(ct.c_uint(0x80000000 | int(enabled))):
            raise ct.WinError(ct.get_last_error())

    def disarm(self) -> None:
        if self.handle:
            self.api.CancelWaitableTimer(self.handle)
            self.api.CloseHandle(self.handle)
            self.handle = None


class Power:
    def __init__(self, driver: Driver | None = None) -> None:
        self.driver = driver or Driver()
        self.held = False
        self.armed: int | None = None

    def apply(self, hold: bool, when: int | None) -> None:
        if self.armed != when:
            if self.armed is not None:
                self.driver.disarm()
                self.armed = None
            if when is not None:
                self.driver.arm(when)
                self.armed = when
        if self.held != hold:
            self.driver.hold(hold)
            self.held = hold

    def close(self) -> None:
        self.apply(False, None)


def apply_window_dark_titlebar(hwnd: int, dark: bool) -> bool:
    """Sync Windows 10/11 native title bar dark mode via DwmSetWindowAttribute."""
    if sys.platform != "win32" or not isinstance(hwnd, int) or hwnd <= 0:
        return False
    try:
        dwmapi = ct.windll.dwmapi
        val = ct.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / Win10 1903)
            hr = dwmapi.DwmSetWindowAttribute(
                ct.c_void_p(hwnd),
                ct.c_uint(attr),
                ct.byref(val),
                ct.sizeof(val),
            )
            if hr == 0:
                return True
    except Exception:
        return False
    return False
