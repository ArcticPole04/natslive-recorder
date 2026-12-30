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
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline([str(Path(sys.executable).resolve()), "--tray"])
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
    if enabled:
        if getattr(sys, "frozen", False):
            if not Path(sys.executable).resolve().is_file():
                raise FileNotFoundError("未找到程序可执行文件")
        elif not Path(sys.executable).with_name("pythonw.exe").is_file():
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


WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
WM_NCMOUSEMOVE = 0x00A0
WM_NCLBUTTONDOWN = 0x00A1
WM_NCLBUTTONUP = 0x00A2
WM_SYSCOMMAND = 0x0112
WM_MOUSEMOVE = 0x0200
WM_NCMOUSELEAVE = 0x02A2

SC_MAXIMIZE = 0xF030
SC_RESTORE = 0xF120

HTCLIENT = 1
HTCAPTION = 2
HTMAXBUTTON = 9
HTLEFT = 10
HTRIGHT = 11
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14
HTBOTTOM = 15
HTBOTTOMLEFT = 16
HTBOTTOMRIGHT = 17

_GWL_STYLE = -16
_WS_POPUP = 0x80000000
_WS_CAPTION = 0x00C00000
_WS_SYSMENU = 0x00080000
_WS_THICKFRAME = 0x00040000
_WS_MINIMIZEBOX = 0x00020000
_WS_MAXIMIZEBOX = 0x00010000
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020

_SM_CXSIZEFRAME = 32
_SM_CYSIZEFRAME = 33
_SM_CXPADDEDBORDER = 92
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWA_BORDER_COLOR = 34
_DWMWCP_ROUND = 2


class _RECT(ct.Structure):
    _fields_ = [
        ("left", ct.c_long),
        ("top", ct.c_long),
        ("right", ct.c_long),
        ("bottom", ct.c_long),
    ]


class _MARGINS(ct.Structure):
    _fields_ = [
        ("cxLeftWidth", ct.c_int),
        ("cxRightWidth", ct.c_int),
        ("cyTopHeight", ct.c_int),
        ("cyBottomHeight", ct.c_int),
    ]


class _NCCALCSIZE_PARAMS(ct.Structure):
    _fields_ = [
        ("rgrc", _RECT * 3),
        ("lppos", ct.c_void_p),
    ]


class _POINT(ct.Structure):
    _fields_ = [("x", ct.c_long), ("y", ct.c_long)]


class _MSG(ct.Structure):
    _fields_ = [
        ("hwnd", ct.c_void_p),
        ("message", ct.c_uint),
        ("wParam", ct.c_size_t),
        ("lParam", ct.c_ssize_t),
        ("time", ct.c_uint),
        ("pt", _POINT),
    ]


def _get_dpi_for_window(hwnd: int) -> int:
    try:
        dpi = int(ct.windll.user32.GetDpiForWindow(ct.c_void_p(hwnd)))
        if dpi > 0:
            return dpi
    except Exception:
        pass
    return 96


def _get_system_metric(index: int, dpi: int) -> int:
    user32 = ct.windll.user32
    try:
        return int(user32.GetSystemMetricsForDpi(ct.c_int(index), ct.c_uint(dpi)))
    except Exception:
        try:
            return int(user32.GetSystemMetrics(ct.c_int(index)))
        except Exception:
            return 0


def unpack_win32_signed_xy(lparam: int) -> tuple[int, int]:
    """Unpack signed 16-bit screen X/Y from Win32 lParam (handles negative multi-monitor coords)."""
    x = lparam & 0xFFFF
    y = (lparam >> 16) & 0xFFFF
    if x >= 0x8000:
        x -= 0x10000
    if y >= 0x8000:
        y -= 0x10000
    return x, y


def is_window_maximized_win32(hwnd: int) -> bool:
    if sys.platform != "win32" or not isinstance(hwnd, int) or hwnd <= 0:
        return False
    try:
        return bool(ct.windll.user32.IsZoomed(ct.c_void_p(hwnd)))
    except Exception:
        return False


def apply_window_dwm_chrome(
    hwnd: int,
    *,
    dark: bool,
    border_rgb: tuple[int, int, int] | None = None,
    rounded: bool = True,
    frameless: bool = False,
    resizable: bool = True,
    minimizable: bool = True,
    maximizable: bool = True,
    force_frame_change: bool = False,
) -> bool:
    """Configure Windows 10/11 DWM rounded corners, drop shadow, border color, and frameless frame."""
    if sys.platform != "win32" or not isinstance(hwnd, int) or hwnd <= 0:
        return False
    ok = apply_window_dark_titlebar(hwnd, dark)
    try:
        dwmapi = ct.windll.dwmapi
        user32 = ct.windll.user32
        hwnd_ptr = ct.c_void_p(hwnd)

        if frameless:
            get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
            set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
            get_long.restype = ct.c_ssize_t
            get_long.argtypes = [ct.c_void_p, ct.c_int]
            set_long.restype = ct.c_ssize_t
            set_long.argtypes = [ct.c_void_p, ct.c_int, ct.c_ssize_t]

            cur_style = int(get_long(hwnd_ptr, _GWL_STYLE))
            # Clear WS_POPUP (set by Qt FramelessWindowHint) so Windows treats the
            # HWND as a genuine overlapped top-level window for DWM, Aero Snap, and Win11 Snap Layouts.
            desired = (cur_style & ~_WS_POPUP) | _WS_CAPTION | _WS_SYSMENU
            if resizable:
                desired |= _WS_THICKFRAME
            else:
                desired &= ~_WS_THICKFRAME
            if minimizable:
                desired |= _WS_MINIMIZEBOX
            else:
                desired &= ~_WS_MINIMIZEBOX
            if maximizable:
                desired |= _WS_MAXIMIZEBOX
            else:
                desired &= ~_WS_MAXIMIZEBOX
            if desired != cur_style:
                set_long(hwnd_ptr, _GWL_STYLE, desired)
            if desired != cur_style or force_frame_change:
                user32.SetWindowPos(
                    hwnd_ptr,
                    None,
                    0,
                    0,
                    0,
                    0,
                    _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
                )

            # 1px top DWM glass extension activates native Win10/11 shadow & rounded frame.
            margins = _MARGINS(0, 0, 1, 0)
            dwmapi.DwmExtendFrameIntoClientArea(hwnd_ptr, ct.byref(margins))

        if rounded:
            pref = ct.c_int(_DWMWCP_ROUND)
            dwmapi.DwmSetWindowAttribute(
                hwnd_ptr,
                ct.c_uint(_DWMWA_WINDOW_CORNER_PREFERENCE),
                ct.byref(pref),
                ct.sizeof(pref),
            )

        if border_rgb is not None and len(border_rgb) == 3:
            r, g, b = (max(0, min(255, int(c))) for c in border_rgb)
            colorref = ct.c_uint(r | (g << 8) | (b << 16))
            dwmapi.DwmSetWindowAttribute(
                hwnd_ptr,
                ct.c_uint(_DWMWA_BORDER_COLOR),
                ct.byref(colorref),
                ct.sizeof(colorref),
            )
        return True
    except Exception:
        return ok


def read_win32_msg(msg_ptr: int) -> tuple[int, int, int, int] | None:
    """Read (hwnd, message, wParam, lParam) from a Qt nativeEvent MSG pointer."""
    if sys.platform != "win32" or not msg_ptr:
        return None
    try:
        msg = _MSG.from_address(int(msg_ptr))
        return int(msg.hwnd or 0), int(msg.message), int(msg.wParam), int(msg.lParam)
    except Exception:
        return None


def handle_win32_frameless_nccalcsize(msg_ptr: int) -> tuple[bool, int]:
    """Strip native Win32 non-client caption while keeping exact maximized screen insets."""
    parsed = read_win32_msg(msg_ptr)
    if parsed is None:
        return False, 0
    hwnd, message, wparam, lparam = parsed
    if message != WM_NCCALCSIZE:
        return False, 0
    if wparam and lparam:
        try:
            if is_window_maximized_win32(hwnd):
                dpi = _get_dpi_for_window(hwnd)
                pad = _get_system_metric(_SM_CXPADDEDBORDER, dpi)
                fx = _get_system_metric(_SM_CXSIZEFRAME, dpi) + pad
                fy = _get_system_metric(_SM_CYSIZEFRAME, dpi) + pad
                params = ct.cast(ct.c_void_p(lparam), ct.POINTER(_NCCALCSIZE_PARAMS)).contents
                params.rgrc[0].left += fx
                params.rgrc[0].top += fy
                params.rgrc[0].right -= fx
                params.rgrc[0].bottom -= fy
        except Exception:
            pass
    return True, 0


def hit_test_win32_resize_border(
    hwnd: int,
    screen_x: int,
    screen_y: int,
    *,
    resizable: bool,
    border_px: int = 6,
) -> int | None:
    """Return Win32 HT* resize hit code when cursor lies on a non-maximized outer edge."""
    if (
        sys.platform != "win32"
        or not resizable
        or not isinstance(hwnd, int)
        or hwnd <= 0
        or is_window_maximized_win32(hwnd)
    ):
        return None
    try:
        rect = _RECT()
        if not ct.windll.user32.GetWindowRect(ct.c_void_p(hwnd), ct.byref(rect)):
            return None
        dpi = _get_dpi_for_window(hwnd)
        bw = max(4, int(round(border_px * (dpi / 96.0))))
        left = screen_x < rect.left + bw
        right = screen_x >= rect.right - bw
        top = screen_y < rect.top + bw
        bottom = screen_y >= rect.bottom - bw
        if top and left:
            return HTTOPLEFT
        if top and right:
            return HTTOPRIGHT
        if bottom and left:
            return HTBOTTOMLEFT
        if bottom and right:
            return HTBOTTOMRIGHT
        if left:
            return HTLEFT
        if right:
            return HTRIGHT
        if top:
            return HTTOP
        if bottom:
            return HTBOTTOM
    except Exception:
        return None
    return None


def screen_to_client_win32(hwnd: int, screen_x: int, screen_y: int) -> tuple[int, int] | None:
    """Convert Win32 physical screen coordinates to HWND client coordinates."""
    if sys.platform != "win32" or not isinstance(hwnd, int) or hwnd <= 0:
        return None
    try:
        pt = _POINT(int(screen_x), int(screen_y))
        if not ct.windll.user32.ScreenToClient(ct.c_void_p(hwnd), ct.byref(pt)):
            return None
        return int(pt.x), int(pt.y)
    except Exception:
        return None


def post_syscommand_win32(hwnd: int, cmd: int) -> bool:
    """Post a Win32 WM_SYSCOMMAND (e.g. SC_MAXIMIZE / SC_RESTORE) to an HWND."""
    if sys.platform != "win32" or not isinstance(hwnd, int) or hwnd <= 0:
        return False
    try:
        return bool(
            ct.windll.user32.PostMessageW(
                ct.c_void_p(hwnd),
                ct.c_uint(WM_SYSCOMMAND),
                ct.c_size_t(int(cmd)),
                ct.c_ssize_t(0),
            )
        )
    except Exception:
        return False
