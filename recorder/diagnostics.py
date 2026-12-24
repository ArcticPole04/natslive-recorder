"""V2 streamlined 3-item environment self-check and redacted support bundle."""
from __future__ import annotations

import os
import platform
import shutil
import sqlite3
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

from .auth import AuthManager, CredentialError
from .db import DB_FILENAME, SCHEMA_VERSION
from .remux import FfmpegTools, find_ffmpeg_tools
from .util import redact, utc_stamp

_GiB = 1024**3
LOW_DISK_WARN_BYTES = 2 * _GiB
LOW_DISK_FAIL_BYTES = _GiB // 2
_PROBE_BYTES = b"natslive-write-probe"
_VALID_STATUSES = frozenset({"ok", "warn", "fail"})

__all__ = [
    "CheckItem",
    "DiagnosticReport",
    "LOW_DISK_FAIL_BYTES",
    "LOW_DISK_WARN_BYTES",
    "format_diagnostic_bundle",
    "run_diagnostics",
]


@dataclass(frozen=True)
class CheckItem:
    key: str
    label: str
    status: str
    summary: str
    hint: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "key": self.key,
            "label": self.label,
            "status": self.status,
            "summary": self.summary,
            "hint": self.hint,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DiagnosticReport:
    ok: bool
    summary: str
    checks: tuple[CheckItem, ...]
    technical: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "summary": self.summary,
            "checks": [item.to_dict() for item in self.checks],
            "technical": dict(self.technical),
        }


def _find_existing_ancestor(path: Path) -> Path | None:
    cur = path
    while True:
        try:
            if cur.exists():
                return cur if cur.is_dir() else None
        except OSError:
            return None
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def _read_db_version(data_dir: Path) -> int | None:
    db_path = data_dir.resolve() / DB_FILENAME
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro&immutable=1", uri=True, timeout=3)
        try:
            row = conn.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row else None
        finally:
            conn.close()
    except (OSError, sqlite3.Error, ValueError):
        return None


def _check_auth(manager: AuthManager, *, harden_acl: bool = True) -> tuple[CheckItem, dict[str, object]]:
    tech: dict[str, object] = {"auth_exists": False, "auth_acl_protected": None}
    if not manager.exists():
        return (
            CheckItem(
                key="auth",
                label="账号凭据",
                status="fail",
                summary="尚未接入账号凭据",
                hint="请点击「账号接入」导入本地凭据",
                detail="missing",
            ),
            tech,
        )

    tech["auth_exists"] = True
    try:
        manager.load(reload=True, harden_acl=harden_acl)
    except (CredentialError, ValueError, TypeError, AttributeError, OSError) as exc:
        return (
            CheckItem(
                key="auth",
                label="账号凭据",
                status="fail",
                summary="账号凭据损坏或无法解析",
                hint="请点击「账号接入」重新导入本地凭据",
                detail=f"load_error={type(exc).__name__}",
            ),
            tech,
        )

    try:
        acl = manager.acl_status()
    except OSError as exc:
        return (
            CheckItem(
                key="auth",
                label="账号凭据",
                status="warn",
                summary="已接入，但无法读取凭据权限状态",
                hint="重新保存凭据或重启应用将自动收紧权限",
                detail=f"acl_error={type(exc).__name__}",
            ),
            tech,
        )

    file_broad = bool(acl.get("file_broad"))
    dir_broad = bool(acl.get("dir_broad"))
    tech["auth_acl_protected"] = not (file_broad or dir_broad)
    if file_broad or dir_broad:
        broad_parts: list[str] = []
        if file_broad:
            broad_parts.append("file")
        if dir_broad:
            broad_parts.append("dir")
        return (
            CheckItem(
                key="auth",
                label="账号凭据",
                status="warn",
                summary="已接入，但凭据权限偏宽",
                hint="重新保存凭据或重启应用将自动收紧权限",
                detail=f"broad_acl={','.join(broad_parts)}",
            ),
            tech,
        )

    return (
        CheckItem(
            key="auth",
            label="账号凭据",
            status="ok",
            summary="已接入且权限受保护",
            hint="",
            detail="valid,acl=protected",
        ),
        tech,
    )


def _check_ffmpeg(tools: FfmpegTools) -> tuple[CheckItem, dict[str, object]]:
    tech: dict[str, object] = {
        "ffmpeg_source": tools.source,
        "ffmpeg_available": bool(tools.ffmpeg),
        "ffprobe_available": bool(tools.ffprobe),
    }
    if tools.available:
        return (
            CheckItem(
                key="ffmpeg",
                label="FFmpeg 封装工具",
                status="ok",
                summary="已就绪，可无损封装 MP4",
                hint="",
                detail=f"source={tools.source}",
            ),
            tech,
        )

    missing: list[str] = []
    if not tools.ffmpeg:
        missing.append("ffmpeg")
    if not tools.ffprobe:
        missing.append("ffprobe")
    return (
        CheckItem(
            key="ffmpeg",
            label="FFmpeg 封装工具",
            status="fail",
            summary=f"缺少必要工具：{', '.join(missing)}",
            hint="请安装 FFmpeg（含 ffprobe）并加入 PATH，或在高级设置中指定路径",
            detail=f"source={tools.source},missing={','.join(missing)}",
        ),
        tech,
    )


def _probe_dir_writable(directory: Path) -> tuple[bool, str]:
    probe_path = directory / f".natslive_probe_{uuid.uuid4().hex}.tmp"
    try:
        with probe_path.open("xb") as fh:
            fh.write(_PROBE_BYTES)
            fh.flush()
        return True, ""
    except OSError as exc:
        return False, type(exc).__name__
    finally:
        try:
            probe_path.unlink(missing_ok=True)
        except OSError:
            pass


def _check_output_dir(
    target_dir: Path,
    *,
    probe_write: bool,
) -> tuple[CheckItem, dict[str, object]]:
    target_exists = target_dir.exists()
    existing = target_dir if target_dir.is_dir() else _find_existing_ancestor(target_dir)
    tech: dict[str, object] = {
        "output_dir": str(target_dir),
        "output_dir_exists": target_exists,
        "output_free_gb": None,
        "output_write_probed": bool(probe_write),
    }

    if existing is None:
        return (
            CheckItem(
                key="output_dir",
                label="成片输出目录",
                status="fail",
                summary="输出目录不可用",
                hint="请在设置中选择有效且可访问的成片输出目录",
                detail="no_existing_ancestor",
            ),
            tech,
        )

    free_bytes: int | None = None
    space_status = "ok"
    space_error = ""
    try:
        usage = shutil.disk_usage(existing)
        free_bytes = int(usage.free)
        tech["output_free_gb"] = round(free_bytes / _GiB, 2)
        if free_bytes < LOW_DISK_FAIL_BYTES:
            space_status = "fail"
        elif free_bytes < LOW_DISK_WARN_BYTES:
            space_status = "warn"
    except OSError as exc:
        space_status = "warn"
        space_error = type(exc).__name__

    writable = True
    write_error = ""
    if probe_write:
        writable, write_error = _probe_dir_writable(existing)

    details: list[str] = [f"exists={target_exists}"]
    if tech["output_free_gb"] is not None:
        details.append(f"free_gb={tech['output_free_gb']:.2f}")
    if space_error:
        details.append(f"disk_error={space_error}")
    if probe_write:
        details.append(f"writable={writable}")
        if write_error:
            details.append(f"write_error={write_error}")
    else:
        details.append("write_probe=skipped")

    if not writable:
        return (
            CheckItem(
                key="output_dir",
                label="成片输出目录",
                status="fail",
                summary="输出目录不可写",
                hint="请检查目录写入权限或更换成片输出目录",
                detail=",".join(details),
            ),
            tech,
        )

    free_gb = tech["output_free_gb"]
    if space_status == "fail" and free_gb is not None:
        return (
            CheckItem(
                key="output_dir",
                label="成片输出目录",
                status="fail",
                summary=f"磁盘剩余空间严重不足（{free_gb:.2f} GB）",
                hint="请清理磁盘空间或更换成片输出目录",
                detail=",".join(details),
            ),
            tech,
        )

    if space_status == "warn":
        if free_gb is not None:
            summary = f"磁盘剩余空间偏低（{free_gb:.2f} GB）"
            hint = "建议预留至少 2 GB 可用空间用于录制与封装"
        else:
            summary = "目录状态异常，无法读取剩余空间"
            hint = "请检查磁盘挂载状态或更换成片输出目录"
        return (
            CheckItem(
                key="output_dir",
                label="成片输出目录",
                status="warn",
                summary=summary,
                hint=hint,
                detail=",".join(details),
            ),
            tech,
        )

    summary = "目录可写且空间充足" if probe_write else "目录就绪且空间充足（未执行写入探测）"
    return (
        CheckItem(
            key="output_dir",
            label="成片输出目录",
            status="ok",
            summary=summary,
            hint="",
            detail=",".join(details),
        ),
        tech,
    )


def run_diagnostics(
    data_dir: str | Path,
    output_dir: str | Path | None = None,
    *,
    configured_ffmpeg: str = "",
    repo_root: str | Path | None = None,
    probe_write: bool = True,
    auth_manager: AuthManager | None = None,
    ffmpeg_tools: FfmpegTools | None = None,
) -> DiagnosticReport:
    """Run the streamlined 3-item V2 environment self-check."""
    resolved_data_dir = Path(data_dir)
    resolved_repo_root = (
        Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[1]
    )
    resolved_output_dir = (
        Path(output_dir) if output_dir is not None else resolved_repo_root / "recordings"
    )
    manager = auth_manager if auth_manager is not None else AuthManager(data_dir=resolved_data_dir)
    tools = (
        ffmpeg_tools
        if ffmpeg_tools is not None
        else find_ffmpeg_tools(configured_ffmpeg, resolved_repo_root)
    )

    auth_item, auth_tech = _check_auth(manager, harden_acl=probe_write)
    ffmpeg_item, ffmpeg_tech = _check_ffmpeg(tools)
    output_item, output_tech = _check_output_dir(
        resolved_output_dir,
        probe_write=probe_write,
    )

    checks = (auth_item, ffmpeg_item, output_item)
    statuses = {c.status for c in checks}
    if not statuses.issubset(_VALID_STATUSES):
        raise ValueError(f"invalid diagnostic status: {statuses - _VALID_STATUSES}")

    has_fail = "fail" in statuses
    has_warn = "warn" in statuses
    ok = not has_fail
    if has_fail:
        overall = "blocked"
    elif has_warn:
        overall = "limited"
    else:
        overall = "ready"

    technical: dict[str, object] = {
        "checked_at": utc_stamp(),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "os": os.name,
        "data_dir": str(resolved_data_dir),
        "schema_version": SCHEMA_VERSION,
        "db_version": _read_db_version(resolved_data_dir),
    }
    technical.update(auth_tech)
    technical.update(ffmpeg_tech)
    technical.update(output_tech)

    return DiagnosticReport(
        ok=ok,
        summary=overall,
        checks=checks,
        technical=technical,
    )


def format_diagnostic_bundle(report: DiagnosticReport) -> str:
    """Render a redacted plain-text diagnostic report suitable for pasting into feedback."""
    lines = [
        "Natslive Recorder V2 诊断报告（已脱敏）",
        f"综合结论: {report.summary} (ok={report.ok})",
        "",
        "[环境自检]",
    ]
    for item in report.checks:
        line = f"- [{item.status.upper()}] {item.label} ({item.key}): {item.summary}"
        lines.append(line)
        if item.hint:
            lines.append(f"  建议: {item.hint}")
        if item.detail:
            lines.append(f"  详情: {item.detail}")

    lines.append("")
    lines.append("[技术信息]")
    for key in sorted(report.technical):
        lines.append(f"- {key}: {report.technical[key]}")

    return redact("\n".join(lines))
