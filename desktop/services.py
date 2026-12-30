"""Desktop Layer-4 backend gateway: sole adapter from UI layers to recorder.*."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from typing import Any

from recorder.api import SourceClient
from recorder.auth import (
    AuthManager,
    CredentialError,
    CredentialErrorKind,
    default_data_dir,
    describe_credential_error,
    parse_auth_input,
)
from recorder.credential import OFFICIAL_LOGIN_URL
from recorder.db import (
    AppDB,
    DEFAULT_SETTINGS,
    VALID_CONTAINERS,
    VALID_DEFAULT_CAMERAS,
    VALID_GRADES,
    VALID_JOB_STATES,
)
from recorder.diagnostics import format_diagnostic_bundle, run_diagnostics as run_v2_diagnostics
from recorder.naming import ensure_within
from recorder.orchestrator import (
    JobOrchestrator,
    is_known_single_camera_list,
    resolve_effective_cameras,
)
from recorder.remux import describe_continuity, format_media_timestamp
from recorder.util import (
    ProxyConfigError,
    StorageError,
    VALID_PROXY_MODES,
    build_logger,
    close_file_logging,
    configure_rotating_file_logging,
    move_to_recycle_bin,
    normalize_proxy_url,
    redact_error,
    write_json_atomic,
)

QUALITY_CHOICES: tuple[str, ...] = ("best", "1080p", "720p", "480p", "360p")
RUNTIME_PRESETS_S: tuple[int, ...] = (86400, 43200, 28800, 21600, 14400, 7200, 3600, 1800)
PROXY_MODE_CHOICES: tuple[str, ...] = ("system", "none", "custom")

_CAMERA_LABELS: dict[str, str] = {
    "main": "主机位",
    "secondary": "副机位",
    "sub": "副机位",
    "second": "副机位",
}
_GRADE_LABELS: dict[str, str] = {
    "COMPLETE": "完整",
    "USABLE": "可用·含瑕疵",
    "FAILED": "失败",
}
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_is_junction = getattr(os.path, "isjunction", lambda _p: False)
_OUTPUT_ROOTS_FILENAME = "output_roots.json"
_MAX_KNOWN_OUTPUT_ROOTS = 32
_SAFE_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$", re.I)


def _normalize_output_dir(raw: object) -> str:
    """Validate and resolve an output_dir setting value."""
    text = str(raw if raw is not None else "").strip()
    if not text:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError("成片保存目录包含非法控制字符")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ValueError("成片保存目录必须为绝对路径")
    return str(path.resolve())

__all__ = [
    "CredentialError",
    "CredentialErrorKind",
    "DEFAULT_SETTINGS",
    "DesktopBackend",
    "OFFICIAL_LOGIN_URL",
    "PROXY_MODE_CHOICES",
    "ProxyConfigError",
    "QUALITY_CHOICES",
    "RUNTIME_PRESETS_S",
    "StorageError",
    "UserError",
    "VALID_CONTAINERS",
    "VALID_DEFAULT_CAMERAS",
    "VALID_GRADES",
    "VALID_JOB_STATES",
    "VALID_PROXY_MODES",
    "camera_display_label",
    "default_data_dir",
    "describe_continuity",
    "describe_credential_error",
    "episode_archive_state",
    "format_bytes",
    "format_media_timestamp",
    "format_speed",
    "is_episode_ended",
    "is_known_single_camera",
    "normalize_proxy_url",
    "grade_display_label",
    "humanize_error",
    "move_to_recycle_bin",
    "parse_auth_input",
    "redact_error",
    "resolve_effective_cameras",
]


@dataclass(frozen=True)
class UserError:
    """Localized, secret-free, actionable user error representation."""

    summary: str
    suggestion: str
    code: str
    detail: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "summary": self.summary,
            "suggestion": self.suggestion,
            "code": self.code,
            "detail": self.detail,
        }


_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+([1-5][0-9]{2})\b", re.IGNORECASE)
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z_]{3,}|[A-Za-z0-9_-]{8,}|\[REDACTED\]|\[USERINFO_REDACTED\]")


def humanize_error(exc_or_msg: object) -> UserError:
    """Translate raw exceptions or error strings into redacted, actionable Chinese text."""
    detail = redact_error(exc_or_msg, limit=300)
    low = detail.casefold()

    if isinstance(exc_or_msg, CredentialError):
        return UserError(
            summary=describe_credential_error(exc_or_msg),
            suggestion="请打开「账号接入」重新导入或刷新凭据。",
            code=f"AUTH_{exc_or_msg.kind.name}",
            detail=detail,
        )

    if (
        isinstance(exc_or_msg, sqlite3.OperationalError)
        or "readonly database" in low
        or "attempt to write a readonly" in low
    ):
        if "readonly" in low:
            return UserError(
                summary="本地记录暂时无法写入（文件只读或被占用）",
                suggestion="请确认没有重复开启程序，并打开「环境自检」检查数据目录权限。",
                code="DB_READONLY",
                detail=detail,
            )
        if "locked" in low or "busy" in low:
            return UserError(
                summary="本地记录正忙，请稍后重试",
                suggestion="若持续出现，请关闭其他录制实例后重试。",
                code="DB_LOCKED",
                detail=detail,
            )
        return UserError(
            summary="本地记录读写异常",
            suggestion="请打开「环境自检」查看诊断建议并重试。",
            code="DB_ERROR",
            detail=detail,
        )

    if isinstance(exc_or_msg, sqlite3.IntegrityError) or "constraint failed" in low:
        return UserError(
            summary="本地记录存在冲突或重复项",
            suggestion="请刷新列表后重试，无需重复添加相同任务。",
            code="DB_CONFLICT",
            detail=detail,
        )

    if isinstance(exc_or_msg, ProxyConfigError) or (
        "proxy" in low and ("socks" in low or "scheme" in low or "invalid" in low)
    ):
        return UserError(
            summary="代理地址配置无效",
            suggestion="仅支持 HTTP / HTTPS 代理，请在「设置 → 常规 → 网络代理」或系统代理设置中检查。",
            code="PROXY_CONFIG",
            detail=detail,
        )

    if any(kw in low for kw in ("malformed", "corrupt", "not a database")):
        return UserError(
            summary="本地记录文件异常或已损坏",
            suggestion="请打开「环境自检」复制排障报告，或检查磁盘状态。",
            code="DB_CORRUPT",
            detail=detail,
        )

    if isinstance(exc_or_msg, sqlite3.DatabaseError):
        return UserError(
            summary="本地记录读写异常",
            suggestion="请打开「环境自检」查看诊断建议并重试。",
            code="DB_ERROR",
            detail=detail,
        )

    if "invalid episode url port" in low or "invalid episode reference" in low:
        return UserError(
            summary="场次号或链接格式无效",
            suggestion="请输入纯数字场次号或 natslive.jp/episodes/ 链接。",
            code="INVALID_REF",
            detail=detail,
        )

    if "unbound_episode" in low or "episode not found" in low:
        return UserError(
            summary="未找到对应场次或无访问权限",
            suggestion="请核对场次号是否正确，或确认当前账号已登录。",
            code="EPISODE_NOT_FOUND",
            detail=detail,
        )

    if "archive_unavailable" in low:
        return UserError(
            summary="该场次当前无可用回放（未提供或已过保留期）",
            suggestion="官方未开放本场回放或回放已过观看期限，无法补录；可点击「移除异常」清除。",
            code="ARCHIVE_UNAVAILABLE",
            detail=detail,
        )

    if "archive_membership_required" in low:
        return UserError(
            summary="该回放仅限 NATSLIVE Gold 会员观看",
            suggestion="当前账号未开通对应会员权限，开通后可重新检查回放状态或重试补录。",
            code="ARCHIVE_MEMBERSHIP_REQUIRED",
            detail=detail,
        )

    if "archive_not_ready" in low:
        return UserError(
            summary="该场次回放暂未上架",
            suggestion="请稍后重试，或保持任务排队等待系统自动补录。",
            code="ARCHIVE_NOT_READY",
            detail=detail,
        )

    if "episode_cancelled" in low:
        return UserError(
            summary="该场次已被官方取消播出",
            suggestion="无需继续录制，可点击「移除异常」清除该提醒。",
            code="EPISODE_CANCELLED",
            detail=detail,
        )

    if "episode_live_ended" in low:
        return UserError(
            summary="该场直播已结束，无法进行直播录制",
            suggestion="请确认该场次是否开放了回放；如无可用回放可移除此异常提醒。",
            code="EPISODE_LIVE_ENDED",
            detail=detail,
        )

    if "episode_not_started" in low:
        return UserError(
            summary="该场直播尚未开播",
            suggestion="请保持预约状态，系统将在开播前自动开始录制。",
            code="EPISODE_NOT_STARTED",
            detail=detail,
        )

    if "live_stream_unavailable" in low:
        return UserError(
            summary="当前未获取到直播流地址",
            suggestion="直播可能尚未推流或已经结束，请刷新节目状态后再试。",
            code="LIVE_STREAM_UNAVAILABLE",
            detail=detail,
        )

    if "stream_target_not_found" in low:
        return UserError(
            summary="未找到所选机位的视频流",
            suggestion="本场可能仅提供主机位或视频流已下线，请切换机位或重新检查场次状态。",
            code="STREAM_TARGET_NOT_FOUND",
            detail=detail,
        )

    if "job_running" in low:
        return UserError(
            summary="该任务正在录制中，暂不可执行此操作",
            suggestion="请先停止录制后再试。",
            code="JOB_RUNNING",
            detail=detail,
        )

    if "no_camera" in low or "本场未提供副机位" in detail:
        return UserError(
            summary="开播后实测本场未提供副机位",
            suggestion="主机位录制不受影响；确认后可点击「移除异常」清除该提醒。",
            code="NO_CAMERA",
            detail=detail,
        )

    if "recovered_after_crash" in low:
        return UserError(
            summary="上次录制意外中断",
            suggestion="可点击「立即重试」继续录制，或点击「移除异常」忽略。",
            code="RECOVERED_AFTER_CRASH",
            detail=detail,
        )

    if "job_not_retryable" in low:
        return UserError(
            summary="当前任务状态暂不支持重试",
            suggestion="请刷新列表查看最新任务状态。",
            code="JOB_NOT_RETRYABLE",
            detail=detail,
        )

    if "offline_mode" in low:
        return UserError(
            summary="当前为离线预览模式，无法执行联网或写入操作",
            suggestion="正常启动应用后即可使用完整功能。",
            code="OFFLINE_MODE",
            detail=detail,
        )

    http_m = _HTTP_STATUS_RE.search(detail)
    if http_m:
        code_num = int(http_m.group(1))
        if code_num in (401, 403):
            return UserError(
                summary="账号登录状态已过期或未通过校验",
                suggestion="请打开「账号接入」重新导入有效凭据。",
                code=f"HTTP_{code_num}",
                detail=detail,
            )
        if code_num == 429:
            return UserError(
                summary="操作过于频繁，服务端暂时限流",
                suggestion="请等待 1 分钟后再试。",
                code="HTTP_429",
                detail=detail,
            )
        if code_num >= 500:
            return UserError(
                summary="服务暂时繁忙或不可达",
                suggestion="请稍后点击重试，或检查网络与代理设置。",
                code=f"HTTP_{code_num}",
                detail=detail,
            )
        if code_num == 400 and (
            "graphql" in low or "allowlist" in low or "operation rejected" in low
        ):
            return UserError(
                summary="NATSLIVE 服务端接口协议可能已变更（查询被拒）",
                suggestion="请检查是否已有新版客户端更新，或打开「环境自检」导出排障报告反馈。",
                code="GRAPHQL_ALLOWLIST_400",
                detail=detail,
            )
        return UserError(
            summary="请求暂未被服务接受",
            suggestion="请稍后重试；如持续失败，请打开「环境自检」导出排障报告。",
            code=f"HTTP_{code_num}",
            detail=detail,
        )

    if (
        isinstance(exc_or_msg, (TimeoutError, ConnectionError))
        or any(
            kw in low
            for kw in (
                "timed out",
                "timeout",
                "connection reset",
                "connection refused",
                "name or service not known",
                "getaddrinfo failed",
                "network is unreachable",
                "schedule_query_failed",
            )
        )
    ):
        return UserError(
            summary="网络连接异常或服务响应超时",
            suggestion="请检查网络连接与代理设置后点击重试。",
            code="NET_ERROR",
            detail=detail,
        )

    if isinstance(exc_or_msg, (PermissionError, StorageError)) or "permission denied" in low:
        return UserError(
            summary="文件或目录访问权限不足",
            suggestion="请检查成片保存目录权限及磁盘剩余空间。",
            code="STORAGE_ERROR",
            detail=detail,
        )

    if (
        any("\u4e00" <= ch <= "\u9fff" for ch in detail)
        and len(detail) <= 80
        and _ASCII_TOKEN_RE.search(detail) is None
        and not any(ch in detail for ch in ("=", ":", "@", "/", "\\"))
    ):
        return UserError(
            summary=detail,
            suggestion="请核对输入内容后重试。",
            code="OP_ERROR",
            detail=detail,
        )

    return UserError(
        summary="操作未能完成，请稍后重试",
        suggestion="如问题持续出现，请打开「环境自检」复制排障报告。",
        code=type(exc_or_msg).__name__.upper() if isinstance(exc_or_msg, BaseException) else "UNKNOWN_ERROR",
        detail=detail,
    )


def format_bytes(num_bytes: int | None) -> str:
    """Format byte counts into concise human-readable B/KB/MB/GB strings."""
    if num_bytes is None:
        return "0 B"
    val = max(0, int(num_bytes))
    if val < 1024:
        return f"{val} B"
    for unit in ("KB", "MB", "GB", "TB"):
        val_f = val / 1024.0
        if val_f < 1024.0 or unit == "TB":
            return f"{val_f:.1f} {unit}"
        val = val_f  # type: ignore[assignment]
    return f"{num_bytes} B"


def format_speed(bytes_per_sec: float | None) -> str:
    """Format transfer speed in bytes/sec into concise human-readable B/s, KB/s, MB/s."""
    if bytes_per_sec is None or isinstance(bytes_per_sec, bool):
        return ""
    try:
        val = float(bytes_per_sec)
    except (TypeError, ValueError):
        return ""
    if val <= 0.0:
        return ""
    if val < 1024.0:
        return f"{int(round(val))} B/s"
    if val < 1024.0 * 1024.0:
        return f"{val / 1024.0:.1f} KB/s"
    if val < 1024.0 * 1024.0 * 1024.0:
        return f"{val / (1024.0 * 1024.0):.1f} MB/s"
    return f"{val / (1024.0 * 1024.0 * 1024.0):.2f} GB/s"


def is_known_single_camera(ep: dict[str, Any] | None) -> bool:
    """Return True iff episode metadata authoritatively confirms single-camera only."""
    if not isinstance(ep, dict):
        return False
    cams = ep.get("cameras")
    if not isinstance(cams, (list, tuple)):
        return False
    return is_known_single_camera_list(cams)


_NON_RETRYABLE_ERROR_MARKERS = (
    "NO_CAMERA",
    "EPISODE_LIVE_ENDED",
    "EPISODE_CANCELLED",
    "ARCHIVE_UNAVAILABLE",
)


def _is_non_retryable_error(raw_err: str) -> bool:
    up = str(raw_err or "").upper()
    return any(marker in up for marker in _NON_RETRYABLE_ERROR_MARKERS)


def is_episode_ended(ep: dict[str, Any] | None, now_ts: int | float | None = None) -> bool:
    """Authoritative ended check preferring NATSLIVE live_status/is_cancelled over wall clock."""
    if not isinstance(ep, dict):
        return False
    if ep.get("is_cancelled"):
        return True
    if ep.get("is_live"):
        return False
    ls = str(ep.get("live_status") or "").strip().upper()
    if ls == "ENDED":
        return True
    if ls in ("ON_AIR", "SCHEDULED", "PLANNING"):
        return False
    end_ts = ep.get("end_ts")
    if end_ts is None:
        return False
    cur = int(time.time()) if now_ts is None else int(now_ts)
    try:
        return int(end_ts) <= cur
    except (TypeError, ValueError):
        return False


def episode_archive_state(ep: dict[str, Any] | None, now_ts: int | float | None = None) -> str:
    """Return canonical UI/domain archive availability state for an episode.

    Values: 'available' | 'converting' | 'gold_required' | 'unavailable' | 'cancelled' | 'planning' | 'upcoming' | 'live'
    """
    if not isinstance(ep, dict):
        return "unavailable"
    if ep.get("is_cancelled"):
        return "cancelled"
    if ep.get("is_live"):
        return "live"
    ls = str(ep.get("live_status") or "").strip().upper()
    if ls == "PLANNING" and ep.get("start_ts") is None:
        return "planning"
    if not is_episode_ended(ep, now_ts):
        return "upcoming"
    arch_st = str(ep.get("archive_status") or "").strip().lower()
    if arch_st in ("available", "converting", "gold_required", "unavailable"):
        return arch_st
    return "available" if ep.get("has_archive") else "unavailable"


def camera_display_label(camera: str) -> str:
    """Return a concise Chinese display label for a camera role."""
    key = str(camera or "").strip().casefold()
    return _CAMERA_LABELS.get(key, str(camera or ""))


def grade_display_label(grade: str) -> str:
    """Return a human-readable Chinese display label for a recording grade."""
    key = str(grade or "").strip().upper()
    return _GRADE_LABELS.get(key, str(grade or ""))


def _format_quality_label(height: object, fps: object) -> str:
    parts: list[str] = []
    if isinstance(height, (int, float)) and not isinstance(height, bool) and height > 0:
        parts.append(f"{int(round(height))}p")
    if isinstance(fps, (int, float)) and not isinstance(fps, bool) and fps > 0:
        fps_int = int(round(fps))
        fps_text = f"{fps_int}fps" if abs(fps - fps_int) < 0.05 else f"{fps:.1f}fps"
        parts.append(fps_text)
    return " · ".join(parts) if parts else "未知画质"


def _is_link_or_reparse(path: Path) -> bool:
    try:
        if path.is_symlink() or _is_junction(path):
            return True
        lst = os.lstat(path)
        if getattr(lst, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


class DesktopBackend:
    """Single V2 backend controller backing the thin PySide6 desktop UI.

    Production mode owns AppDB + AuthManager + SourceClient + JobOrchestrator
    and runs silent V1 migration & crash recovery on startup.
    Offline preview mode owns ONLY an isolated temp AppDB seeded with
    illustrative episodes and NEVER touches real credentials, network, or disk.
    """

    def __init__(
        self,
        data_dir: str | Path,
        *,
        offline: bool = False,
        repo_root: str | Path | None = None,
        source: SourceClient | None = None,
        orchestrator: JobOrchestrator | None = None,
        auth: AuthManager | None = None,
        recycle_fn: Callable[[Path], None] = move_to_recycle_bin,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.offline = bool(offline)
        self.repo_root = (
            Path(repo_root).resolve()
            if repo_root is not None
            else Path(__file__).resolve().parents[1]
        )
        self._recycle_fn = recycle_fn
        self._clock = clock
        self.log = build_logger("desktop.services")

        self._state_lock = threading.Lock()
        self._closing = False
        self._events: deque[dict[str, Any]] = deque(maxlen=512)
        self._syncing = False
        self._sync_error = ""
        self._last_sync_at: float | None = None
        self._sync_thread: threading.Thread | None = None

        self.db = AppDB(self.data_dir)
        try:
            self.db.pin_connection()
            self._output_roots_path = self.data_dir / _OUTPUT_ROOTS_FILENAME
            self._known_output_roots: list[str] = self._load_output_roots()
            self._proxy_mode: str = str(self.db.get_setting("proxy_mode", "system") or "system").strip()
            self._proxy_url: str = str(self.db.get_setting("proxy_url", "") or "").strip()
            self.auth: AuthManager | None = None
            self.source: SourceClient | None = None
            self.orchestrator: JobOrchestrator | None = None

            if not self.offline:
                self.auth = (
                    auth
                    if auth is not None
                    else AuthManager(self.data_dir, proxy_provider=self._current_proxy_config)
                )
                self.source = (
                    source
                    if source is not None
                    else SourceClient(tokens=self.auth, proxy_provider=self._current_proxy_config)
                )
                self.orchestrator = (
                    orchestrator
                    if orchestrator is not None
                    else JobOrchestrator(
                        self.db,
                        self.source,
                        repo_root=self.repo_root,
                        recycle_fn=recycle_fn,
                        clock=clock,
                        on_update=self._on_orchestrator_event,
                    )
                )
                try:
                    configure_rotating_file_logging(
                        self.data_dir / "logs" / "desktop.log",
                        owner=self,
                    )
                except OSError as exc:
                    self.log.warning("failed to configure rotating file logging: %s", redact_error(exc))
                try:
                    self.db.migrate_from_v1(self.repo_root)
                except Exception as exc:
                    self.log.warning("V1 migration skipped due to error: %s", redact_error(exc))
                try:
                    self.orchestrator.startup_recovery()
                except Exception as exc:
                    self.log.warning("startup recovery skipped due to error: %s", redact_error(exc))
            self._remember_output_root(self.output_dir())
        except BaseException:
            self.db.close()
            close_file_logging(owner=self)
            raise

    def _on_orchestrator_event(self, payload: dict[str, Any]) -> None:
        if isinstance(payload, dict):
            self._push_event(dict(payload))

    def _current_proxy_config(self) -> tuple[str, str]:
        with self._state_lock:
            return self._proxy_mode, self._proxy_url

    def _push_event(self, payload: dict[str, Any]) -> None:
        with self._state_lock:
            if self._closing:
                return
            self._events.append(payload)

    def _require_online(self) -> None:
        if self.offline:
            raise RuntimeError("OFFLINE_MODE")

    def _require_open(self) -> None:
        with self._state_lock:
            if self._closing:
                raise RuntimeError("BACKEND_CLOSED")

    def _load_output_roots(self) -> list[str]:
        if not self._output_roots_path.is_file():
            return []
        try:
            raw = json.loads(self._output_roots_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return []
        items = raw.get("roots") if isinstance(raw, dict) else raw if isinstance(raw, list) else []
        if not isinstance(items, list):
            return []
        roots: list[str] = []
        seen: set[str] = set()
        for entry in items:
            try:
                norm = _normalize_output_dir(entry)
            except (ValueError, OSError):
                continue
            if not norm:
                continue
            key = os.path.normcase(norm)
            if key in seen:
                continue
            seen.add(key)
            roots.append(norm)
            if len(roots) >= _MAX_KNOWN_OUTPUT_ROOTS:
                break
        return roots

    def _remember_output_root(self, *roots: Path | str) -> None:
        to_persist: list[str] | None = None
        with self._state_lock:
            merged: list[str] = []
            seen: set[str] = set()
            for candidate in (*roots, *self._known_output_roots):
                try:
                    norm = _normalize_output_dir(candidate)
                except (ValueError, OSError):
                    continue
                if not norm:
                    continue
                key = os.path.normcase(norm)
                if key in seen:
                    continue
                seen.add(key)
                merged.append(norm)
                if len(merged) >= _MAX_KNOWN_OUTPUT_ROOTS:
                    break
            if merged != self._known_output_roots or not self._output_roots_path.exists():
                self._known_output_roots = merged
                to_persist = list(merged)
        if to_persist is not None:
            try:
                write_json_atomic(self._output_roots_path, {"roots": to_persist})
            except (OSError, StorageError) as exc:
                self.log.warning("failed to persist output_roots.json: %s", redact_error(exc))

    def known_output_roots(self) -> list[Path]:
        """Return current and historical known output root directories (deduplicated)."""
        current = self.output_dir().resolve()
        with self._state_lock:
            historical = list(self._known_output_roots)
        result: list[Path] = []
        seen: set[str] = set()
        for entry in (str(current), *historical):
            key = os.path.normcase(entry)
            if key in seen:
                continue
            seen.add(key)
            result.append(Path(entry))
        return result

    # ── Preview seeding ───────────────────────────────────────────────────

    def seed_preview(self, now: int | None = None) -> None:
        """Seed isolated offline AppDB with illustrative episodes for --preview."""
        if not self.offline:
            raise RuntimeError("seed_preview is only allowed in offline preview mode")
        base_ts = int(self._clock() if now is None else now)
        samples = [
            {
                "eid": "900001",
                "gid": "gid-900001",
                "title": "【生放送】深夜の特別キッチン（プレビュー）",
                "program_id": "prog-kitchen",
                "series": "深夜の特別キッチン",
                "cast": "佐藤あおい・高橋はるか",
                "description": "雙機位ライブ配信のプレビュー用サンプル番組です。",
                "start_ts": base_ts - 900,
                "end_ts": base_ts + 2700,
                "is_live": True,
                "cameras": ["main", "secondary"],
                "has_archive": False,
            },
            {
                "eid": "900002",
                "gid": "gid-900002",
                "title": "週末ベーカリー Vol.12",
                "program_id": "prog-bakery",
                "series": "週末ベーカリー",
                "cast": "鈴木さくら",
                "description": "予約済み番組のサンプルです。",
                "start_ts": base_ts + 3600,
                "end_ts": base_ts + 7200,
                "is_live": False,
                "cameras": ["main"],
                "has_archive": False,
            },
            {
                "eid": "900003",
                "gid": "gid-900003",
                "title": "スパイス研究部 #08（2カメラ）",
                "program_id": "prog-spice",
                "series": "スパイス研究部",
                "cast": "田中れん・中村みお",
                "description": "複数アングル対応の予定番組です。",
                "start_ts": base_ts + 10800,
                "end_ts": base_ts + 14400,
                "is_live": False,
                "cameras": ["main", "secondary"],
                "has_archive": False,
            },
            {
                "eid": "900004",
                "gid": "gid-900004",
                "title": "おうちカフェ時間 第5回",
                "program_id": "prog-cafe",
                "series": "おうちカフェ時間",
                "cast": "伊藤ゆい",
                "description": "アーカイブ視聴イメージ用サンプル。",
                "start_ts": base_ts - 86400,
                "end_ts": base_ts - 82800,
                "is_live": False,
                "cameras": ["main"],
                "has_archive": True,
            },
            {
                "eid": "900005",
                "gid": "gid-900005",
                "title": "季節の和菓子づくり",
                "program_id": "prog-wagashi",
                "series": "和菓子サロン",
                "cast": "渡辺りん",
                "description": "今後の配信スケジュールサンプルです。",
                "start_ts": base_ts + 86400,
                "end_ts": base_ts + 90000,
                "is_live": False,
                "cameras": ["main"],
                "has_archive": False,
            },
            {
                "eid": "900006",
                "gid": "gid-900006",
                "title": "ゲスト対談スペシャル",
                "program_id": "prog-talk",
                "series": "深夜の特別キッチン",
                "cast": "佐藤あおい・山田そら",
                "description": "同シリーズ別エピソードのプレビュー。",
                "start_ts": base_ts + 172800,
                "end_ts": base_ts + 176400,
                "is_live": False,
                "cameras": ["main", "secondary"],
                "has_archive": False,
            },
            {
                "eid": "900007",
                "gid": "gid-900007",
                "title": "スパイス研究部 #07（過去回アーカイブ）",
                "program_id": "prog-spice",
                "series": "スパイス研究部",
                "cast": "田中れん・中村みお",
                "description": "2カメラ対応の過去回アーカイブサンプルです。",
                "start_ts": base_ts - 172800,
                "end_ts": base_ts - 169200,
                "is_live": False,
                "cameras": ["main", "secondary"],
                "has_archive": True,
            },
        ]
        self.db.upsert_episodes(samples)
        for ep in samples:
            self.db.upsert_program(ep["program_id"], ep["series"], ep["cast"])
        self.db.upsert_job("900002", camera="main", mode="live", state="BOOKED", important=True)
        self.db.upsert_job("900003", camera="main", mode="live", state="BOOKED")
        self.db.upsert_job("900003", camera="secondary", mode="live", state="BOOKED")
        self.db.set_settings({"follows": ["佐藤あおい", "鈴木さくら"], "starred_eids": ["900002"]})
        self.db.add_notice(
            "info",
            "离线预览模式已就绪",
            "当前展示为隔离的演示数据，不会访问真实账号、网络或输出目录。",
        )

    # ── Background schedule sync & scheduler driving ──────────────────────

    def refresh_schedule_async(self, *, enrich_public: bool = True) -> bool:
        """Kick off a single-flight background schedule sync. Returns False if skipped."""
        if self.offline or self.orchestrator is None:
            return False
        with self._state_lock:
            if self._closing or self._syncing:
                return False
            self._syncing = True
            self._sync_error = ""

        orch = self.orchestrator

        def _worker() -> None:
            with self._state_lock:
                if self._closing:
                    self._syncing = False
                    self._sync_thread = None
                    return
            error_text = ""
            try:
                orch.sync_schedule(enrich_public=enrich_public)
            except Exception as exc:
                error_text = redact_error(exc)
                user_err = humanize_error(exc)
                with self._state_lock:
                    closing = self._closing
                if not closing:
                    self.log.warning("background schedule sync failed: %s", error_text)
                    try:
                        notice_title = "刷新节目表失败"
                        notice_body = f"{user_err.summary}。{user_err.suggestion}（{user_err.code}）"
                        recent = self.db.list_notices(limit=1)
                        is_dup = bool(
                            recent
                            and not recent[0].get("read")
                            and recent[0].get("title") == notice_title
                            and recent[0].get("body") == notice_body
                        )
                        if not is_dup:
                            self.db.add_notice("error", notice_title, notice_body)
                    except Exception as notice_exc:
                        self.log.warning("failed to record sync error notice: %s", redact_error(notice_exc))
            finally:
                finished_at = float(self._clock())
                with self._state_lock:
                    self._syncing = False
                    self._sync_thread = None
                    if not self._closing:
                        self._sync_error = error_text
                        if not error_text:
                            self._last_sync_at = finished_at
                        self._events.append(
                            {
                                "event": "sync_error" if error_text else "sync_done",
                                "error": error_text,
                                "at": finished_at,
                            }
                        )

        thread = threading.Thread(
            target=_worker,
            name="natslive-schedule-sync",
            daemon=True,
        )
        with self._state_lock:
            if self._closing:
                self._syncing = False
                return False
            self._sync_thread = thread
        thread.start()
        return True

    def tick(self) -> list[str]:
        if self.offline or self.orchestrator is None:
            return []
        with self._state_lock:
            if self._closing:
                return []
        return self.orchestrator.tick()

    def drain_events(self) -> list[dict[str, Any]]:
        with self._state_lock:
            items = list(self._events)
            self._events.clear()
            return items

    def has_pending_work(self) -> bool:
        return bool(self.db.list_jobs(states=("BOOKED", "RUNNING", "HEALING_WAIT")))

    def power_schedule_state(
        self,
        *,
        imminent_window_s: int = 900,
        wake_lead_s: int = 180,
    ) -> tuple[bool, int | None]:
        """Return (keep_awake_now, next_wake_epoch) based on active/booked jobs."""
        now = float(self._clock())
        active_jobs = self.db.list_jobs(states=("BOOKED", "RUNNING", "HEALING_WAIT"))
        if not active_jobs:
            return False, None
        keep_awake_now = False
        next_wake: int | None = None
        ep_cache: dict[str, dict[str, Any] | None] = {}
        for job in active_jobs:
            state = str(job.get("state") or "")
            if state in ("RUNNING", "HEALING_WAIT"):
                keep_awake_now = True
                continue
            if str(job.get("mode") or "") == "vod":
                keep_awake_now = True
                continue
            eid = str(job.get("eid") or "")
            if eid not in ep_cache:
                ep_cache[eid] = self.db.get_episode(eid)
            ep = ep_cache[eid]
            if ep is None:
                continue
            start_ts = ep.get("start_ts")
            if bool(ep.get("is_live")) or (
                start_ts is not None and float(start_ts) <= now + imminent_window_s
            ):
                keep_awake_now = True
            elif start_ts is not None:
                wake_ts = max(int(now) + 30, int(start_ts) - int(wake_lead_s))
                if next_wake is None or wake_ts < next_wake:
                    next_wake = wake_ts
        return keep_awake_now, next_wake

    def active_streams(self) -> list[object]:
        if self.offline or self.orchestrator is None:
            return []
        return list(self.orchestrator.active_watch_streams())

    def shutdown(self) -> None:
        with self._state_lock:
            self._closing = True
            sync_thread = self._sync_thread
        if self.orchestrator is not None and hasattr(self.orchestrator, "request_stop"):
            try:
                self.orchestrator.request_stop()
            except Exception as exc:
                self.log.warning("orchestrator.request_stop failed: %s", redact_error(exc))
        if self.source is not None:
            try:
                self.source.close()
            except Exception as exc:
                self.log.warning("source.close failed: %s", redact_error(exc))
        if sync_thread is not None and sync_thread.is_alive():
            sync_thread.join(timeout=5.0)
        if sync_thread is not None and not sync_thread.is_alive():
            with self._state_lock:
                if self._sync_thread is sync_thread:
                    self._sync_thread = None
        if self.orchestrator is not None:
            try:
                self.orchestrator.shutdown()
            except Exception as exc:
                self.log.warning("orchestrator.shutdown failed: %s", redact_error(exc))
        self.db.close()
        close_file_logging(owner=self)

    # ── Paths, snapshot & human-readable library ──────────────────────────

    def output_dir(self) -> Path:
        if self.offline or self.orchestrator is None:
            return (self.data_dir / "preview_recordings").resolve()
        return self.orchestrator.output_dir()

    def snapshot(self, *, active_streams: list[object] | None = None) -> dict[str, Any]:
        settings = self.db.get_all_settings()
        episodes = self.db.list_episodes()
        jobs = self.db.list_jobs()
        job_eid_map = {
            str(j["job_id"]): str(j["eid"])
            for j in jobs
            if j.get("job_id") and j.get("eid")
        }
        artifacts = self.db.list_artifacts(active_only=True)
        notices = [
            {**n, "eid": n.get("eid") or job_eid_map.get(str(n.get("job_id") or ""), "")}
            for n in self.db.list_notices(limit=100)
        ]
        unread_notices = sum(1 for n in notices if not n.get("read"))
        auth_info = self.auth_status()
        streams = self.active_streams() if active_streams is None else list(active_streams)
        with self._state_lock:
            syncing = self._syncing
            sync_error = self._sync_error
            last_sync_at = self._last_sync_at
        return {
            "offline": self.offline,
            "settings": settings,
            "episodes": episodes,
            "jobs": jobs,
            "artifacts": artifacts,
            "notices": notices,
            "unread_notices": unread_notices,
            "active_streams": streams,
            "output_dir": str(self.output_dir()),
            "auth_exists": bool(auth_info.get("exists")),
            "auth_acl_warn": bool(auth_info.get("file_broad") or auth_info.get("dir_broad")),
            "syncing": syncing,
            "sync_error": sync_error,
            "sync_error_user": humanize_error(sync_error).as_dict() if sync_error else None,
            "last_sync_at": last_sync_at,
        }

    def _load_programs_map(self) -> dict[str, dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute("SELECT * FROM programs").fetchall()
        return {str(row["program_id"]): dict(row) for row in rows}

    def list_library_items(
        self,
        *,
        artifacts: list[dict[str, Any]] | None = None,
        episodes: list[dict[str, Any]] | None = None,
        jobs: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Assemble a fully human-readable list of active recorded artifacts."""
        art_list = self.db.list_artifacts(active_only=True) if artifacts is None else list(artifacts)
        if not art_list:
            return []
        ep_list = self.db.list_episodes() if episodes is None else episodes
        job_list = self.db.list_jobs() if jobs is None else jobs
        episodes_map = {str(ep["eid"]): ep for ep in ep_list}
        jobs_map = {str(job["job_id"]): job for job in job_list}
        programs_map = self._load_programs_map()

        items: list[dict[str, Any]] = []
        for art in art_list:
            eid = str(art.get("eid") or "")
            job_id = str(art.get("job_id") or "")
            ep = episodes_map.get(eid) or {}
            job = jobs_map.get(job_id) or {}
            program_id = str(ep.get("program_id") or "")
            prog = programs_map.get(program_id) or {}
            series = str(
                prog.get("custom_folder_name")
                or prog.get("canonical_name")
                or ep.get("series")
                or "单期节目"
            )
            title = str(ep.get("title") or f"节目 {eid}")
            camera = str(art.get("camera") or "main")
            grade = str(art.get("grade") or "FAILED")
            bytes_size = int(art.get("bytes") or 0)
            file_path_str = str(art.get("file_path") or "")
            exists = False
            if file_path_str:
                try:
                    exists = Path(file_path_str).is_file()
                except OSError:
                    exists = False
            try:
                continuity = describe_continuity(art)
            except Exception as exc:
                self.log.warning("describe_continuity fallback for artifact %s: %s", art.get("artifact_id"), redact_error(exc))
                continuity = {
                    "user_summary": str(art.get("note") or "成片已就绪。"),
                    "gap_rows": [],
                    "technical_text": "",
                    "has_technical": False,
                }
            items.append(
                {
                    "artifact_id": str(art.get("artifact_id") or ""),
                    "job_id": job_id,
                    "eid": eid,
                    "series": series,
                    "title": title,
                    "camera": camera,
                    "camera_label": camera_display_label(camera),
                    "mode": str(art.get("mode") or "live"),
                    "grade": grade,
                    "grade_label": grade_display_label(grade),
                    "quality_label": _format_quality_label(art.get("height"), art.get("fps")),
                    "duration_s": art.get("duration_s"),
                    "bytes": bytes_size,
                    "size_label": format_bytes(bytes_size),
                    "file_path": file_path_str,
                    "exists": exists,
                    "container": str(art.get("container") or "mp4"),
                    "note": str(art.get("note") or ""),
                    "continuity": continuity,
                    "continuity_summary": str(continuity.get("user_summary") or ""),
                    "continuity_gaps": list(continuity.get("gap_rows") or ()),
                    "continuity_technical": str(continuity.get("technical_text") or ""),
                    "has_continuity_technical": bool(continuity.get("has_technical")),
                    "episode_start_ts": ep.get("start_ts"),
                    "has_archive": bool(ep.get("has_archive")),
                    "created_at": str(art.get("created_at") or ""),
                    "is_active_job": job.get("state") == "RUNNING",
                }
            )
        items.sort(key=lambda item: (item["created_at"], item["artifact_id"]), reverse=True)
        return items

    def list_task_items(
        self,
        *,
        jobs: list[dict[str, Any]] | None = None,
        episodes: list[dict[str, Any]] | None = None,
        active_streams: list[object] | None = None,
    ) -> list[dict[str, Any]]:
        """Assemble job-granularity task hub views split into active/scheduled/queued/attention."""
        now_ts = float(self._clock())
        job_list = self.db.list_jobs() if jobs is None else jobs
        ep_list = self.db.list_episodes() if episodes is None else episodes
        stream_list = self.active_streams() if active_streams is None else active_streams
        episodes_map = {str(ep["eid"]): ep for ep in ep_list}
        active_by_job = {
            str(getattr(view, "job_id", "") or ""): view
            for view in stream_list
            if getattr(view, "job_id", "")
        }

        buckets: dict[str, list[dict[str, Any]]] = {
            "active": [],
            "scheduled": [],
            "queued": [],
            "attention": [],
        }

        for job in job_list:
            state = str(job.get("state") or "")
            mode = str(job.get("mode") or "live").lower()
            if state == "RUNNING":
                bucket = "active"
            elif state == "HEALING_WAIT" or (state == "BOOKED" and mode == "live"):
                bucket = "scheduled"
            elif state == "BOOKED" and mode == "vod":
                bucket = "queued"
            elif state in ("FAILED", "INTERRUPTED"):
                bucket = "attention"
            else:
                continue

            job_id = str(job.get("job_id") or "")
            eid = str(job.get("eid") or "")
            ep = episodes_map.get(eid) or {}
            camera = str(job.get("camera") or "main")
            cam_label = camera_display_label(camera)
            mode_label = "回放补录" if mode == "vod" else "直播录制"
            title = str(ep.get("title") or f"节目 {eid}")
            series = str(ep.get("series") or "单期节目")
            cast_name = str(ep.get("cast_name") or ep.get("cast") or "")
            start_ts = ep.get("start_ts")

            live_view = active_by_job.get(job_id)
            bytes_written = int(getattr(live_view, "bytes_written", 0) or 0) if live_view else 0
            segments_written = int(getattr(live_view, "segments_written", 0) or 0) if live_view else 0
            resumed_segments = max(0, int(getattr(live_view, "resumed_segments", 0) or 0)) if live_view else 0
            raw_seg_total = getattr(live_view, "segments_total", None) if live_view else None
            segments_total = (
                int(raw_seg_total)
                if isinstance(raw_seg_total, int) and not isinstance(raw_seg_total, bool) and raw_seg_total > 0
                else None
            )
            duration_s = float(getattr(live_view, "duration_s", 0.0) or 0.0) if live_view else 0.0
            expected_duration_s = (
                float(getattr(live_view, "expected_duration_s", 0.0) or 0.0) if live_view else 0.0
            )
            speed_bps = float(getattr(live_view, "speed_bps", 0.0) or 0.0) if live_view else 0.0
            reconnects = int(getattr(live_view, "reconnects", 0) or 0) if live_view else 0
            started_at = float(getattr(live_view, "started_at", 0.0) or 0.0) if live_view else 0.0

            progress_pct: float | None = None
            eta_s: float | None = None
            if mode == "vod" and segments_total and segments_total > 0:
                progress_pct = round(min(100.0, max(0.0, (segments_written / segments_total) * 100.0)), 1)
                written_this_run = max(0, segments_written - resumed_segments)
                if (
                    written_this_run > 0
                    and started_at > 0
                    and now_ts > started_at
                    and segments_written < segments_total
                ):
                    elapsed = now_ts - started_at
                    rate_seg = written_this_run / elapsed
                    if rate_seg > 0:
                        eta_s = max(0.0, (segments_total - segments_written) / rate_seg)

            next_retry_at = job.get("next_retry_at")
            retry_in_s: int | None = None
            if state == "HEALING_WAIT" and isinstance(next_retry_at, (int, float)):
                retry_in_s = max(0, int(round(float(next_retry_at) - now_ts)))

            if state == "RUNNING":
                status_label = "补录中" if mode == "vod" else "录制中"
            elif state == "HEALING_WAIT":
                status_label = "等待回放补全"
            elif state == "BOOKED":
                status_label = "等待补录" if mode == "vod" else "已预约"
            elif state == "INTERRUPTED":
                status_label = "已中断"
            else:
                status_label = "失败"

            raw_err = str(job.get("last_error") or "").strip()
            if raw_err:
                uerr = humanize_error(raw_err)
                err_summary = uerr.summary
                err_suggestion = uerr.suggestion
                err_detail = uerr.detail
            else:
                err_summary = ""
                err_suggestion = ""
                err_detail = ""

            buckets[bucket].append(
                {
                    "job_id": job_id,
                    "eid": eid,
                    "title": title,
                    "series": series,
                    "cast_name": cast_name,
                    "camera": camera,
                    "camera_label": cam_label,
                    "mode": mode,
                    "mode_label": mode_label,
                    "state": state,
                    "bucket": bucket,
                    "status_label": status_label,
                    "start_ts": start_ts,
                    "important": bool(job.get("important")),
                    "auto_replay": bool(job.get("auto_replay", True)),
                    "quality_override": job.get("quality_override"),
                    "max_runtime_override": job.get("max_runtime_override"),
                    "retries": int(job.get("retries") or 0),
                    "next_retry_at": next_retry_at,
                    "retry_in_s": retry_in_s,
                    "bytes_written": bytes_written,
                    "size_label": format_bytes(bytes_written) if bytes_written > 0 else "0 B",
                    "segments_written": segments_written,
                    "segments_total": segments_total,
                    "progress_pct": progress_pct,
                    "duration_s": duration_s,
                    "expected_duration_s": expected_duration_s,
                    "speed_bps": speed_bps,
                    "speed_label": format_speed(speed_bps),
                    "eta_s": eta_s,
                    "reconnects": reconnects,
                    "started_at": started_at,
                    "last_error": raw_err,
                    "error_summary": err_summary,
                    "error_suggestion": err_suggestion,
                    "error_detail": err_detail,
                    "created_at": str(job.get("created_at") or ""),
                    "updated_at": str(job.get("updated_at") or ""),
                    "queue_position": None,
                    "can_retry": state in ("FAILED", "INTERRUPTED") and not _is_non_retryable_error(raw_err),
                    "can_dismiss": state in ("FAILED", "INTERRUPTED"),
                    "can_cancel": state in ("BOOKED", "RUNNING", "HEALING_WAIT"),
                    "can_watch": state == "RUNNING" and live_view is not None,
                }
            )

        buckets["active"].sort(key=lambda t: (float(t["started_at"] or 0.0), t["job_id"]))
        buckets["scheduled"].sort(
            key=lambda t: (
                0 if t["state"] == "HEALING_WAIT" else 1,
                float(t["next_retry_at"]) if t["state"] == "HEALING_WAIT" and t["next_retry_at"] is not None else float(t["start_ts"] or 0),
                t["job_id"],
            )
        )
        buckets["queued"].sort(
            key=lambda t: (
                0 if t["important"] else 1,
                0 if t["camera"] == "main" else 1,
                t["created_at"],
                t["job_id"],
            )
        )
        for idx, item in enumerate(buckets["queued"], start=1):
            item["queue_position"] = idx
        buckets["attention"].sort(key=lambda t: (t["updated_at"], t["job_id"]), reverse=True)

        return [
            *buckets["active"],
            *buckets["scheduled"],
            *buckets["queued"],
            *buckets["attention"],
        ]

    def resolve_notice_location(
        self,
        notice: dict[str, Any] | None,
        *,
        jobs_by_id: dict[str, dict[str, Any]] | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        episodes_by_eid: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve an inspectable local directory for a job/episode notice.

        Returns `{"folder": Path, "file": Path | None, "kind": str, "label": str}`
        or `None` for non-download notices or when no matching directory exists.
        """
        if not isinstance(notice, dict):
            return None
        job_id = str(notice.get("job_id") or "").strip()
        eid = str(notice.get("eid") or "").strip()
        if not job_id and not eid:
            return None

        if job_id:
            job = jobs_by_id.get(job_id) if jobs_by_id is not None else self.db.get_job(job_id)
        else:
            job = None
        if not eid and job is not None:
            eid = str(job.get("eid") or "").strip()
        job_state = str(job.get("state") or "").upper() if job is not None else ""

        def _find_staging() -> dict[str, Any] | None:
            if not job_id or not _SAFE_JOB_ID_RE.fullmatch(job_id):
                return None
            out_roots = [self.output_dir()]
            for root in self.known_output_roots():
                if root not in out_roots:
                    out_roots.append(root)
            for root in out_roots:
                staging_dir = root / ".natslive_staging"
                if _is_link_or_reparse(staging_dir) or not staging_dir.is_dir():
                    continue
                for suffix in (".ts", ".resume.json"):
                    cand = staging_dir / f"{job_id}{suffix}"
                    if _is_link_or_reparse(cand) or not cand.is_file():
                        continue
                    try:
                        ensure_within(staging_dir, cand)
                    except ValueError:
                        continue
                    return {
                        "folder": staging_dir,
                        "file": cand,
                        "kind": "staging",
                        "label": "打开下载缓存目录",
                    }
            return None

        def _find_artifact() -> dict[str, Any] | None:
            candidates: list[dict[str, Any]] = []
            if artifacts is not None:
                if job_id:
                    candidates.extend(
                        reversed(
                            [a for a in artifacts if str(a.get("job_id") or "") == job_id]
                        )
                    )
                if eid:
                    candidates.extend(
                        reversed(
                            [a for a in artifacts if str(a.get("eid") or "") == eid]
                        )
                    )
            else:
                if job_id:
                    candidates.extend(
                        reversed(self.db.list_artifacts(job_id=job_id, active_only=True))
                    )
                    candidates.extend(
                        reversed(self.db.list_artifacts(job_id=job_id, active_only=False))
                    )
                if eid:
                    candidates.extend(
                        reversed(self.db.list_artifacts(eid=eid, active_only=True))
                    )
            seen_ids: set[str] = set()
            for art in candidates:
                art_id = str(art.get("artifact_id") or "")
                if art_id and art_id in seen_ids:
                    continue
                if art_id:
                    seen_ids.add(art_id)
                raw_fp = str(art.get("file_path") or "").strip()
                if not raw_fp:
                    continue
                fp = Path(raw_fp)
                try:
                    if (
                        not _is_link_or_reparse(fp)
                        and fp.is_file()
                        and not _is_link_or_reparse(fp.parent)
                    ):
                        return {
                            "folder": fp.parent,
                            "file": fp,
                            "kind": "artifact",
                            "label": "打开所在文件夹",
                        }
                    if not _is_link_or_reparse(fp.parent) and fp.parent.is_dir():
                        return {
                            "folder": fp.parent,
                            "file": None,
                            "kind": "artifact",
                            "label": "打开所在文件夹",
                        }
                except OSError:
                    continue
            return None

        # For cancelled/failed/interrupted/active jobs, prioritize staging cache so
        # users inspecting a failed or cancelled download land directly on partial files.
        if job_state and job_state != "DONE":
            found = _find_staging() or _find_artifact()
        else:
            found = _find_artifact() or _find_staging()
        if found is not None:
            return found

        out_dir = self.output_dir()
        if eid:
            ep = (
                episodes_by_eid.get(eid)
                if episodes_by_eid is not None
                else self.db.get_episode(eid)
            )
            if ep is not None:
                try:
                    series_folder = self.db.resolve_series_folder(
                        str(ep.get("program_id") or ""),
                        str(ep.get("series") or ""),
                        str(ep.get("cast_name") or ""),
                    )
                    series_dir = out_dir / series_folder
                    if not _is_link_or_reparse(series_dir) and series_dir.is_dir():
                        ensure_within(out_dir, series_dir)
                        return {
                            "folder": series_dir,
                            "file": None,
                            "kind": "series",
                            "label": "打开下载目录",
                        }
                except (OSError, ValueError):
                    pass

        if (job_id or eid) and not _is_link_or_reparse(out_dir) and out_dir.is_dir():
            return {
                "folder": out_dir,
                "file": None,
                "kind": "output",
                "label": "打开下载目录",
            }
        return None

    def recycle_artifact(self, artifact_id: str) -> dict[str, Any]:
        """Safely move an active artifact file to the Recycle Bin and hide it from the active library."""
        self._require_open()
        self._require_online()
        art_id = str(artifact_id or "").strip()
        if not art_id:
            raise ValueError("artifact_id must be non-empty")

        matches = [a for a in self.db.list_artifacts(active_only=True) if a.get("artifact_id") == art_id]
        if not matches:
            raise LookupError(f"artifact not found: {art_id}")
        art = matches[0]
        job = self.db.get_job(str(art.get("job_id") or ""))
        if job is not None and job.get("state") == "RUNNING":
            raise RuntimeError("JOB_RUNNING")

        raw_path = str(art.get("file_path") or "").strip()
        if not raw_path:
            raise ValueError("artifact has no file_path")
        target = Path(raw_path)
        in_allowed_root = False
        for out_root in self.known_output_roots():
            try:
                ensure_within(out_root, target)
                in_allowed_root = True
                break
            except ValueError:
                continue
        if not in_allowed_root:
            raise ValueError(f"path escapes media root: {target}")
        if _is_link_or_reparse(target):
            raise ValueError(f"refusing to recycle symlink or junction: {target}")

        recycled_file = False
        if target.exists():
            if not target.is_file():
                raise ValueError(f"artifact path is not a regular file: {target}")
            self._recycle_fn(target)
            recycled_file = True

        with self.db.connection() as conn:
            conn.execute(
                "UPDATE artifacts SET superseded_by='RECYCLED', note='已移入回收站' WHERE artifact_id=?",
                (art_id,),
            )

        self._push_event({"event": "artifact_recycled", "artifact_id": art_id, "recycled_file": recycled_file})
        return {
            "artifact_id": art_id,
            "file_path": str(target),
            "recycled_file": recycled_file,
            "status": "RECYCLED",
        }

    # ── Business operations pass-through ──────────────────────────────────

    def get_episode(self, eid: str) -> dict[str, Any] | None:
        return self.db.get_episode(eid)

    def jobs_for_episode(self, eid: str) -> list[dict[str, Any]]:
        eid_clean = str(eid or "").strip()
        if not eid_clean:
            return []
        return [job for job in self.db.list_jobs() if str(job.get("eid") or "") == eid_clean]

    def get_setting(self, key: str) -> Any:
        return self.db.get_setting(key)

    def get_all_settings(self) -> dict[str, Any]:
        return self.db.get_all_settings()

    def get_follows(self) -> list[str]:
        return list(self.db.get_setting("follows") or [])  # type: ignore[arg-type]

    def set_follows(self, follows: list[str]) -> dict[str, Any]:
        return self.update_settings({"follows": list(follows)})

    def get_starred_eids(self) -> list[str]:
        return list(self.db.get_setting("starred_eids") or [])  # type: ignore[arg-type]

    def toggle_star_episode(self, eid: str) -> bool:
        self._require_open()
        eid_clean = str(eid or "").strip()
        if not eid_clean:
            raise ValueError("eid must be non-empty")
        current = list(self.db.get_setting("starred_eids") or [])  # type: ignore[arg-type]
        if eid_clean in current:
            updated = [item for item in current if item != eid_clean]
            new_starred = False
        else:
            updated = [*current, eid_clean]
            new_starred = True
        self.update_settings({"starred_eids": updated})
        for job in self.jobs_for_episode(eid_clean):
            if str(job.get("state") or "") == "BOOKED":
                self.db.upsert_job(
                    eid_clean,
                    camera=str(job.get("camera") or "main"),
                    mode=str(job.get("mode") or "live"),
                    state="BOOKED",
                    important=new_starred,
                    auto_replay=bool(job.get("auto_replay", True)),
                    quality_override=job.get("quality_override"),
                    max_runtime_override=job.get("max_runtime_override"),
                )
        return new_starred

    def book_episode(
        self,
        eid: str,
        *,
        cameras: Iterable[str] = ("main",),
        mode: str = "live",
        important: bool = False,
        auto_replay: bool = True,
        quality_override: str | None = None,
        max_runtime_override: int | None = None,
    ) -> list[dict[str, Any]]:
        self._require_open()
        if self.offline or self.orchestrator is None:
            eid_clean = str(eid or "").strip()
            if not eid_clean:
                raise ValueError("eid must be non-empty")
            ep_row = self.db.get_episode(eid_clean)
            if isinstance(ep_row, dict):
                if ep_row.get("is_cancelled"):
                    raise RuntimeError("EPISODE_CANCELLED")
                if mode == "live" and is_episode_ended(ep_row, self._clock()):
                    raise RuntimeError("EPISODE_LIVE_ENDED")
            known_cams = ep_row.get("cameras") if isinstance(ep_row, dict) else None
            effective_cams = resolve_effective_cameras(cameras, known_cams)
            jobs: list[dict[str, Any]] = []
            for cam in effective_cams:
                job = self.db.upsert_job(
                    eid_clean,
                    camera=cam,
                    mode=mode,
                    state="BOOKED",
                    important=important,
                    auto_replay=auto_replay,
                    quality_override=quality_override,
                    max_runtime_override=max_runtime_override,
                )
                jobs.append(job)
            self._push_event({"event": "booked", "eid": eid_clean, "job_ids": [j["job_id"] for j in jobs]})
            return jobs
        return self.orchestrator.book_episode(
            eid,
            cameras=cameras,
            mode=mode,
            important=important,
            auto_replay=auto_replay,
            quality_override=quality_override,
            max_runtime_override=max_runtime_override,
        )

    def update_episode_booking(
        self,
        eid: str,
        *,
        cameras: Iterable[str],
        mode: str = "live",
        important: bool = False,
        auto_replay: bool = True,
        quality_override: str | None = None,
        max_runtime_override: int | None = None,
    ) -> dict[str, Any]:
        self._require_open()
        eid_clean = str(eid or "").strip()
        if not eid_clean:
            raise ValueError("eid must be non-empty")
        mode_clean = str(mode or "").strip().casefold()
        if mode_clean not in ("live", "vod"):
            raise ValueError(f"unsupported mode: {mode}")

        selected_cams: list[str] = []
        seen: set[str] = set()
        for raw_cam in cameras:
            cam = str(raw_cam or "").strip().casefold()
            if not cam or cam in seen:
                continue
            seen.add(cam)
            selected_cams.append(cam)
        if not selected_cams:
            raise ValueError("cameras must be non-empty")

        ep_row = self.db.get_episode(eid_clean)
        known_cams = ep_row.get("cameras") if isinstance(ep_row, dict) else None
        selected_cams = resolve_effective_cameras(selected_cams, known_cams)

        active_states = {"BOOKED", "RUNNING", "HEALING_WAIT"}
        active_jobs = [
            job for job in self.jobs_for_episode(eid_clean) if str(job.get("state") or "") in active_states
        ]
        locked_jobs = [job for job in active_jobs if str(job.get("state") or "") in ("RUNNING", "HEALING_WAIT")]
        booked_jobs = [job for job in active_jobs if str(job.get("state") or "") == "BOOKED"]
        locked_cams = {str(job.get("camera") or "").strip().casefold() for job in locked_jobs}

        if locked_jobs and not booked_jobs and set(selected_cams).issubset(locked_cams):
            return {"updated": False, "reason": "LOCKED", "jobs": locked_jobs, "cancelled": []}

        selected_set = set(selected_cams)
        cancelled: list[str] = []
        for job in booked_jobs:
            cam = str(job.get("camera") or "").strip().casefold()
            if cam not in selected_set:
                job_id = str(job.get("job_id") or "")
                if job_id and self.cancel_job(job_id):
                    cancelled.append(job_id)

        cams_to_book = [cam for cam in selected_cams if cam not in locked_cams]
        updated_jobs: list[dict[str, Any]] = list(locked_jobs)
        if cams_to_book:
            updated_jobs.extend(
                self.book_episode(
                    eid_clean,
                    cameras=cams_to_book,
                    mode=mode_clean,
                    important=important,
                    auto_replay=auto_replay,
                    quality_override=quality_override,
                    max_runtime_override=max_runtime_override,
                )
            )
        return {"updated": True, "jobs": updated_jobs, "cancelled": cancelled}

    def cancel_job(self, job_id: str) -> bool:
        self._require_open()
        if self.offline or self.orchestrator is None:
            ok = self.db.transition_job(job_id, ("BOOKED", "HEALING_WAIT", "INTERRUPTED"), "CANCELLED")
            if ok:
                self._push_event({"event": "cancelled", "job_id": job_id})
            return ok
        return self.orchestrator.cancel_job(job_id)

    def retry_job(self, job_id: str) -> dict[str, Any]:
        self._require_open()
        if self.offline or self.orchestrator is None:
            jid = str(job_id or "").strip()
            if not jid:
                raise ValueError("job_id must be non-empty")
            job = self.db.get_job(jid)
            if job is None:
                raise LookupError(f"job not found: {jid}")
            ok = self.db.transition_job(
                jid,
                ("FAILED", "INTERRUPTED", "CANCELLED"),
                "BOOKED",
                retries=0,
                next_retry_at=None,
                last_error="",
            )
            if not ok:
                raise RuntimeError("JOB_NOT_RETRYABLE")
            updated = self.db.get_job(jid)
            if updated is None:
                raise RuntimeError("JOB_NOT_FOUND_AFTER_RETRY")
            self._push_event({"event": "retried", "job_id": jid, "eid": updated["eid"]})
            return updated
        return self.orchestrator.retry_job(job_id)

    def dismiss_job(self, job_id: str) -> bool:
        self._require_open()
        jid = str(job_id or "").strip()
        if not jid:
            return False
        if self.offline or self.orchestrator is None:
            ok = self.db.transition_job(jid, ("FAILED", "INTERRUPTED"), "CANCELLED")
            if ok:
                self._push_event({"event": "dismissed", "job_id": jid})
            return ok
        return self.orchestrator.dismiss_job(jid)

    def refresh_episode_status(self, eid: str) -> dict[str, Any]:
        """Re-query NATSLIVE live/archive status for a single episode and persist authoritative state."""
        self._require_open()
        self._require_online()
        eid_clean = str(eid or "").strip()
        if not eid_clean:
            raise ValueError("eid must be non-empty")
        if self.source is None:
            raise RuntimeError("OFFLINE_MODE")
        lookup = self.source.lookup_episode(eid_clean, enrich_public=True)
        ep = lookup["episode"]
        self.db.upsert_episodes([ep])
        if ep.program_id:
            self.db.upsert_program(ep.program_id, ep.series, ep.cast)
        updated = self.db.get_episode(eid_clean)
        self._push_event({"event": "episode_refreshed", "eid": eid_clean})
        return {
            "episode": updated,
            "live_status": str(lookup.get("live_status") or ""),
            "archive_status": str(lookup.get("archive_status") or ""),
            "has_archive": bool(lookup.get("has_archive")),
            "has_live": bool(lookup.get("has_live")),
            "is_cancelled": bool(lookup.get("is_cancelled")),
        }

    def add_episode_by_ref(
        self,
        raw_ref: str,
        *,
        cameras: Iterable[str] = ("main",),
        mode: str = "auto",
        important: bool = False,
        auto_replay: bool = True,
        quality_override: str | None = None,
        max_runtime_override: int | None = None,
    ) -> dict[str, Any]:
        self._require_open()
        self._require_online()
        if self.orchestrator is None:
            raise RuntimeError("OFFLINE_MODE")
        return self.orchestrator.add_episode_by_ref(
            raw_ref,
            cameras=cameras,
            mode=mode,
            important=important,
            auto_replay=auto_replay,
            quality_override=quality_override,
            max_runtime_override=max_runtime_override,
        )

    def update_settings(self, updates: dict[str, object]) -> dict[str, object]:
        self._require_open()
        normalized = dict(updates)
        output_dir_changed = "output_dir" in normalized
        prev_root = self.output_dir() if output_dir_changed else None
        if output_dir_changed:
            normalized["output_dir"] = _normalize_output_dir(normalized["output_dir"])
        result = self.db.set_settings(normalized)
        if "proxy_mode" in normalized or "proxy_url" in normalized:
            with self._state_lock:
                self._proxy_mode = str(result.get("proxy_mode") or "system").strip()
                self._proxy_url = str(result.get("proxy_url") or "").strip()
        if output_dir_changed:
            new_root = self.output_dir()
            roots_to_remember = [new_root]
            if prev_root is not None:
                roots_to_remember.append(prev_root)
            self._remember_output_root(*roots_to_remember)
        self._push_event({"event": "settings_updated", "keys": sorted(normalized.keys())})
        return result

    def follow(self, name: str) -> list[str]:
        self._require_open()
        cleaned = str(name or "").strip()
        if not cleaned:
            return list(self.db.get_setting("follows") or [])  # type: ignore[arg-type]
        current = list(self.db.get_setting("follows") or [])  # type: ignore[arg-type]
        if cleaned not in current:
            current.append(cleaned)
            self.update_settings({"follows": current})
        return current

    def unfollow(self, name: str) -> list[str]:
        self._require_open()
        cleaned = str(name or "").strip()
        current = list(self.db.get_setting("follows") or [])  # type: ignore[arg-type]
        updated = [item for item in current if item != cleaned]
        if len(updated) != len(current):
            self.update_settings({"follows": updated})
        return updated

    def mark_notice_read(self, notice_id: int) -> bool:
        self._require_open()
        updated = self.db.mark_notice_read(notice_id)
        if updated:
            self._push_event({"event": "notice_read", "notice_id": int(notice_id)})
        return updated

    def mark_all_notices_read(self) -> int:
        self._require_open()
        count = self.db.mark_all_notices_read()
        if count > 0:
            self._push_event({"event": "notices_read", "count": count})
        return count

    def set_custom_program_folder(self, program_id: str, custom_folder: str | None) -> dict[str, Any]:
        self._require_open()
        result = self.db.set_custom_program_folder(program_id, custom_folder)
        self._push_event({"event": "program_folder_updated", "program_id": program_id})
        return result

    def save_auth(
        self,
        refresh_token: str,
        api_key: str,
        *,
        verify: bool = True,
        force: bool = False,
    ) -> dict[str, Any]:
        self._require_open()
        self._require_online()
        if self.auth is None:
            raise RuntimeError("OFFLINE_MODE")
        state = self.auth.save(
            refresh_token=refresh_token,
            api_key=api_key,
            verify=verify,
            force=force,
        )
        self._push_event({"event": "auth_updated"})
        return {
            "status": "saved",
            "verified": bool(verify),
            "id_token_exp": float(state.id_token_exp or 0.0),
            "obtained_at": float(state.obtained_at or 0.0),
        }

    def auth_status(self) -> dict[str, Any]:
        if self.offline or self.auth is None:
            return {"exists": False, "file_broad": None, "dir_broad": None, "principals": []}
        try:
            return self.auth.acl_status()
        except OSError:
            return {"exists": self.auth.exists(), "file_broad": None, "dir_broad": None, "principals": []}

    def run_diagnostics(self, *, probe_write: bool = True) -> dict[str, Any]:
        if self.offline:
            return {
                "ok": True,
                "summary": "preview",
                "checks": [
                    {
                        "key": "preview",
                        "label": "离线预览模式",
                        "status": "ok",
                        "summary": "当前为离线演示模式，未执行真实凭据或磁盘探测。",
                        "hint": "正式启动应用后可运行完整环境自检。",
                        "detail": "offline=True",
                    }
                ],
                "technical": {"offline": True, "probe_write": bool(probe_write)},
                "bundle": "Natslive Recorder V2 诊断报告（离线预览模式）\n未执行真实凭据、网络或磁盘探测。",
            }
        settings = self.db.get_all_settings()
        with self._state_lock:
            sync_err = self._sync_error
        report = run_v2_diagnostics(
            self.data_dir,
            self.output_dir(),
            configured_ffmpeg=str(settings.get("ffmpeg_path") or ""),
            configured_proxy_mode=str(settings.get("proxy_mode") or "system"),
            configured_proxy_url=str(settings.get("proxy_url") or ""),
            repo_root=self.repo_root,
            probe_write=probe_write,
            auth_manager=self.auth,
            recent_sync_error=sync_err,
        )
        payload = report.to_dict()
        payload["bundle"] = format_diagnostic_bundle(report)
        return payload
