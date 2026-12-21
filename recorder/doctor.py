"""Structured environment diagnostics (F-12b) and nearest-ancestor media directory helper (H-08②)."""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from .credential import inspect_auth_file
from .util import inspect_path_acl_broad_access

ROOT = Path(__file__).resolve().parents[1]
LOW_SPACE_GB = 2.0


def _p(cfg: dict, section: str, key: str, default=None):
    return cfg.get(section, {}).get(key, default)


def _which(name: str) -> bool:
    return shutil.which(name) is not None


def _tools_root() -> tuple[Path, str]:
    raw = os.environ.get("NATSLIVE_TOOLS_ROOT")
    if raw:
        return Path(raw).expanduser().resolve(), "NATSLIVE_TOOLS_ROOT"
    return ROOT, "default:repo_root"


def _tool_path(rel: Any) -> Path:
    path = Path(str(rel))
    if path.is_absolute():
        return path
    return _tools_root()[0] / path


def _resolve_cfg_path(raw: Any, default: str) -> Path:
    val = str(raw if raw is not None else default)
    p = Path(val)
    return p if p.is_absolute() else (ROOT / p)


def nearest_existing_dir(path: str | Path) -> Path | None:
    """Return path itself if it is an existing directory, or its nearest existing ancestor directory.

    If `path` itself already exists as a regular file (not a directory), return None so callers
    surface a conflict instead of silently falling back to the parent directory.
    """
    raw = Path(path)
    try:
        if raw.exists() and not raw.is_dir():
            return None
    except OSError:
        return None
    try:
        cur = raw.resolve(strict=False)
    except OSError:
        cur = raw
    for candidate in (cur, *cur.parents):
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue
    return None


def _probe_exe(cmd: list[str], timeout: float = 5.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        if proc.returncode == 0:
            first = (proc.stdout or proc.stderr or b"").decode("utf-8", "replace").splitlines()
            return True, (first[0][:80] if first else "ok")
        return False, f"exit={proc.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, type(exc).__name__


def _probe_streamlink(sl_dir: Path, timeout: float = 5.0) -> tuple[bool, str]:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(sl_dir) + (os.pathsep + existing_pp if existing_pp else "")
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", "import streamlink; print(getattr(streamlink, '__version__', 'ok'))"],
            env=env,
            capture_output=True,
            timeout=timeout,
        )
        if proc.returncode == 0:
            ver = proc.stdout.decode("utf-8", "replace").strip() or "ok"
            return True, ver
        return False, f"import failed (exit={proc.returncode})"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, type(exc).__name__


def _probe_write_and_hardlink(probe_dir: Path) -> tuple[bool, str]:
    """Test write + same-directory hardlink inside probe_dir; always clean up both temp files."""
    tag = uuid.uuid4().hex
    src = probe_dir / f".natslive_doctor_{tag}.src"
    lnk = probe_dir / f".natslive_doctor_{tag}.lnk"
    try:
        src.write_bytes(b"ok")
        os.link(src, lnk)
        return True, f"writable+hardlink ok ({probe_dir})"
    except PermissionError:
        return False, f"permission denied ({probe_dir})"
    except OSError as exc:
        return False, f"write/hardlink failed ({type(exc).__name__}: {probe_dir})"
    finally:
        for p in (lnk, src):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def _check(name: str, status: str, required: bool, detail: str, hint: str = "") -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "required": required,
        "detail": detail,
        "hint": hint,
    }


def run_doctor(cfg: dict, *, deep: bool = False, check_desktop: bool = False) -> dict[str, Any]:
    """Run structured environment checks.

    - Default (`deep=False`): strictly read-only, 100% compatible with minimal fixtures.
    - Deep (`deep=True`): verifies tool executability, auth_state schema completeness,
      write + same-volume hardlink capability, and optional desktop dependencies.
    """
    troot, tsource = _tools_root()
    checks: list[dict[str, Any]] = []

    # 1. Python version
    py_ok = sys.version_info >= (3, 11)
    checks.append(
        _check(
            "python_version",
            "OK" if py_ok else "FAIL",
            True,
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "" if py_ok else "请安装 Python 3.11 或以上版本。",
        )
    )

    # 2. ffmpeg / ffprobe
    for exe in ("ffmpeg", "ffprobe"):
        found = _which(exe)
        if not found:
            checks.append(_check(exe, "FAIL", True, exe, f"请安装 {exe} 并将其 bin 目录加入 PATH。"))
        elif deep:
            ok, info = _probe_exe([exe, "-version"])
            checks.append(
                _check(
                    exe,
                    "OK" if ok else "FAIL",
                    True,
                    f"{exe} ({info})",
                    "" if ok else f"{exe} 无法正常启动，请检查 PATH 中的可执行文件。",
                )
            )
        else:
            checks.append(_check(exe, "OK", True, exe))

    # 3. streamlink_module
    sl = _tool_path(_p(cfg, "supervisor", "streamlink_pythonpath", ""))
    sl_exists = (sl / "streamlink").is_dir()
    if not sl_exists:
        checks.append(
            _check(
                "streamlink_module",
                "FAIL",
                True,
                str(sl),
                "请配置 recorder/config.toml 中的 streamlink_pythonpath 或 NATSLIVE_TOOLS_ROOT。",
            )
        )
    elif deep:
        ok, info = _probe_streamlink(sl)
        checks.append(
            _check(
                "streamlink_module",
                "OK" if ok else "FAIL",
                True,
                f"{sl} ({info})",
                "" if ok else "streamlink 目录存在但无法导入，请确认模块完整。",
            )
        )
    else:
        checks.append(_check("streamlink_module", "OK", True, str(sl)))

    # 4. n_m3u8dl_exe
    nm = _tool_path(_p(cfg, "supervisor", "n_m3u8dl_exe", ""))
    nm_exists = nm.is_file()
    if not nm_exists:
        checks.append(
            _check(
                "n_m3u8dl_exe",
                "FAIL",
                True,
                str(nm),
                "请配置 recorder/config.toml 中的 n_m3u8dl_exe 或 NATSLIVE_TOOLS_ROOT。",
            )
        )
    elif deep:
        ok, info = _probe_exe([str(nm), "--version"])
        checks.append(
            _check(
                "n_m3u8dl_exe",
                "OK" if ok else "FAIL",
                True,
                f"{nm} ({info})",
                "" if ok else "N_m3u8DL-RE 文件存在但无法执行，请确认可执行文件有效。",
            )
        )
    else:
        checks.append(_check("n_m3u8dl_exe", "OK", True, str(nm)))

    # 5. auth_state (existence + redacted schema check)
    auth = _resolve_cfg_path(_p(cfg, "paths", "auth_state", "private_inputs/auth_state.json"), "private_inputs/auth_state.json")
    auth_info = inspect_auth_file(auth)
    auth_exists = auth.is_file()
    checks.append(
        _check(
            "auth_state",
            "OK" if auth_exists else "FAIL",
            True,
            str(auth),
            "" if auth_exists else "请运行 python -m recorder.cli auth-setup 或在桌面端点击「账号接入」完成配置。",
        )
    )
    schema_ok = auth_info["status"] in ("ready", "expired")
    checks.append(
        _check(
            "auth_state_schema",
            "OK" if schema_ok else ("FAIL" if deep else "WARN"),
            deep,
            f"status={auth_info['status']}",
            "" if schema_ok else "凭据文件缺少 refresh_token/api_key 或无法解析，请重新运行账号接入。",
        )
    )
    if auth_exists:
        try:
            broad, principals = inspect_path_acl_broad_access(auth)
            checks.append(
                _check(
                    "auth_state_acl",
                    "WARN" if broad else "OK",
                    False,
                    f"broad_access={','.join(principals)}" if broad else "restricted",
                    "当前凭据文件仍可被本机其他用户读取或修改，请重新运行 auth-setup 或触发一次凭据加载以自动收紧权限。" if broad else "",
                )
            )
        except OSError as exc:
            checks.append(
                _check(
                    "auth_state_acl",
                    "WARN",
                    False,
                    f"unreadable ({type(exc).__name__})",
                    "无法读取凭据文件权限信息，请手工核对访问控制列表。",
                )
            )
        try:
            dir_broad, dir_principals = inspect_path_acl_broad_access(auth.parent)
            checks.append(
                _check(
                    "auth_state_dir_acl",
                    "WARN" if dir_broad else "OK",
                    False,
                    f"broad_access={','.join(dir_principals)}" if dir_broad else "restricted",
                    "凭据所在目录对普通本机用户组可见或可写（父级若可写存在目录替换风险），建议使用专属目录并收紧目录权限。" if dir_broad else "",
                )
            )
        except OSError as exc:
            checks.append(
                _check(
                    "auth_state_dir_acl",
                    "WARN",
                    False,
                    f"unreadable ({type(exc).__name__})",
                    "无法读取凭据所在目录权限信息，请手工核对访问控制列表。",
                )
            )
        lock_file = auth.with_suffix(auth.suffix + ".refresh.lock")
        if lock_file.exists():
            try:
                lock_broad, lock_principals = inspect_path_acl_broad_access(lock_file)
                if lock_broad:
                    checks.append(
                        _check(
                            "auth_state_lock_acl",
                            "WARN",
                            False,
                            f"broad_access={','.join(lock_principals)}",
                            "凭据锁文件仍对普通本机用户组开放，下次凭据加载或保存时将自动收紧。",
                        )
                    )
            except OSError:
                pass

    # 6. media_root (H-08②) + deep write/hardlink + free space
    media = _resolve_cfg_path(_p(cfg, "paths", "media_root", "media"), "media")
    target_dir = nearest_existing_dir(media)
    if target_dir is None:
        checks.append(
            _check(
                "media_root",
                "FAIL",
                True,
                str(media),
                "媒体目录与现有文件冲突，或其所在磁盘/上级路径不存在。",
            )
        )
    else:
        detail = str(media) if media.is_dir() else f"{media} (将自动创建，当前最近上级目录: {target_dir})"
        checks.append(_check("media_root", "OK", True, detail))
        if deep:
            wl_ok, wl_detail = _probe_write_and_hardlink(target_dir)
            checks.append(
                _check(
                    "media_write_hardlink",
                    "OK" if wl_ok else "FAIL",
                    True,
                    wl_detail,
                    "" if wl_ok else "目标卷不可写或不支持同卷硬链接，请改用本地 NTFS 目录。",
                )
            )
        try:
            free_gb = shutil.disk_usage(target_dir).free / (1024**3)
            low = free_gb < LOW_SPACE_GB
            checks.append(
                _check(
                    "media_free_space",
                    "WARN" if low else "OK",
                    False,
                    f"{free_gb:.1f} GB ({target_dir})",
                    f"剩余空间低于 {LOW_SPACE_GB:.0f} GB，录制可能中断。" if low else "",
                )
            )
        except OSError as exc:
            checks.append(
                _check(
                    "media_free_space",
                    "WARN",
                    False,
                    type(exc).__name__,
                    "无法读取媒体目录磁盘剩余空间。",
                )
            )

    # 7. desktop_deps (optional for CLI -> WARN/limited, never blocks CLI recording)
    if check_desktop or deep:
        missing_mods = [m for m in ("PySide6", "psutil") if importlib.util.find_spec(m) is None]
        checks.append(
            _check(
                "desktop_deps",
                "OK" if not missing_mods else "WARN",
                False,
                "PySide6, psutil" if not missing_mods else f"missing: {', '.join(missing_mods)}",
                "" if not missing_mods else "桌面端需安装依赖：python -m pip install -r requirements.txt",
            )
        )

    has_req_fail = any(c["required"] and c["status"] == "FAIL" for c in checks)
    has_warn = any(c["status"] == "WARN" for c in checks)
    if has_req_fail:
        summary = "blocked"
    elif has_warn:
        summary = "limited"
    else:
        summary = "ready"

    return {
        "ok": not has_req_fail,
        "summary": summary,
        "tools_root": str(troot),
        "tools_source": tsource,
        "deep": bool(deep),
        "checks": checks,
    }
