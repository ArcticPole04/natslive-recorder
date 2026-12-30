"""Shared helpers: atomic writes, hashing, redacted JSON logging."""
from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import logging.handlers
import os
import re
import stat
import sys
import threading
import time
import traceback
import urllib.request
import uuid
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()
_ISO_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)"
)

_SECRET_PATTERNS = [
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),  # JWT
    re.compile(r"Bearer\s+[A-Za-z0-9_\-\.]{20,}", re.IGNORECASE),
    re.compile(r"refresh[_A-Za-z]*token[\"'=:\s]+[A-Za-z0-9_\-]{20,}", re.IGNORECASE),
]
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
# Relative media paths seen in urllib3/HTTP errors (e.g. "with url: /natslive/<uuid>/primary.m3u8?token=...").
# Negative lookbehind avoids eating inside absolute URLs, Windows paths, or ordinary words.
_REL_MEDIA_PATH_RE = re.compile(r"(?<![\w:])/[^\s\"'<>]*\.(?:m3u8|ts|m4s|mp4)(?:\?[^\s\"'<>]*)?", re.IGNORECASE)
_REL_NATSLIVE_PATH_RE = re.compile(r"(?<![\w:])/natslive/[^\s\"'<>]+", re.IGNORECASE)
_HEADER_SECRET_RE = re.compile(
    r"(?i)\b((?:cookie|set-cookie|authorization|x-authorization|proxy-authorization|x-goog-api-key|x-api-key)"
    r"\s*[:=]\s*)(?:(?:bearer|basic)\s+)?[^\s,;]+")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(access_token|id_token|refresh_token|token|signature|sig|api_key|apikey|password|passwd|pwd)"
    r"[\"']?\s*([=:])\s*[\"']?[^\s,;\"']+[\"']?"
)
_KV_KEY_SECRET_RE = re.compile(
    r"(?i)\b(key)"
    r"[\"']?\s*([=:])\s*[\"']?[A-Za-z0-9_\-\.%]{8,}[\"']?"
)
_BARE_USERINFO_RE = re.compile(
    r"(?<![A-Za-z0-9_.+\-:\uff1a])([A-Za-z0-9_.+\-]{1,64})[:\uff1a]([^\s@/\uff20:\uff1a]{1,128})[@\uff20]"
    r"((?:[A-Za-z0-9.-]+\.[A-Za-z]{2,}|(?:\d{1,3}\.){3}\d{1,3}|\[[0-9A-Fa-f:]+\]))"
)


class StorageError(RuntimeError):
    """Classified write failure (never silently swallowed by callers)."""

    def __init__(self, kind: str, path: str, detail: str = ""):
        super().__init__(f"{kind}: {path}: {detail}")
        self.kind = kind
        self.path = path
        self.detail = detail


class ProxyConfigError(ValueError):
    """Non-retryable proxy configuration error (e.g. unsupported scheme or malformed URL)."""


VALID_PROXY_MODES: frozenset[str] = frozenset({"system", "none", "custom"})


def app_base_dir(anchor_file: str | Path | None = None) -> Path:
    """Return portable application root directory (exe folder when frozen, repo root in source mode)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    if anchor_file is not None:
        return Path(anchor_file).resolve().parents[1]
    return Path(__file__).resolve().parents[1]


def should_bypass_proxy(
    url: str,
    *,
    proxy_bypass_fn=None,
) -> bool:
    """Return True if `url` should bypass system/env proxies via OS bypass or NO_PROXY."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not host:
        return True
    port = parts.port or (443 if scheme == "https" else 80)
    bypass_check = proxy_bypass_fn if proxy_bypass_fn is not None else urllib.request.proxy_bypass
    if bypass_check(host) or bypass_check(f"{host}:{port}"):
        return True
    raw_no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if not raw_no_proxy:
        return False
    for item in raw_no_proxy.split(","):
        entry = item.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if entry.startswith("[") and "]:" in entry:
            entry_host, entry_port_str = entry.rsplit(":", 1)
            entry_host = entry_host.strip("[]")
            if entry_port_str.isdigit() and int(entry_port_str) == port and host == entry_host:
                return True
        elif entry.count(":") == 1:
            entry_host, entry_port_str = entry.rsplit(":", 1)
            entry_host = entry_host.strip("[]")
            if entry_port_str.isdigit() and int(entry_port_str) == port:
                if entry_host.startswith("."):
                    if host.endswith(entry_host) or host == entry_host[1:]:
                        return True
                elif host == entry_host or host.endswith(f".{entry_host}"):
                    return True
        else:
            entry_host = entry.strip("[]")
            if entry_host.startswith("."):
                if host.endswith(entry_host) or host == entry_host[1:]:
                    return True
            elif host == entry_host or host.endswith(f".{entry_host}"):
                return True
    return False


def normalize_proxy_url(raw_proxy: str) -> tuple[str, str | None]:
    """Validate and normalize an HTTP(S) proxy URL into `(sanitized_url, basic_auth_or_None)`.

    Raises `ProxyConfigError` for empty, malformed, control-char, or unsupported-scheme inputs.
    """
    if not isinstance(raw_proxy, str):
        raise ProxyConfigError("INVALID_PROXY_URL: proxy must be a string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_proxy):
        raise ProxyConfigError("INVALID_PROXY_URL: control characters not allowed")
    proxy = raw_proxy.strip()
    if not proxy:
        raise ProxyConfigError("INVALID_PROXY_URL: empty proxy URL")
    if any(ch.isspace() for ch in proxy):
        raise ProxyConfigError("INVALID_PROXY_URL: whitespace not allowed")
    if "://" not in proxy:
        proxy = f"http://{proxy}"
    try:
        parts = urlsplit(proxy)
    except ValueError:
        raise ProxyConfigError("INVALID_PROXY_URL: malformed URL") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ProxyConfigError(f"UNSUPPORTED_PROXY_SCHEME: {scheme!r}")
    if not parts.hostname:
        raise ProxyConfigError("INVALID_PROXY_URL: missing host")
    try:
        port = parts.port
    except ValueError:
        raise ProxyConfigError("INVALID_PROXY_URL: invalid port") from None
    if port is not None and not (1 <= port <= 65535):
        raise ProxyConfigError("INVALID_PROXY_URL: port out of range")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ProxyConfigError("INVALID_PROXY_URL: path/query/fragment not allowed")
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port_part = f":{port}" if port is not None else ""
    sanitized = f"{scheme}://{host}{port_part}"
    basic_auth: str | None = None
    if parts.username is not None or parts.password is not None:
        user = unquote(parts.username or "")
        pwd = unquote(parts.password or "")
        basic_auth = f"{user}:{pwd}"
    return sanitized, basic_auth


def resolve_proxy_for_url(
    url: str,
    *,
    proxy_mode: str = "system",
    proxy_url: str = "",
    getproxies_fn=None,
    proxy_bypass_fn=None,
) -> tuple[str, str | None] | None:
    """Resolve effective `(sanitized_proxy_url, basic_auth_or_None)` or `None` (direct)."""
    mode = str(proxy_mode or "system").strip().lower()
    if mode not in VALID_PROXY_MODES:
        raise ProxyConfigError(f"INVALID_PROXY_MODE: {proxy_mode!r}")
    if mode == "none":
        return None
    if mode == "custom":
        return normalize_proxy_url(proxy_url)
    # mode == "system"
    if should_bypass_proxy(url, proxy_bypass_fn=proxy_bypass_fn):
        return None
    scheme = urlsplit(url).scheme.lower()
    get_proxies = getproxies_fn if getproxies_fn is not None else urllib.request.getproxies
    proxies = get_proxies()
    raw_proxy = proxies.get(scheme) or ""
    if not raw_proxy:
        return None
    return normalize_proxy_url(raw_proxy)


def format_proxy_for_diagnostics(proxy_mode: str, proxy_url: str = "") -> str:
    """Return a credential-free proxy summary safe for logs and diagnostic bundles."""
    mode = str(proxy_mode or "system").strip().lower()
    if mode == "none":
        return "none"
    if mode == "custom":
        try:
            sanitized, auth = normalize_proxy_url(proxy_url)
            return f"custom:{sanitized}{'(auth)' if auth is not None else ''}"
        except ProxyConfigError:
            return "custom:invalid"
    return "system"


def _inject_fault() -> None:
    """Test-only fault injection; production default is unset/disabled."""
    mode = os.environ.get("P1_FAULT_INJECT", "").strip().upper()
    if mode == "ENOSPC":
        raise OSError(28, "No space left on device (injected)")
    if mode == "WRITE_FAIL":
        raise OSError(5, "write failed (injected)")


def _classify_os_error(e: OSError) -> str:
    return "DISK_FULL" if getattr(e, "errno", None) == 28 else "WRITE_FAILED"


def utc_stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256_file(path: str | Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def read_json(path: str | Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


_BROAD_WINDOWS_SIDS = frozenset({
    "S-1-1-0",       # Everyone
    "S-1-5-11",      # NT AUTHORITY\Authenticated Users
    "S-1-5-32-545",  # BUILTIN\Users
})


def _windows_current_user_sid() -> str:
    import ctypes.wintypes as wt

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wt.HANDLE
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.LocalFree.argtypes = [wt.HLOCAL]
    kernel32.LocalFree.restype = wt.HLOCAL
    advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    advapi32.OpenProcessToken.restype = wt.BOOL
    advapi32.GetTokenInformation.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
    advapi32.GetTokenInformation.restype = wt.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR)]
    advapi32.ConvertSidToStringSidW.restype = wt.BOOL

    h_token = wt.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(h_token)):
        raise OSError(f"OpenProcessToken failed err={ctypes.get_last_error()}")
    try:
        needed = wt.DWORD(0)
        advapi32.GetTokenInformation(h_token, 1, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise OSError(f"GetTokenInformation size failed err={ctypes.get_last_error()}")
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(h_token, 1, buf, needed.value, ctypes.byref(needed)):
            raise OSError(f"GetTokenInformation failed err={ctypes.get_last_error()}")
        sid_ptr = ctypes.c_void_p.from_buffer(buf).value
        str_ptr = wt.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(ctypes.c_void_p(sid_ptr), ctypes.byref(str_ptr)):
            raise OSError(f"ConvertSidToStringSidW failed err={ctypes.get_last_error()}")
        try:
            return str(str_ptr.value)
        finally:
            kernel32.LocalFree(str_ptr)
    finally:
        kernel32.CloseHandle(h_token)


def restrict_path_acl(path: str | Path, *, is_dir: bool = False) -> None:
    """Restrict a sensitive directory or file to owner (+ SYSTEM/Administrators on Windows)."""
    p = Path(path)
    if os.name != "nt":
        os.chmod(p, 0o700 if is_dir else 0o600)
        return
    import ctypes.wintypes as wt

    user_sid = _windows_current_user_sid()
    sddl = (
        f"D:P(A;OICI;FA;;;{user_sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        if is_dir
        else f"D:P(A;;FA;;;{user_sid})(A;;FA;;;SY)(A;;FA;;;BA)"
    )
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [wt.HLOCAL]
    kernel32.LocalFree.restype = wt.HLOCAL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wt.LPCWSTR, wt.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wt.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wt.BOOL), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wt.BOOL
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wt.LPWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wt.DWORD

    sd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
        raise OSError(f"ConvertStringSecurityDescriptorToSecurityDescriptorW failed err={ctypes.get_last_error()}")
    try:
        present, defaulted = wt.BOOL(), wt.BOOL()
        dacl = ctypes.c_void_p()
        if not advapi32.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)) or not present.value:
            raise OSError("GetSecurityDescriptorDacl failed")
        # SE_FILE_OBJECT=1; DACL_SECURITY_INFORMATION=0x4 | PROTECTED_DACL_SECURITY_INFORMATION=0x80000000
        rc = advapi32.SetNamedSecurityInfoW(str(p), 1, 0x00000004 | 0x80000000, None, None, dacl, None)
        if rc != 0:
            raise OSError(f"SetNamedSecurityInfoW failed rc={rc}")
    finally:
        kernel32.LocalFree(sd)


def inspect_path_acl_broad_access(path: str | Path) -> tuple[bool, list[str]]:
    """Read-only check whether broad local groups (Users/Authenticated Users/Everyone) hold allow ACEs.

    Returns (has_broad_access, list_of_broad_principals).
    """
    p = Path(path)
    if os.name != "nt":
        mode = stat.S_IMODE(p.stat().st_mode)
        broad = []
        if mode & 0o070:
            broad.append("group")
        if mode & 0o007:
            broad.append("other")
        return bool(broad), broad

    import ctypes.wintypes as wt

    class _ACL_SIZE_INFORMATION(ctypes.Structure):
        _fields_ = [("AceCount", wt.DWORD), ("AclBytesInUse", wt.DWORD), ("AclBytesFree", wt.DWORD)]

    class _ACE_HEADER(ctypes.Structure):
        _fields_ = [("AceType", wt.BYTE), ("AceFlags", wt.BYTE), ("AceSize", wt.WORD)]

    class _ACCESS_ALLOWED_ACE(ctypes.Structure):
        _fields_ = [("Header", _ACE_HEADER), ("Mask", wt.DWORD), ("SidStart", wt.DWORD)]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [wt.HLOCAL]
    kernel32.LocalFree.restype = wt.HLOCAL
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wt.LPCWSTR, wt.DWORD, wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wt.DWORD
    advapi32.GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, wt.DWORD]
    advapi32.GetAclInformation.restype = wt.BOOL
    advapi32.GetAce.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetAce.restype = wt.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR)]
    advapi32.ConvertSidToStringSidW.restype = wt.BOOL

    dacl, sd = ctypes.c_void_p(), ctypes.c_void_p()
    rc = advapi32.GetNamedSecurityInfoW(str(p), 1, 4, None, None, ctypes.byref(dacl), None, ctypes.byref(sd))
    if rc != 0:
        raise OSError(f"GetNamedSecurityInfoW failed rc={rc}")
    found: set[str] = set()
    try:
        if not dacl.value:
            return True, ["S-1-1-0"]
        asi = _ACL_SIZE_INFORMATION()
        if not advapi32.GetAclInformation(dacl, ctypes.byref(asi), ctypes.sizeof(asi), 2):
            raise OSError("GetAclInformation failed")
        for i in range(asi.AceCount):
            ace_ptr = ctypes.c_void_p()
            if not advapi32.GetAce(dacl, i, ctypes.byref(ace_ptr)):
                continue
            hdr = _ACE_HEADER.from_address(ace_ptr.value)
            if hdr.AceType != 0:  # ACCESS_ALLOWED_ACE_TYPE
                continue
            sid_addr = ace_ptr.value + _ACCESS_ALLOWED_ACE.SidStart.offset
            sptr = wt.LPWSTR()
            if advapi32.ConvertSidToStringSidW(ctypes.c_void_p(sid_addr), ctypes.byref(sptr)):
                try:
                    sid_str = str(sptr.value)
                    if sid_str in _BROAD_WINDOWS_SIDS:
                        found.add(sid_str)
                finally:
                    kernel32.LocalFree(sptr)
    finally:
        if sd.value:
            kernel32.LocalFree(sd)
    return bool(found), sorted(found)


def is_dedicated_private_dir(parent: str | Path, *, created_now: bool = False) -> bool:
    """Return True only when parent is safe to lock down as a dedicated private directory."""
    p = Path(parent).resolve(strict=False)
    if p == Path(p.anchor):
        return False
    try:
        if p == Path.home().resolve(strict=False):
            return False
    except OSError:
        pass
    try:
        if p == Path.cwd().resolve(strict=False):
            return False
    except OSError:
        pass
    return created_now or p.name.lower() in {"private_inputs", ".natslive-data"}


def write_json_atomic(path: str | Path, data: dict, *, compact=False, restrict_acl: bool = False) -> None:
    p = Path(path)
    parent_existed = p.parent.exists()
    p.parent.mkdir(parents=True, exist_ok=True)
    if restrict_acl and is_dedicated_private_dir(p.parent, created_now=not parent_existed):
        try:
            restrict_path_acl(p.parent, is_dir=True)
        except OSError as e:
            raise StorageError(_classify_os_error(e), str(p.parent), str(e)) from e
    tmp = p.with_name(p.name + f".tmp{uuid.uuid4().hex}")
    try:
        if restrict_acl:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                # Harden tmp DACL BEFORE writing any secret bytes (zero exposure window even in shared/drive-root dirs).
                restrict_path_acl(tmp, is_dir=False)
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    fd = -1
                    json.dump(data, f, ensure_ascii=False, indent=None if compact else 2)
                    f.write("\n")
                    f.flush()
                    os.fsync(f.fileno())
            finally:
                if fd >= 0:
                    os.close(fd)
        else:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(data, f, ensure_ascii=False, indent=None if compact else 2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
        _inject_fault()
        os.replace(tmp, p)
        if restrict_acl:
            restrict_path_acl(p, is_dir=False)
    except OSError as e:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise StorageError(_classify_os_error(e), str(p), str(e)) from e


def append_jsonl(path: str | Path, record: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(p, "a", encoding="utf-8", newline="\n") as f:
            _inject_fault()
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        raise StorageError(_classify_os_error(e), str(p), str(e)) from e


def _redact_url(match) -> str:
    try:
        parts = urlsplit(match.group(0))
        return f"{parts.scheme}://{parts.hostname or ''}/…[URL_REDACTED]"
    except ValueError:
        return "[URL_REDACTED]"


def redact(text: str) -> str:
    """Best-effort scrub of URL queries, token-shaped strings and auth headers before logging."""
    out = _URL_RE.sub(_redact_url, str(text))
    out = _REL_MEDIA_PATH_RE.sub("/…[URL_REDACTED]", out)
    out = _REL_NATSLIVE_PATH_RE.sub("/…[URL_REDACTED]", out)
    for pat in _SECRET_PATTERNS:
        out = pat.sub(lambda m: m.group(0)[:6] + "…[REDACTED]", out)
    out = _HEADER_SECRET_RE.sub(lambda m: m.group(1) + "[REDACTED]", out)
    out = _KV_SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + "[REDACTED]", out)
    out = _KV_KEY_SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + "[REDACTED]", out)
    out = _BARE_USERINFO_RE.sub(lambda m: f"[USERINFO_REDACTED]@{m.group(3)}", out)
    return out


def redact_error(text, limit: int = 300) -> str:
    """One-line, length-bounded, query/token-free error text safe to persist."""
    out = " ".join(redact(str(text)).split())
    if limit and len(out) > limit:
        out = out[: max(1, limit - 1)].rstrip() + "…"
    return out


def error_record(exc: BaseException, limit: int = 300) -> dict:
    """Compact error record: type, redacted message and the raising file:line (no traceback body)."""
    frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    location = ""
    if frames:
        last = frames[-1]
        location = f"{Path(last.filename).name}:{last.lineno}"
    return {"type": type(exc).__name__, "message": redact_error(exc, limit), "location": location}


class RedactedFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


DEFAULT_LOG_NAMES: tuple[str, ...] = (
    "desktop.services",
    "recorder.api",
    "recorder.auth",
    "recorder.credential",
    "recorder.orchestrator",
    "recorder.hls",
    "recorder.remux",
    "recorder.db",
    "recorder.retry",
)
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


_ROTATING_LOG_LOCK = threading.Lock()
_ROTATING_HANDLERS: dict[str, dict[str, object]] = {}


def _stderr_is_writable() -> bool:
    return sys.stderr is not None and callable(getattr(sys.stderr, "write", None))


def build_logger(name: str, log_path: str | Path | None = None, level=logging.INFO) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.setLevel(level)
    for handler in logger.handlers[:]:
        if getattr(handler, "_natslive_rotating", False):
            continue
        logger.removeHandler(handler)
        handler.close()
    fmt = RedactedFormatter(_LOG_FORMAT)
    if _stderr_is_writable():
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    if log_path:
        p = Path(log_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(p, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    logger.propagate = False
    return logger


def configure_rotating_file_logging(
    log_path: str | Path,
    *,
    logger_names: Iterable[str] = DEFAULT_LOG_NAMES,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 3,
    level: int = logging.INFO,
    owner: object | None = None,
) -> Path:
    """Attach a reference-counted redacted RotatingFileHandler across project loggers."""
    names = tuple(dict.fromkeys(str(n) for n in logger_names if str(n)))
    p = Path(log_path).resolve()
    key = canonical_lock_key(p)
    owner_id = id(owner) if owner is not None else 0

    with _ROTATING_LOG_LOCK:
        entry = _ROTATING_HANDLERS.get(key)
        if entry is None:
            parent_existed = p.parent.exists()
            p.parent.mkdir(parents=True, exist_ok=True)
            if is_dedicated_private_dir(p.parent, created_now=not parent_existed) or (
                p.parent.name.lower() == "logs" and p.parent.parent.name.lower() == ".natslive-data"
            ):
                try:
                    restrict_path_acl(p.parent, is_dir=True)
                except OSError:
                    pass
            handler = logging.handlers.RotatingFileHandler(
                p,
                maxBytes=max(1024, int(max_bytes)),
                backupCount=max(1, int(backup_count)),
                encoding="utf-8",
            )
            handler.setFormatter(RedactedFormatter(_LOG_FORMAT))
            handler._natslive_rotating = True  # type: ignore[attr-defined]
            handler._natslive_log_key = key  # type: ignore[attr-defined]
            try:
                restrict_path_acl(p, is_dir=False)
            except OSError:
                pass
            entry = {
                "handler": handler,
                "logger_names": set(),
                "owners": set(),
            }
            _ROTATING_HANDLERS[key] = entry
        handler = entry["handler"]  # type: ignore[assignment]
        attached_names: set[str] = entry["logger_names"]  # type: ignore[assignment]
        owners: set[int] = entry["owners"]  # type: ignore[assignment]
        owners.add(owner_id)
        for name in names:
            logger = logging.getLogger(name)
            if not logger.level or logger.level > level:
                logger.setLevel(level)
            if handler not in logger.handlers:
                logger.addHandler(handler)  # type: ignore[arg-type]
            attached_names.add(name)
            logger.propagate = False
    return p


def close_file_logging(
    logger_names: Iterable[str] = DEFAULT_LOG_NAMES,
    *,
    owner: object | None = None,
) -> None:
    """Release an owner's rotating log reference, closing handlers when no owners remain."""
    to_close: list[logging.Handler] = []
    with _ROTATING_LOG_LOCK:
        if owner is not None:
            owner_id = id(owner)
            for key in list(_ROTATING_HANDLERS.keys()):
                entry = _ROTATING_HANDLERS[key]
                owners: set[int] = entry["owners"]  # type: ignore[assignment]
                if owner_id not in owners:
                    continue
                owners.discard(owner_id)
                if not owners:
                    handler: logging.Handler = entry["handler"]  # type: ignore[assignment]
                    names: set[str] = entry["logger_names"]  # type: ignore[assignment]
                    for name in list(names) + [str(n) for n in logger_names]:
                        logger = logging.getLogger(name)
                        if handler in logger.handlers:
                            logger.removeHandler(handler)
                    _ROTATING_HANDLERS.pop(key, None)
                    to_close.append(handler)
        else:
            seen_ids: set[int] = set()
            for key in list(_ROTATING_HANDLERS.keys()):
                entry = _ROTATING_HANDLERS.pop(key)
                handler = entry["handler"]  # type: ignore[assignment]
                names = entry["logger_names"]  # type: ignore[assignment]
                for name in list(names) + [str(n) for n in logger_names]:
                    logger = logging.getLogger(name)
                    if handler in logger.handlers:
                        logger.removeHandler(handler)
                if id(handler) not in seen_ids:
                    seen_ids.add(id(handler))
                    to_close.append(handler)
            for name in logger_names:
                logger = logging.getLogger(str(name))
                for handler in logger.handlers[:]:
                    if getattr(handler, "_natslive_rotating", False):
                        logger.removeHandler(handler)
                        if id(handler) not in seen_ids:
                            seen_ids.add(id(handler))
                            to_close.append(handler)
    for handler in to_close:
        try:
            handler.close()
        except Exception:
            pass


def token_fingerprint(token: str | None) -> str:
    if not token:
        return "none"
    return f"len={len(token)},sha8={hashlib.sha256(token.encode()).hexdigest()[:8]}"


def canonical_lock_key(path: Path) -> str:
    """Return a canonical intra-process lock key independent of target existence."""
    parent_real = os.path.realpath(os.path.abspath(str(path.parent)))
    if os.name == "nt":
        if parent_real.startswith("\\\\?\\UNC\\"):
            parent_real = "\\\\" + parent_real[8:]
        elif parent_real.startswith("\\\\?\\"):
            parent_real = parent_real[4:]
    joined = os.path.join(parent_real, path.name) if path.name else parent_real
    return os.path.normcase(joined)


_file_lock_key = canonical_lock_key


class FileLock:
    """Cross-process + intra-process lock (msvcrt on Windows, flock elsewhere)."""

    def __init__(self, path: Path, timeout: float = 15.0):
        self.path = path
        self.timeout = timeout
        self._fd = None
        self._active_tlock: threading.Lock | None = None
        key = _file_lock_key(self.path)
        with _THREAD_LOCKS_GUARD:
            self._tlock = _THREAD_LOCKS.setdefault(key, threading.Lock())

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = _file_lock_key(self.path)
        with _THREAD_LOCKS_GUARD:
            tlock = _THREAD_LOCKS.setdefault(key, threading.Lock())
        self._tlock = tlock
        if not tlock.acquire(timeout=self.timeout):
            raise TimeoutError(f"lock timeout: {self.path}")
        self._active_tlock = tlock
        try:
            self._fd = open(self.path, "a+b")
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    self._fd.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(self._fd.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(self._fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if os.fstat(self._fd.fileno()).st_size == 0:
                        self._fd.write(b"0")
                        self._fd.flush()
                    return self
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"lock timeout: {self.path}") from exc
                    time.sleep(0.05)
        except BaseException:
            if self._fd is not None:
                try:
                    self._fd.close()
                except Exception:
                    pass
                self._fd = None
            active = self._active_tlock
            self._active_tlock = None
            if active is not None:
                active.release()
            raise

    def __exit__(self, exc_type, exc, tb):
        fd = self._fd
        self._fd = None
        try:
            if fd is not None:
                fd.seek(0)
                if os.name == "nt":
                    msvcrt.locking(fd.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        finally:
            if fd is not None:
                try:
                    fd.close()
                except Exception:
                    pass
            active = self._active_tlock
            self._active_tlock = None
            if active is not None:
                active.release()


def move_to_recycle_bin(path: str | Path) -> None:
    """Move a file or directory to Windows Recycle Bin via SHFileOperationW.

    Never falls back to permanent deletion (unlink/rmtree). Refuses symlinks
    and Windows junctions.
    """
    import ctypes
    import sys

    target = Path(path)
    if sys.platform != "win32":
        raise OSError("recycle bin not supported on non-Windows platform")
    if target.is_symlink():
        raise OSError(f"refusing to recycle symlink: {target}")
    is_junc = getattr(os.path, "isjunction", None)
    if callable(is_junc) and is_junc(target):
        raise OSError(f"refusing to recycle junction: {target}")
    try:
        lst = os.lstat(target)
    except FileNotFoundError:
        raise FileNotFoundError(str(target)) from None
    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if getattr(lst, "st_file_attributes", 0) & reparse_attr:
        raise OSError(f"refusing to recycle reparse point: {target}")

    import ctypes.wintypes as wt

    class _SHQUERYRBINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("i64Size", ctypes.c_int64), ("i64NumItems", ctypes.c_int64)]

    drive = target.resolve(strict=False).anchor
    if not drive:
        raise OSError(f"cannot determine volume anchor for: {target}")
    info = _SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(_SHQUERYRBINFO)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.SHQueryRecycleBinW.argtypes = [wt.LPCWSTR, ctypes.POINTER(_SHQUERYRBINFO)]
    shell32.SHQueryRecycleBinW.restype = wt.LONG
    if shell32.SHQueryRecycleBinW(drive, ctypes.byref(info)) != 0:
        raise OSError(f"recycle bin unavailable on target volume: {drive}")

    class _SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("wFunc", ctypes.c_uint),
            ("pFrom", ctypes.c_wchar_p),
            ("pTo", ctypes.c_wchar_p),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", ctypes.c_int),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", ctypes.c_wchar_p),
        ]

    op = _SHFILEOPSTRUCTW()
    op.wFunc = 3  # FO_DELETE
    op.pFrom = str(target.resolve()) + "\0\0"
    op.fFlags = 0x0040 | 0x0010 | 0x0004 | 0x0400  # ALLOWUNDO | NOCONFIRMATION | SILENT | NOERRORUI
    rc = shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0 or op.fAnyOperationsAborted:
        raise OSError(f"SHFileOperationW failed rc={rc} aborted={op.fAnyOperationsAborted}")


def clean_iso_timestamp(value: object) -> str | None:
    """Strictly validate an ISO-8601 timestamp with explicit timezone offset or Z."""
    if not isinstance(value, str) or not _ISO_TIMESTAMP_RE.fullmatch(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    return value if parsed.tzinfo is not None else None


def clean_transient(folder: Path) -> None:
    """Delete only exact ephemeral link-bearing attempt files. Never delete media."""
    temp = folder / "tmp" / "capture"
    for file in (folder / "frozen.m3u8", temp / "raw.m3u8", temp / "meta.json", temp / "meta_selected.json"):
        if file.is_file() and file.resolve() == file.absolute():
            file.unlink()
