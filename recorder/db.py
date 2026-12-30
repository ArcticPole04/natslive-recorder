"""Unified V2 SQLite data core (settings, programs, episodes, jobs, artifacts, notices)."""
from __future__ import annotations

import json
import math
import os
import random
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .metadata import normalize_archive_status, normalize_live_status
from .naming import (
    DEFAULT_UNCLASSIFIED_SERIES,
    ensure_within,
    normalize_series_folder,
    unique_name,
)
from .util import (
    FileLock,
    VALID_PROXY_MODES,
    canonical_lock_key,
    is_dedicated_private_dir,
    normalize_proxy_url,
    restrict_path_acl,
    utc_stamp,
    write_json_atomic,
)

SCHEMA_VERSION = 3
DB_FILENAME = "app.sqlite"
VALID_CONTAINERS = frozenset({"mp4", "ts"})
VALID_THEMES = frozenset({"system", "light", "dark"})
VALID_CLOSE_ACTIONS = frozenset({"ask", "tray", "quit"})
VALID_DEFAULT_CAMERAS = frozenset({"both", "main", "secondary"})
VALID_JOB_STATES = frozenset({
    "BOOKED",
    "RUNNING",
    "HEALING_WAIT",
    "DONE",
    "FAILED",
    "CANCELLED",
    "INTERRUPTED",
})
VALID_JOB_MODES = frozenset({"live", "vod"})
VALID_GRADES = frozenset({"COMPLETE", "USABLE", "FAILED"})

_QUALITY_RE = re.compile(r"^(?:best|[1-9][0-9]*p)$")
_CAMERA_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_STAGING_FILE_RE = re.compile(r"([0-9a-f]{32})\.(?:ts|part(?:\.[a-z0-9]+)?|tmp|resume\.json)", re.I)
_TERMINAL_JOB_STATES = frozenset({"DONE", "FAILED", "CANCELLED", "INTERRUPTED"})
_MAX_MIGRATION_JSON_BYTES = 4 * 1024 * 1024
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_is_junction = getattr(os.path, "isjunction", lambda _p: False)
_UNSET = object()

_DB_IO_LOCKS: dict[str, threading.RLock] = {}
_DB_IO_LOCKS_GUARD = threading.Lock()
_TRANSIENT_SQLITE_CODES = frozenset({5, 6, 8})  # BUSY, LOCKED, READONLY
_RETRY_BASE_DELAYS_S: tuple[float, ...] = (0.02, 0.04, 0.08, 0.16, 0.16)


def _get_db_io_lock(db_path: Path) -> threading.RLock:
    """Return a canonical intra-process RLock shared by all AppDB instances targeting db_path."""
    key = canonical_lock_key(db_path)
    with _DB_IO_LOCKS_GUARD:
        lock = _DB_IO_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_IO_LOCKS[key] = lock
        return lock


def _is_transient_sqlite_error(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in _TRANSIENT_SQLITE_CODES:
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("readonly", "locked", "busy"))

DEFAULT_SETTINGS: dict[str, object] = {
    "output_dir": "",
    "container": "mp4",
    "quality": "best",
    "default_camera": "both",
    "segment_threads": 4,
    "vod_segment_threads": 16,
    "max_concurrent": 2,
    "max_runtime_s": 14400,
    "auto_vod_heal": True,
    "keep_live_after_vod_heal": False,
    "ui_theme": "system",
    "close_action": "ask",
    "window_state": {},
    "stay_awake": False,
    "follows": [],
    "starred_eids": [],
    "ffmpeg_path": "",
    "proxy_mode": "system",
    "proxy_url": "",
    "v1_migrated": False,
}

_REQUIRED_SCHEMA = frozenset({
    ("table", "settings"),
    ("table", "programs"),
    ("table", "episodes"),
    ("table", "jobs"),
    ("table", "artifacts"),
    ("table", "notices"),
    ("index", "idx_programs_folder"),
    ("index", "idx_jobs_state"),
    ("index", "idx_artifacts_job"),
    ("index", "idx_artifacts_eid"),
})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS programs(
    program_id TEXT PRIMARY KEY,
    canonical_name TEXT NOT NULL,
    cast_name TEXT NOT NULL DEFAULT '',
    folder_name TEXT NOT NULL,
    custom_folder_name TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_programs_folder ON programs(folder_name);

CREATE TABLE IF NOT EXISTS episodes(
    eid TEXT PRIMARY KEY,
    gid TEXT NOT NULL,
    title TEXT NOT NULL,
    program_id TEXT NOT NULL DEFAULT '',
    series TEXT NOT NULL DEFAULT '',
    cast_name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    start_ts INTEGER,
    end_ts INTEGER,
    is_live INTEGER NOT NULL DEFAULT 0,
    cameras_json TEXT NOT NULL DEFAULT '[]',
    has_archive INTEGER NOT NULL DEFAULT 0,
    live_status TEXT NOT NULL DEFAULT '',
    archive_status TEXT NOT NULL DEFAULT '',
    is_cancelled INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs(
    job_id TEXT PRIMARY KEY,
    eid TEXT NOT NULL,
    camera TEXT NOT NULL DEFAULT 'main',
    mode TEXT NOT NULL DEFAULT 'live',
    state TEXT NOT NULL,
    important INTEGER NOT NULL DEFAULT 0,
    auto_replay INTEGER NOT NULL DEFAULT 1,
    quality_override TEXT,
    max_runtime_override INTEGER,
    retries INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(eid, camera)
);
CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state);

CREATE TABLE IF NOT EXISTS artifacts(
    artifact_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    eid TEXT NOT NULL,
    camera TEXT NOT NULL,
    mode TEXT NOT NULL,
    file_path TEXT NOT NULL,
    container TEXT NOT NULL,
    grade TEXT NOT NULL,
    duration_s REAL,
    bytes INTEGER NOT NULL DEFAULT 0,
    width INTEGER,
    height INTEGER,
    fps REAL,
    bitrate_bps INTEGER,
    codec TEXT NOT NULL DEFAULT '',
    segments_total INTEGER NOT NULL DEFAULT 0,
    segments_missing INTEGER NOT NULL DEFAULT 0,
    missing_duration_s REAL NOT NULL DEFAULT 0.0,
    late_start_s REAL NOT NULL DEFAULT 0.0,
    reconnects INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    continuity_json TEXT NOT NULL DEFAULT '',
    superseded_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_artifacts_job ON artifacts(job_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_eid ON artifacts(eid);

CREATE TABLE IF NOT EXISTS notices(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT,
    level TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


def _validate_text(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise ValueError(f"{name} contains lone UTF-16 surrogate")
    return value


def _validate_int64(name: str, value: object, *, min_value: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an int, got {value!r}")
    if not (_INT64_MIN <= value <= _INT64_MAX):
        raise ValueError(f"{name} out of int64 range: {value!r}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value!r}")
    return value


def _validate_optional_int64(
    name: str, value: object, *, min_value: int | None = None
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must not be a bool")
    if isinstance(value, int):
        return _validate_int64(name, value, min_value=min_value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        return _validate_int64(name, int(value), min_value=min_value)
    raise ValueError(f"{name} must be an int or None, got {value!r}")


def _validate_float(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a float, got {value!r}")
    fv = float(value)
    if not math.isfinite(fv):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return fv


def _validate_optional_float(name: str, value: object) -> float | None:
    if value is None:
        return None
    return _validate_float(name, value)


def _read_json_file_limited(path: Path, max_bytes: int = _MAX_MIGRATION_JSON_BYTES) -> object:
    if path.stat().st_size > max_bytes:
        raise ValueError("file exceeds maximum allowed size")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _validate_quality(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("quality must be a string")
    cleaned = value.strip()
    if not _QUALITY_RE.fullmatch(cleaned):
        raise ValueError(f"invalid quality: {value!r}")
    return cleaned


def _validate_strict_int(name: str, value: object, lo: int, hi: int) -> int:
    if type(value) is not int or not (lo <= value <= hi):
        raise ValueError(f"{name} must be an int in [{lo}, {hi}], got {value!r}")
    return value


def _validate_camera(camera: object) -> str:
    if not isinstance(camera, str):
        raise ValueError("camera must be a string")
    cleaned = camera.strip()
    if not _CAMERA_RE.fullmatch(cleaned):
        raise ValueError(f"invalid camera: {camera!r}")
    return cleaned


def _validate_mode(mode: object) -> str:
    if not isinstance(mode, str) or mode not in VALID_JOB_MODES:
        raise ValueError(f"invalid mode: {mode!r}")
    return mode


def _validate_state(state: object) -> str:
    if not isinstance(state, str) or state not in VALID_JOB_STATES:
        raise ValueError(f"invalid job state: {state!r}")
    return state


def validate_setting(key: str, value: object) -> object:
    """Strictly validate a single setting key/value pair. Rejects bool-as-int."""
    if key not in DEFAULT_SETTINGS:
        raise ValueError(f"unknown setting: {key!r}")
    if key in ("output_dir", "ffmpeg_path"):
        return _validate_text(key, value).strip()
    if key == "container":
        if not isinstance(value, str):
            raise ValueError("container must be a string")
        cleaned = value.strip().lower()
        if cleaned not in VALID_CONTAINERS:
            raise ValueError(f"invalid container: {value!r}")
        return cleaned
    if key == "quality":
        return _validate_quality(value)
    if key == "default_camera":
        if not isinstance(value, str):
            raise ValueError("default_camera must be a string")
        cleaned = value.strip().lower()
        if cleaned not in VALID_DEFAULT_CAMERAS:
            raise ValueError(f"invalid default_camera: {value!r}")
        return cleaned
    if key == "segment_threads":
        return _validate_strict_int(key, value, 1, 10)
    if key == "vod_segment_threads":
        return _validate_strict_int(key, value, 1, 32)
    if key == "max_concurrent":
        return _validate_strict_int(key, value, 1, 8)
    if key == "max_runtime_s":
        return _validate_strict_int(key, value, 60, 86400)
    if key in ("auto_vod_heal", "keep_live_after_vod_heal", "stay_awake", "v1_migrated"):
        if type(value) is not bool:
            raise ValueError(f"{key} must be a bool")
        return value
    if key == "ui_theme":
        if not isinstance(value, str):
            raise ValueError("ui_theme must be a string")
        cleaned = value.strip().lower()
        if cleaned not in VALID_THEMES:
            raise ValueError(f"invalid ui_theme: {value!r}")
        return cleaned
    if key == "close_action":
        if not isinstance(value, str):
            raise ValueError("close_action must be a string")
        cleaned = value.strip().lower()
        if cleaned not in VALID_CLOSE_ACTIONS:
            raise ValueError(f"invalid close_action: {value!r}")
        return cleaned
    if key == "window_state":
        if not isinstance(value, dict):
            raise ValueError("window_state must be a dict")
        allowed_keys = {"x", "y", "width", "height", "maximized", "splitter_sizes"}
        out_ws: dict[str, object] = {}
        for wk, wv in value.items():
            if wk not in allowed_keys:
                raise ValueError(f"unknown window_state field: {wk!r}")
            if wk == "maximized":
                if type(wv) is not bool:
                    raise ValueError("window_state.maximized must be a bool")
                out_ws[wk] = wv
            elif wk == "splitter_sizes":
                if not isinstance(wv, list) or len(wv) != 2:
                    raise ValueError("window_state.splitter_sizes must be a 2-int list")
                out_ws[wk] = [_validate_strict_int("splitter_size", item, 100, 10000) for item in wv]
            elif wk in ("width", "height"):
                out_ws[wk] = _validate_strict_int(f"window_state.{wk}", wv, 300, 10000)
            else:
                out_ws[wk] = _validate_strict_int(f"window_state.{wk}", wv, -10000, 20000)
        return out_ws
    if key == "proxy_mode":
        if not isinstance(value, str):
            raise ValueError("proxy_mode must be a string")
        cleaned = value.strip().lower()
        if cleaned not in VALID_PROXY_MODES:
            raise ValueError(f"invalid proxy_mode: {value!r}")
        return cleaned
    if key == "proxy_url":
        text = _validate_text(key, value).strip()
        if not text:
            return ""
        # Validate syntax & scheme via shared normalizer while preserving user's input string
        normalize_proxy_url(text)
        return text
    if key == "follows":
        if not isinstance(value, list):
            raise ValueError("follows must be a list of strings")
        out: list[str] = []
        seen: set[str] = set()
        for item in value:
            cleaned = _validate_text("follows", item).strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
        return out
    if key == "starred_eids":
        if not isinstance(value, (list, tuple)):
            raise ValueError("starred_eids must be a list of strings")
        out_eids: list[str] = []
        seen_eids: set[str] = set()
        for item in value:
            cleaned = _validate_text("starred_eids", item).strip()
            if cleaned and cleaned not in seen_eids:
                seen_eids.add(cleaned)
                out_eids.append(cleaned)
        return out_eids
    raise ValueError(f"unknown setting: {key!r}")


def _extract_field(item: object, *names: str, default: object = "") -> object:
    if isinstance(item, dict):
        for name in names:
            if name in item and item[name] is not None:
                return item[name]
        return default
    for name in names:
        if hasattr(item, name):
            val = getattr(item, name)
            if val is not None:
                return val
    return default


def _row_to_episode(row: sqlite3.Row) -> dict[str, Any]:
    try:
        cameras = json.loads(row["cameras_json"])
        if not isinstance(cameras, list):
            cameras = []
    except (TypeError, ValueError):
        cameras = []
    row_keys = set(row.keys())
    return {
        "eid": row["eid"],
        "gid": row["gid"],
        "title": row["title"],
        "program_id": row["program_id"],
        "series": row["series"],
        "cast_name": row["cast_name"],
        "description": row["description"],
        "start_ts": row["start_ts"],
        "end_ts": row["end_ts"],
        "is_live": bool(row["is_live"]),
        "cameras": cameras,
        "has_archive": bool(row["has_archive"]),
        "live_status": str(row["live_status"] or "") if "live_status" in row_keys else "",
        "archive_status": str(row["archive_status"] or "") if "archive_status" in row_keys else "",
        "is_cancelled": bool(row["is_cancelled"]) if "is_cancelled" in row_keys else False,
        "updated_at": row["updated_at"],
    }


def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "job_id": row["job_id"],
        "eid": row["eid"],
        "camera": row["camera"],
        "mode": row["mode"],
        "state": row["state"],
        "important": bool(row["important"]),
        "auto_replay": bool(row["auto_replay"]),
        "quality_override": row["quality_override"],
        "max_runtime_override": row["max_runtime_override"],
        "retries": row["retries"],
        "next_retry_at": row["next_retry_at"],
        "last_error": row["last_error"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_notice(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "job_id": row["job_id"],
        "level": row["level"],
        "title": row["title"],
        "body": row["body"],
        "read": bool(row["read"]),
        "created_at": row["created_at"],
    }


class AppDB:
    """Thread-safe and process-safe SQLite database for V2 unified core."""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir).resolve()
        self.db_path = self.data_dir / DB_FILENAME
        self._io_lock = _get_db_io_lock(self.db_path)
        self._pinned_conn: sqlite3.Connection | None = None
        self._active_conn: sqlite3.Connection | None = None
        self._tx_depth = 0
        self._tx_write = False
        self._sp_seq = 0
        if not self._schema_ready():
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with FileLock(self.data_dir / ".db.lock", timeout=15.0):
                if not self._schema_ready():
                    with self.connection() as db:
                        db_ver = db.execute("PRAGMA user_version").fetchone()[0]
                        if db_ver > SCHEMA_VERSION:
                            raise RuntimeError(
                                f"UNSUPPORTED_DB_VERSION: {db_ver} > {SCHEMA_VERSION}"
                            )
                        db.execute("PRAGMA journal_mode=WAL")
                        db.executescript(_SCHEMA_SQL)
                        with self.connection(write=True) as wdb:
                            if 0 < db_ver < SCHEMA_VERSION:
                                self._migrate_schema(wdb, db_ver)
                            else:
                                # Ensure upgraded columns exist if DB had user_version==0 with legacy tables
                                self._ensure_artifact_columns(wdb)
                                self._ensure_episode_columns(wdb)
                            wdb.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @staticmethod
    def _ensure_artifact_columns(db: sqlite3.Connection) -> None:
        cols = {row[1] for row in db.execute("PRAGMA table_info(artifacts)")}
        if "continuity_json" not in cols:
            db.execute(
                "ALTER TABLE artifacts ADD COLUMN continuity_json TEXT NOT NULL DEFAULT ''"
            )

    @staticmethod
    def _ensure_episode_columns(db: sqlite3.Connection) -> None:
        cols = {row[1] for row in db.execute("PRAGMA table_info(episodes)")}
        if "live_status" not in cols:
            db.execute(
                "ALTER TABLE episodes ADD COLUMN live_status TEXT NOT NULL DEFAULT ''"
            )
        if "archive_status" not in cols:
            db.execute(
                "ALTER TABLE episodes ADD COLUMN archive_status TEXT NOT NULL DEFAULT ''"
            )
        if "is_cancelled" not in cols:
            db.execute(
                "ALTER TABLE episodes ADD COLUMN is_cancelled INTEGER NOT NULL DEFAULT 0"
            )

    def _migrate_schema(self, db: sqlite3.Connection, from_version: int) -> None:
        if from_version < 2:
            self._ensure_artifact_columns(db)
        if from_version < 3:
            self._ensure_episode_columns(db)

    def _open_configured_conn(self) -> sqlite3.Connection:
        last_exc: sqlite3.OperationalError | None = None
        for attempt in range(len(_RETRY_BASE_DELAYS_S) + 1):
            db: sqlite3.Connection | None = None
            try:
                db = sqlite3.connect(
                    self.db_path,
                    timeout=15,
                    isolation_level=None,
                    check_same_thread=False,
                )
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA synchronous=NORMAL")
                db.execute("PRAGMA busy_timeout=15000")
                return db
            except sqlite3.OperationalError as exc:
                if db is not None:
                    try:
                        db.close()
                    except sqlite3.Error:
                        pass
                if not _is_transient_sqlite_error(exc) or attempt >= len(_RETRY_BASE_DELAYS_S):
                    raise
                last_exc = exc
                base = _RETRY_BASE_DELAYS_S[attempt]
                time.sleep(base + random.uniform(0.0, base * 0.5))
            except BaseException:
                if db is not None:
                    try:
                        db.close()
                    except sqlite3.Error:
                        pass
                raise
        if last_exc is not None:
            raise last_exc
        raise sqlite3.OperationalError("SQLite connection failed after retries")

    def pin_connection(self) -> None:
        """Anchor a single long-lived WAL connection for daemon/desktop lifetimes."""
        with self._io_lock:
            if self._pinned_conn is None:
                self._pinned_conn = self._open_configured_conn()

    def close(self) -> None:
        """Idempotently close any pinned SQLite connection."""
        with self._io_lock:
            conn = self._pinned_conn
            self._pinned_conn = None
            self._active_conn = None
            self._tx_depth = 0
            self._tx_write = False
            if conn is not None:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def _schema_ready(self) -> bool:
        if not self.db_path.is_file():
            return False
        try:
            conn = sqlite3.connect(f"{self.db_path.as_uri()}?mode=ro", uri=True, timeout=5)
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"UNSUPPORTED_DB_VERSION: {version} > {SCHEMA_VERSION}"
                    )
                if version != SCHEMA_VERSION:
                    return False
                found = {
                    (row[0], row[1])
                    for row in conn.execute("SELECT type, name FROM sqlite_master")
                }
                art_cols = {
                    row[1] for row in conn.execute("PRAGMA table_info(artifacts)")
                }
            finally:
                conn.close()
            return _REQUIRED_SCHEMA.issubset(found) and ("continuity_json" in art_cols)
        except sqlite3.Error:
            return False

    def _begin_immediate_with_retry(self, db: sqlite3.Connection) -> None:
        last_exc: sqlite3.OperationalError | None = None
        for attempt in range(len(_RETRY_BASE_DELAYS_S) + 1):
            try:
                db.execute("BEGIN IMMEDIATE")
                return
            except sqlite3.OperationalError as exc:
                if not _is_transient_sqlite_error(exc) or attempt >= len(_RETRY_BASE_DELAYS_S):
                    raise
                last_exc = exc
                base = _RETRY_BASE_DELAYS_S[attempt]
                time.sleep(base + random.uniform(0.0, base * 0.5))
        if last_exc is not None:
            raise last_exc

    @contextmanager
    def connection(self, *, write: bool = False):
        """Acquire a serialized SQLite connection with re-entrant transaction tracking.

        When pinned (`pin_connection()`), reuses the anchored connection for WAL stability.
        When unpinned (short-lived CLI / tests), opens and closes per outer scope so zero
        handles linger after exiting the context manager.
        """
        with self._io_lock:
            if self._tx_depth > 0:
                conn = self._pinned_conn if self._pinned_conn is not None else self._active_conn
                if conn is None:
                    raise RuntimeError("active database connection lost during nested transaction")
                sp_name: str | None = None
                if write:
                    if not conn.in_transaction:
                        self._begin_immediate_with_retry(conn)
                        self._tx_write = True
                    self._sp_seq += 1
                    sp_name = f"_natslive_sp_{self._sp_seq}"
                    conn.execute(f"SAVEPOINT {sp_name}")
                self._tx_depth += 1
                try:
                    yield conn
                except BaseException:
                    if sp_name is not None and conn.in_transaction:
                        try:
                            conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                        except sqlite3.Error:
                            pass
                    raise
                else:
                    if sp_name is not None and conn.in_transaction:
                        conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                finally:
                    self._tx_depth -= 1
                return

            is_pinned = self._pinned_conn is not None
            db: sqlite3.Connection | None = self._pinned_conn if is_pinned else None
            began_tx = False
            try:
                if db is None:
                    db = self._open_configured_conn()
                if write:
                    self._begin_immediate_with_retry(db)
                    began_tx = True
                self._active_conn = db
                self._tx_depth = 1
                self._tx_write = began_tx
                yield db
                if db.in_transaction:
                    db.execute("COMMIT")
            except BaseException:
                if db is not None and db.in_transaction:
                    try:
                        db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            finally:
                self._tx_depth = 0
                self._tx_write = False
                self._active_conn = None
                if db is not None and not is_pinned:
                    try:
                        db.close()
                    except sqlite3.Error:
                        pass

    # ── Settings ──────────────────────────────────────────────────────────

    def get_setting(self, key: str, default: object = None) -> object:
        with self.connection() as db:
            row = db.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
        if row is not None:
            return json.loads(row["value_json"])
        if default is not None:
            return default
        if key in DEFAULT_SETTINGS:
            val = DEFAULT_SETTINGS[key]
            if isinstance(val, list):
                return list(val)
            if isinstance(val, dict):
                return dict(val)
            return val
        return None

    def get_all_settings(self) -> dict[str, object]:
        result: dict[str, object] = {
            k: (list(v) if isinstance(v, list) else (dict(v) if isinstance(v, dict) else v))
            for k, v in DEFAULT_SETTINGS.items()
        }
        with self.connection() as db:
            for row in db.execute("SELECT key, value_json FROM settings"):
                key = row["key"]
                if key in result:
                    result[key] = json.loads(row["value_json"])
        return result

    def set_settings(self, updates: dict[str, object]) -> dict[str, object]:
        if not isinstance(updates, dict):
            raise ValueError("updates must be a dict")
        validated: dict[str, object] = {}
        for key, value in updates.items():
            validated[key] = validate_setting(key, value)
        if "proxy_mode" in validated or "proxy_url" in validated:
            eff_mode = str(
                validated["proxy_mode"]
                if "proxy_mode" in validated
                else self.get_setting("proxy_mode", "system")
            )
            eff_url = str(
                validated["proxy_url"]
                if "proxy_url" in validated
                else self.get_setting("proxy_url", "")
            ).strip()
            if eff_mode == "custom" and not eff_url:
                raise ValueError("INVALID_PROXY_URL: custom proxy_mode requires proxy_url")
        now = utc_stamp()
        if validated:
            with self.connection(write=True) as db:
                for key, value in validated.items():
                    db.execute(
                        "INSERT INTO settings(key, value_json, updated_at) VALUES(?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                        (key, json.dumps(value, ensure_ascii=False), now),
                    )
        return self.get_all_settings()

    # ── Programs & stable series folder mapping ───────────────────────────

    def _upsert_program_in_tx(
        self,
        db: sqlite3.Connection,
        program_id: str,
        canonical_name: str,
        cast_name: str = "",
        now: str | None = None,
    ) -> dict[str, Any]:
        pid = _validate_text("program_id", "" if program_id is None else str(program_id)).strip()
        if not pid:
            raise ValueError("program_id must be non-empty")
        name = _validate_text("canonical_name", "" if canonical_name is None else str(canonical_name)).strip()
        cast = _validate_text("cast_name", "" if cast_name is None else str(cast_name)).strip()
        stamp = now if now is not None else utc_stamp()
        existing = db.execute(
            "SELECT * FROM programs WHERE program_id=?", (pid,)
        ).fetchone()
        if existing is not None:
            new_name = name if name else existing["canonical_name"]
            new_cast = cast if cast else existing["cast_name"]
            if new_name != existing["canonical_name"] or new_cast != existing["cast_name"]:
                db.execute(
                    "UPDATE programs SET canonical_name=?, cast_name=?, updated_at=? WHERE program_id=?",
                    (new_name, new_cast, stamp, pid),
                )
            row = db.execute("SELECT * FROM programs WHERE program_id=?", (pid,)).fetchone()
            return dict(row)

        # Adopt synthetic placeholder row (name:/cast:) when upgrading to a real program_id
        if not pid.startswith(("name:", "cast:")):
            norm_series = normalize_series_folder(name)
            norm_cast = normalize_series_folder(cast)
            placeholder = None
            if norm_series:
                placeholder = db.execute(
                    "SELECT * FROM programs WHERE program_id=?",
                    (f"name:{norm_series.casefold()}",),
                ).fetchone()
            if placeholder is None and norm_cast:
                cast_row = db.execute(
                    "SELECT * FROM programs WHERE program_id=?",
                    (f"cast:{norm_cast.casefold()}",),
                ).fetchone()
                if cast_row is not None and (
                    not norm_series
                    or (
                        cast_row["folder_name"]
                        and cast_row["folder_name"].casefold() == norm_series.casefold()
                    )
                ):
                    placeholder = cast_row
            if placeholder is not None:
                old_pid = placeholder["program_id"]
                db.execute(
                    "INSERT INTO programs(program_id, canonical_name, cast_name, folder_name, custom_folder_name, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (
                        pid,
                        name or placeholder["canonical_name"],
                        cast or placeholder["cast_name"],
                        placeholder["folder_name"],
                        placeholder["custom_folder_name"],
                        stamp,
                    ),
                )
                db.execute(
                    "UPDATE episodes SET program_id=? WHERE program_id=?",
                    (pid, old_pid),
                )
                db.execute("DELETE FROM programs WHERE program_id=?", (old_pid,))
                row = db.execute("SELECT * FROM programs WHERE program_id=?", (pid,)).fetchone()
                return dict(row)

        candidate = (
            normalize_series_folder(name)
            or normalize_series_folder(cast)
            or DEFAULT_UNCLASSIFIED_SERIES
        )
        taken: set[str] = set()
        for r in db.execute("SELECT folder_name, custom_folder_name FROM programs"):
            if r["folder_name"]:
                taken.add(r["folder_name"])
            if r["custom_folder_name"]:
                taken.add(r["custom_folder_name"])
        folder = unique_name(candidate, taken)
        db.execute(
            "INSERT INTO programs(program_id, canonical_name, cast_name, folder_name, custom_folder_name, updated_at) "
            "VALUES(?, ?, ?, ?, NULL, ?)",
            (pid, name or candidate, cast, folder, stamp),
        )
        row = db.execute("SELECT * FROM programs WHERE program_id=?", (pid,)).fetchone()
        return dict(row)

    def upsert_program(self, program_id: str, canonical_name: str, cast_name: str = "") -> dict[str, Any]:
        with self.connection(write=True) as db:
            return self._upsert_program_in_tx(db, program_id, canonical_name, cast_name)

    def get_program(self, program_id: str) -> dict[str, Any] | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM programs WHERE program_id=?", (program_id,)).fetchone()
        return dict(row) if row is not None else None

    def set_custom_program_folder(self, program_id: str, custom_folder: str | None) -> dict[str, Any]:
        pid = _validate_text("program_id", "" if program_id is None else str(program_id)).strip()
        if not pid:
            raise ValueError("program_id must be non-empty")
        raw = _validate_text(
            "custom_folder", "" if custom_folder is None else str(custom_folder)
        ).strip()
        cleaned: str | None
        if not raw:
            cleaned = None
        else:
            cleaned = normalize_series_folder(raw)
            if not cleaned:
                raise ValueError(f"invalid custom folder name: {custom_folder!r}")
        now = utc_stamp()
        with self.connection(write=True) as db:
            existing = db.execute("SELECT * FROM programs WHERE program_id=?", (pid,)).fetchone()
            if existing is None:
                raise ValueError(f"program not found: {pid!r}")
            if cleaned is not None:
                target_folded = cleaned.casefold()
                for r in db.execute(
                    "SELECT program_id, folder_name, custom_folder_name FROM programs WHERE program_id!=?",
                    (pid,),
                ):
                    if r["folder_name"] and r["folder_name"].casefold() == target_folded:
                        raise ValueError(f"folder name collides with program {r['program_id']!r}: {cleaned!r}")
                    if r["custom_folder_name"] and r["custom_folder_name"].casefold() == target_folded:
                        raise ValueError(f"folder name collides with program {r['program_id']!r}: {cleaned!r}")
            db.execute(
                "UPDATE programs SET custom_folder_name=?, updated_at=? WHERE program_id=?",
                (cleaned, now, pid),
            )
            row = db.execute("SELECT * FROM programs WHERE program_id=?", (pid,)).fetchone()
            return dict(row)

    def resolve_series_folder(
        self,
        program_id: str = "",
        series_name: str = "",
        cast_name: str = "",
    ) -> str:
        pid = str(program_id or "").strip()
        series = str(series_name or "").strip()
        cast = str(cast_name or "").strip()
        if pid:
            prog = self.upsert_program(pid, series, cast)
            return prog["custom_folder_name"] or prog["folder_name"]
        if series:
            norm = normalize_series_folder(series)
            if norm:
                prog = self.upsert_program(f"name:{norm.casefold()}", series, cast)
                return prog["custom_folder_name"] or prog["folder_name"]
        if cast:
            norm = normalize_series_folder(cast)
            if norm:
                prog = self.upsert_program(f"cast:{norm.casefold()}", cast, cast)
                return prog["custom_folder_name"] or prog["folder_name"]
        return DEFAULT_UNCLASSIFIED_SERIES

    # ── Episodes ──────────────────────────────────────────────────────────

    def upsert_episodes(self, episodes: Iterable[object]) -> int:
        rows: list[tuple] = []
        now = utc_stamp()
        for item in episodes:
            eid = _validate_text("eid", str(_extract_field(item, "eid", default=""))).strip()
            if not eid:
                continue
            gid = _validate_text("gid", str(_extract_field(item, "gid", default=""))).strip()
            title = _validate_text("title", str(_extract_field(item, "title", default=""))).strip()
            program_id = _validate_text(
                "program_id", str(_extract_field(item, "program_id", default=""))
            ).strip()
            series = _validate_text(
                "series", str(_extract_field(item, "series", default=""))
            ).strip()
            cast_name = _validate_text(
                "cast_name", str(_extract_field(item, "cast_name", "cast", default=""))
            ).strip()
            description = _validate_text(
                "description", str(_extract_field(item, "description", default=""))
            ).strip()
            start_ts = _validate_optional_int64("start_ts", _extract_field(item, "start_ts", default=None))
            end_ts = _validate_optional_int64("end_ts", _extract_field(item, "end_ts", default=None))
            is_live = 1 if bool(_extract_field(item, "is_live", default=False)) else 0
            raw_cams = _extract_field(item, "cameras", default=[])
            if isinstance(raw_cams, (list, tuple)):
                cameras = [_validate_text("cameras", c) for c in raw_cams]
            else:
                cameras = []
            cameras_json = json.dumps(cameras, ensure_ascii=False)
            has_archive = 1 if bool(_extract_field(item, "has_archive", default=False)) else 0
            live_status = normalize_live_status(_extract_field(item, "live_status", default=""))
            archive_status = normalize_archive_status(
                _extract_field(item, "archive_status", default="")
            )
            is_cancelled = 1 if bool(_extract_field(item, "is_cancelled", default=False)) else 0
            rows.append((
                eid, gid, title, program_id, series, cast_name, description,
                start_ts, end_ts, is_live, cameras_json, has_archive,
                live_status, archive_status, is_cancelled, now,
            ))
        if not rows:
            return 0
        with self.connection(write=True) as db:
            db.executemany(
                """
                INSERT INTO episodes(
                    eid, gid, title, program_id, series, cast_name, description,
                    start_ts, end_ts, is_live, cameras_json, has_archive,
                    live_status, archive_status, is_cancelled, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(eid) DO UPDATE SET
                    gid = CASE WHEN excluded.gid != '' THEN excluded.gid ELSE episodes.gid END,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE episodes.title END,
                    program_id = CASE WHEN excluded.program_id != '' THEN excluded.program_id ELSE episodes.program_id END,
                    series = CASE WHEN excluded.series != '' THEN excluded.series ELSE episodes.series END,
                    cast_name = CASE WHEN excluded.cast_name != '' THEN excluded.cast_name ELSE episodes.cast_name END,
                    description = CASE WHEN excluded.description != '' THEN excluded.description ELSE episodes.description END,
                    start_ts = COALESCE(excluded.start_ts, episodes.start_ts),
                    end_ts = COALESCE(excluded.end_ts, episodes.end_ts),
                    is_live = excluded.is_live,
                    cameras_json = CASE WHEN excluded.cameras_json != '[]' THEN excluded.cameras_json ELSE episodes.cameras_json END,
                    has_archive = CASE
                        WHEN excluded.archive_status IN ('unavailable', 'gold_required', 'converting') THEN 0
                        WHEN excluded.archive_status = 'available' THEN 1
                        ELSE MAX(episodes.has_archive, excluded.has_archive)
                    END,
                    live_status = CASE WHEN excluded.live_status != '' THEN excluded.live_status ELSE episodes.live_status END,
                    archive_status = CASE WHEN excluded.archive_status != '' THEN excluded.archive_status ELSE episodes.archive_status END,
                    is_cancelled = CASE WHEN excluded.live_status != '' OR excluded.is_cancelled = 1 THEN excluded.is_cancelled ELSE episodes.is_cancelled END,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def upsert_schedule_batch(self, episodes: Iterable[object]) -> int:
        """Atomically upsert episodes and their programs in a single SQLite transaction."""
        rows: list[tuple] = []
        programs: list[tuple[str, str, str]] = []
        now = utc_stamp()
        for item in episodes:
            eid = _validate_text("eid", str(_extract_field(item, "eid", default=""))).strip()
            if not eid:
                continue
            gid = _validate_text("gid", str(_extract_field(item, "gid", default=""))).strip()
            title = _validate_text("title", str(_extract_field(item, "title", default=""))).strip()
            program_id = _validate_text(
                "program_id", str(_extract_field(item, "program_id", default=""))
            ).strip()
            series = _validate_text(
                "series", str(_extract_field(item, "series", default=""))
            ).strip()
            cast_name = _validate_text(
                "cast_name", str(_extract_field(item, "cast_name", "cast", default=""))
            ).strip()
            description = _validate_text(
                "description", str(_extract_field(item, "description", default=""))
            ).strip()
            start_ts = _validate_optional_int64("start_ts", _extract_field(item, "start_ts", default=None))
            end_ts = _validate_optional_int64("end_ts", _extract_field(item, "end_ts", default=None))
            is_live = 1 if bool(_extract_field(item, "is_live", default=False)) else 0
            raw_cams = _extract_field(item, "cameras", default=[])
            if isinstance(raw_cams, (list, tuple)):
                cameras = [_validate_text("cameras", c) for c in raw_cams]
            else:
                cameras = []
            cameras_json = json.dumps(cameras, ensure_ascii=False)
            has_archive = 1 if bool(_extract_field(item, "has_archive", default=False)) else 0
            live_status = normalize_live_status(_extract_field(item, "live_status", default=""))
            archive_status = normalize_archive_status(
                _extract_field(item, "archive_status", default="")
            )
            is_cancelled = 1 if bool(_extract_field(item, "is_cancelled", default=False)) else 0
            rows.append((
                eid, gid, title, program_id, series, cast_name, description,
                start_ts, end_ts, is_live, cameras_json, has_archive,
                live_status, archive_status, is_cancelled, now,
            ))
            if program_id:
                programs.append((program_id, series, cast_name))
        if not rows:
            return 0
        with self.connection(write=True) as db:
            db.executemany(
                """
                INSERT INTO episodes(
                    eid, gid, title, program_id, series, cast_name, description,
                    start_ts, end_ts, is_live, cameras_json, has_archive,
                    live_status, archive_status, is_cancelled, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(eid) DO UPDATE SET
                    gid = CASE WHEN excluded.gid != '' THEN excluded.gid ELSE episodes.gid END,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE episodes.title END,
                    program_id = CASE WHEN excluded.program_id != '' THEN excluded.program_id ELSE episodes.program_id END,
                    series = CASE WHEN excluded.series != '' THEN excluded.series ELSE episodes.series END,
                    cast_name = CASE WHEN excluded.cast_name != '' THEN excluded.cast_name ELSE episodes.cast_name END,
                    description = CASE WHEN excluded.description != '' THEN excluded.description ELSE episodes.description END,
                    start_ts = COALESCE(excluded.start_ts, episodes.start_ts),
                    end_ts = COALESCE(excluded.end_ts, episodes.end_ts),
                    is_live = excluded.is_live,
                    cameras_json = CASE WHEN excluded.cameras_json != '[]' THEN excluded.cameras_json ELSE episodes.cameras_json END,
                    has_archive = CASE
                        WHEN excluded.archive_status IN ('unavailable', 'gold_required', 'converting') THEN 0
                        WHEN excluded.archive_status = 'available' THEN 1
                        ELSE MAX(episodes.has_archive, excluded.has_archive)
                    END,
                    live_status = CASE WHEN excluded.live_status != '' THEN excluded.live_status ELSE episodes.live_status END,
                    archive_status = CASE WHEN excluded.archive_status != '' THEN excluded.archive_status ELSE episodes.archive_status END,
                    is_cancelled = CASE WHEN excluded.live_status != '' OR excluded.is_cancelled = 1 THEN excluded.is_cancelled ELSE episodes.is_cancelled END,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
            for pid, series_name, cast in programs:
                self._upsert_program_in_tx(db, pid, series_name, cast, now=now)
        return len(rows)

    def get_episode(self, eid: str) -> dict[str, Any] | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM episodes WHERE eid=?", (eid,)).fetchone()
        return _row_to_episode(row) if row is not None else None

    def list_episodes(self, *, live_only: bool = False) -> list[dict[str, Any]]:
        with self.connection() as db:
            if live_only:
                rows = db.execute(
                    "SELECT * FROM episodes WHERE is_live=1 ORDER BY COALESCE(start_ts, 0) ASC, eid ASC"
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM episodes ORDER BY COALESCE(start_ts, 0) ASC, eid ASC"
                ).fetchall()
        return [_row_to_episode(r) for r in rows]

    # ── Jobs ──────────────────────────────────────────────────────────────

    def upsert_job(
        self,
        eid: str,
        *,
        camera: str = "main",
        mode: str = "live",
        state: str = "BOOKED",
        important: bool = False,
        auto_replay: bool = True,
        quality_override: str | None = None,
        max_runtime_override: int | None = None,
    ) -> dict[str, Any]:
        eid_clean = _validate_text("eid", "" if eid is None else str(eid)).strip()
        if not eid_clean:
            raise ValueError("eid must be non-empty")
        cam_clean = _validate_camera(camera)
        mode_clean = _validate_mode(mode)
        state_clean = _validate_state(state)
        qual_clean = _validate_quality(quality_override) if quality_override is not None else None
        runtime_clean = (
            _validate_strict_int("max_runtime_override", max_runtime_override, 60, 86400)
            if max_runtime_override is not None
            else None
        )
        now = utc_stamp()
        new_id = uuid.uuid4().hex
        with self.connection(write=True) as db:
            existing = db.execute(
                "SELECT * FROM jobs WHERE eid=? AND camera=?", (eid_clean, cam_clean)
            ).fetchone()
            if existing is None:
                db.execute(
                    """
                    INSERT INTO jobs(
                        job_id, eid, camera, mode, state, important, auto_replay,
                        quality_override, max_runtime_override, retries, next_retry_at,
                        last_error, created_at, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, '', ?, ?)
                    """,
                    (
                        new_id, eid_clean, cam_clean, mode_clean, state_clean,
                        1 if important else 0, 1 if auto_replay else 0,
                        qual_clean, runtime_clean, now, now,
                    ),
                )
            else:
                cur_state = existing["state"]
                if cur_state == "RUNNING":
                    raise ValueError("JOB_RUNNING")
                if cur_state == "HEALING_WAIT" and state_clean != "HEALING_WAIT":
                    raise ValueError("JOB_ACTIVE")
                if cur_state in _TERMINAL_JOB_STATES and state_clean == "BOOKED":
                    db.execute(
                        """
                        UPDATE jobs SET
                            mode=?, state=?, important=?, auto_replay=?,
                            quality_override=?, max_runtime_override=?,
                            retries=0, next_retry_at=NULL, last_error='', updated_at=?
                        WHERE job_id=?
                        """,
                        (
                            mode_clean, state_clean,
                            1 if important else 0, 1 if auto_replay else 0,
                            qual_clean, runtime_clean, now, existing["job_id"],
                        ),
                    )
                else:
                    db.execute(
                        """
                        UPDATE jobs SET
                            mode=?, state=?, important=?, auto_replay=?,
                            quality_override=?, max_runtime_override=?, updated_at=?
                        WHERE job_id=?
                        """,
                        (
                            mode_clean, state_clean,
                            1 if important else 0, 1 if auto_replay else 0,
                            qual_clean, runtime_clean, now, existing["job_id"],
                        ),
                    )
            row = db.execute(
                "SELECT * FROM jobs WHERE eid=? AND camera=?", (eid_clean, cam_clean)
            ).fetchone()
            return _row_to_job(row)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return _row_to_job(row) if row is not None else None

    def get_job_by_target(self, eid: str, camera: str = "main") -> dict[str, Any] | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE eid=? AND camera=?", (eid, camera)
            ).fetchone()
        return _row_to_job(row) if row is not None else None

    def list_jobs(
        self,
        *,
        states: Iterable[str] | None = None,
        eid: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[object] = []
        if states is not None:
            state_list = list(states)
            if not state_list:
                return []
            placeholders = ",".join("?" for _ in state_list)
            clauses.append(f"state IN ({placeholders})")
            params.extend(state_list)
        if eid is not None:
            clauses.append("eid=?")
            params.append(eid)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connection() as db:
            rows = db.execute(
                f"SELECT * FROM jobs {where} ORDER BY created_at ASC, job_id ASC",
                params,
            ).fetchall()
        return [_row_to_job(r) for r in rows]

    def transition_job(
        self,
        job_id: str,
        from_states: Iterable[str],
        to_state: str,
        *,
        mode: str | None = None,
        retries: int | None = None,
        next_retry_at: object = _UNSET,
        last_error: str | None = None,
    ) -> bool:
        target_state = _validate_state(to_state)
        src_states = [_validate_state(s) for s in from_states]
        if not src_states:
            return False
        set_parts = ["state=?", "updated_at=?"]
        params: list[object] = [target_state, utc_stamp()]
        if mode is not None:
            set_parts.append("mode=?")
            params.append(_validate_mode(mode))
        if retries is not None:
            set_parts.append("retries=?")
            params.append(_validate_int64("retries", retries, min_value=0))
        if next_retry_at is not _UNSET:
            set_parts.append("next_retry_at=?")
            params.append(_validate_optional_float("next_retry_at", next_retry_at))
        if last_error is not None:
            set_parts.append("last_error=?")
            params.append(_validate_text("last_error", str(last_error)))
        placeholders = ",".join("?" for _ in src_states)
        params.append(job_id)
        params.extend(src_states)
        with self.connection(write=True) as db:
            cur = db.execute(
                f"UPDATE jobs SET {', '.join(set_parts)} WHERE job_id=? AND state IN ({placeholders})",
                params,
            )
            return cur.rowcount == 1

    # ── Artifacts ─────────────────────────────────────────────────────────

    def record_artifact(
        self,
        job_id: str,
        *,
        eid: str,
        camera: str,
        mode: str,
        file_path: str,
        container: str,
        grade: str,
        duration_s: float | None = None,
        bytes_size: int = 0,
        width: int | None = None,
        height: int | None = None,
        fps: float | None = None,
        bitrate_bps: int | None = None,
        codec: str = "",
        segments_total: int = 0,
        segments_missing: int = 0,
        missing_duration_s: float = 0.0,
        late_start_s: float = 0.0,
        reconnects: int = 0,
        note: str = "",
        continuity_json: str = "",
    ) -> str:
        cont = str(container or "").strip().lower()
        if cont not in VALID_CONTAINERS:
            raise ValueError(f"invalid container: {container!r}")
        if grade not in VALID_GRADES:
            raise ValueError(f"invalid grade: {grade!r}")
        mode_clean = _validate_mode(mode)
        eid_clean = _validate_text("eid", str(eid))
        cam_clean = _validate_text("camera", str(camera))
        path_clean = _validate_text("file_path", str(file_path))
        codec_clean = _validate_text("codec", str(codec))
        note_clean = _validate_text("note", str(note))
        continuity_clean = _validate_text("continuity_json", str(continuity_json or ""))
        if len(continuity_clean) > 131_072:
            raise ValueError("continuity_json exceeds maximum allowed size")
        dur_clean = _validate_optional_float("duration_s", duration_s)
        bytes_clean = _validate_int64("bytes_size", bytes_size, min_value=0)
        width_clean = _validate_optional_int64("width", width, min_value=0)
        height_clean = _validate_optional_int64("height", height, min_value=0)
        fps_clean = _validate_optional_float("fps", fps)
        bitrate_clean = _validate_optional_int64("bitrate_bps", bitrate_bps, min_value=0)
        seg_total_clean = _validate_int64("segments_total", segments_total, min_value=0)
        seg_missing_clean = _validate_int64("segments_missing", segments_missing, min_value=0)
        missing_dur_clean = _validate_float("missing_duration_s", missing_duration_s)
        late_start_clean = _validate_float("late_start_s", late_start_s)
        reconnects_clean = _validate_int64("reconnects", reconnects, min_value=0)
        artifact_id = uuid.uuid4().hex
        now = utc_stamp()
        with self.connection(write=True) as db:
            db.execute(
                """
                INSERT INTO artifacts(
                    artifact_id, job_id, eid, camera, mode, file_path, container, grade,
                    duration_s, bytes, width, height, fps, bitrate_bps, codec,
                    segments_total, segments_missing, missing_duration_s, late_start_s,
                    reconnects, note, continuity_json, superseded_by, created_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    artifact_id, job_id, eid_clean, cam_clean, mode_clean, path_clean, cont, grade,
                    dur_clean, bytes_clean, width_clean, height_clean, fps_clean, bitrate_clean,
                    codec_clean, seg_total_clean, seg_missing_clean, missing_dur_clean,
                    late_start_clean, reconnects_clean, note_clean, continuity_clean, now,
                ),
            )
        return artifact_id

    def list_artifacts(
        self,
        *,
        job_id: str | None = None,
        eid: str | None = None,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[object] = []
        if job_id is not None:
            clauses.append("job_id=?")
            params.append(job_id)
        if eid is not None:
            clauses.append("eid=?")
            params.append(eid)
        if active_only:
            clauses.append("superseded_by IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connection() as db:
            rows = db.execute(
                f"SELECT * FROM artifacts {where} ORDER BY created_at ASC, rowid ASC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_superseded(self, old_artifact_id: str, new_artifact_id: str) -> bool:
        if not old_artifact_id or not new_artifact_id or old_artifact_id == new_artifact_id:
            return False
        with self.connection(write=True) as db:
            old_row = db.execute(
                "SELECT eid, superseded_by FROM artifacts WHERE artifact_id=?",
                (old_artifact_id,),
            ).fetchone()
            new_row = db.execute(
                "SELECT eid FROM artifacts WHERE artifact_id=?",
                (new_artifact_id,),
            ).fetchone()
            if (
                old_row is None
                or new_row is None
                or old_row["eid"] != new_row["eid"]
                or old_row["superseded_by"] is not None
            ):
                return False
            cur = db.execute(
                "UPDATE artifacts SET superseded_by=? WHERE artifact_id=? AND superseded_by IS NULL",
                (new_artifact_id, old_artifact_id),
            )
            return cur.rowcount == 1

    # ── Notices ───────────────────────────────────────────────────────────

    def add_notice(
        self,
        level: str,
        title: str,
        body: str,
        *,
        job_id: str | None = None,
    ) -> int:
        level_clean = _validate_text("level", str(level))
        title_clean = _validate_text("title", str(title))
        body_clean = _validate_text("body", str(body))
        jid_clean = _validate_text("job_id", str(job_id)) if job_id is not None else None
        now = utc_stamp()
        with self.connection(write=True) as db:
            cur = db.execute(
                "INSERT INTO notices(job_id, level, title, body, read, created_at) VALUES(?, ?, ?, ?, 0, ?)",
                (jid_clean, level_clean, title_clean, body_clean, now),
            )
            return int(cur.lastrowid)

    def list_notices(self, *, unread_only: bool = False, limit: int = 100) -> list[dict[str, Any]]:
        with self.connection() as db:
            if unread_only:
                rows = db.execute(
                    "SELECT * FROM notices WHERE read=0 ORDER BY id DESC LIMIT ?",
                    (max(0, int(limit)),),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM notices ORDER BY id DESC LIMIT ?",
                    (max(0, int(limit)),),
                ).fetchall()
        return [_row_to_notice(r) for r in rows]

    def mark_notice_read(self, notice_id: int) -> bool:
        nid = _validate_int64("notice_id", notice_id, min_value=1)
        with self.connection(write=True) as db:
            cur = db.execute("UPDATE notices SET read=1 WHERE id=? AND read=0", (nid,))
            return cur.rowcount == 1

    def mark_all_notices_read(self) -> int:
        with self.connection(write=True) as db:
            cur = db.execute("UPDATE notices SET read=1 WHERE read=0")
            return cur.rowcount

    # ── Crash recovery ────────────────────────────────────────────────────

    def recover_crashed_jobs(
        self,
        staging_dir: str | Path | None = None,
        *,
        to_healing: bool = True,
    ) -> dict[str, Any]:
        staging: Path | None = None
        if staging_dir is not None:
            staging = Path(staging_dir)
            if staging.name != ".natslive_staging":
                raise ValueError("INVALID_STAGING_DIR")
            if os.path.islink(staging) or _is_junction(staging):
                raise ValueError("INVALID_STAGING_DIR")

        now = utc_stamp()
        to_healing_count = 0
        to_interrupted_count = 0
        resumable_vod_candidates: set[str] = set()
        with self.connection(write=True) as db:
            protected_ids = {
                r["job_id"].lower()
                for r in db.execute(
                    "SELECT job_id FROM jobs WHERE state IN ('RUNNING', 'HEALING_WAIT', 'BOOKED')"
                )
            }
            running = db.execute(
                "SELECT job_id, mode, auto_replay FROM jobs WHERE state='RUNNING'"
            ).fetchall()
            for row in running:
                if to_healing and row["auto_replay"] == 1 and row["mode"] == "live":
                    db.execute(
                        "UPDATE jobs SET state='HEALING_WAIT', last_error='RECOVERED_AFTER_CRASH', updated_at=? "
                        "WHERE job_id=? AND state='RUNNING'",
                        (now, row["job_id"]),
                    )
                    to_healing_count += 1
                else:
                    db.execute(
                        "UPDATE jobs SET state='INTERRUPTED', last_error='RECOVERED_AFTER_CRASH', updated_at=? "
                        "WHERE job_id=? AND state='RUNNING'",
                        (now, row["job_id"]),
                    )
                    protected_ids.discard(row["job_id"].lower())
                    to_interrupted_count += 1
            resumable_vod_candidates = {
                r["job_id"].lower()
                for r in db.execute(
                    "SELECT job_id FROM jobs WHERE mode='vod' AND state IN ('BOOKED', 'RUNNING', 'HEALING_WAIT', 'CANCELLED', 'INTERRUPTED')"
                )
            }

        cleaned_staging: list[str] = []
        if staging is not None and staging.is_dir():
            # Preserve staging + checkpoint for resumable VOD jobs that actually have a valid sidecar
            for job_hex in resumable_vod_candidates:
                resume_sidecar = staging / f"{job_hex}.resume.json"
                if (
                    not os.path.islink(resume_sidecar)
                    and not _is_junction(resume_sidecar)
                    and resume_sidecar.is_file()
                ):
                    try:
                        ensure_within(staging, resume_sidecar)
                        protected_ids.add(job_hex)
                    except ValueError:
                        continue
            for entry in staging.iterdir():
                if os.path.islink(entry) or _is_junction(entry) or not entry.is_file():
                    continue
                try:
                    ensure_within(staging, entry)
                except ValueError:
                    continue
                match = _STAGING_FILE_RE.fullmatch(entry.name)
                if not match:
                    continue
                if match.group(1).lower() in protected_ids:
                    continue
                try:
                    entry.unlink()
                    cleaned_staging.append(entry.name)
                except OSError:
                    continue

        return {
            "recovered_jobs": to_healing_count + to_interrupted_count,
            "to_healing": to_healing_count,
            "to_interrupted": to_interrupted_count,
            "cleaned_staging": cleaned_staging,
        }

    # ── Non-destructive V1 migration ────────────────────────────────────

    def migrate_from_v1(self, v1_root: str | Path) -> dict[str, Any]:
        if self.get_setting("v1_migrated") is True:
            return {
                "skipped": True,
                "auth_migrated": False,
                "auth_error": False,
                "settings_migrated": [],
            }

        root = Path(v1_root)
        auth_migrated = False
        auth_error = False
        src_auth = root / "private_inputs" / "auth_state.json"
        dst_auth = self.data_dir / "auth.json"
        if src_auth.is_file() and not src_auth.is_symlink() and not dst_auth.exists():
            try:
                payload = _read_json_file_limited(src_auth)
            except (OSError, ValueError):
                payload = None
            if (
                isinstance(payload, dict)
                and isinstance(payload.get("refresh_token"), str)
                and payload["refresh_token"].strip()
                and isinstance(payload.get("api_key"), str)
                and payload["api_key"].strip()
            ):
                try:
                    if is_dedicated_private_dir(self.data_dir):
                        restrict_path_acl(self.data_dir, is_dir=True)
                    write_json_atomic(dst_auth, payload, restrict_acl=True)
                    auth_migrated = True
                except OSError:
                    auth_error = True
            else:
                auth_error = True

        src_plan = root / "state" / "plan.json"
        migrated_updates: dict[str, object] = {}
        key_map = {
            "follows": "follows",
            "stay": "stay_awake",
            "ui_theme": "ui_theme",
            "download_threads": "segment_threads",
            "max_concurrent": "max_concurrent",
            "quality": "quality",
            "max_runtime_s": "max_runtime_s",
        }
        if src_plan.is_file() and not src_plan.is_symlink():
            try:
                plan_data = _read_json_file_limited(src_plan)
            except (OSError, ValueError):
                plan_data = None
            if isinstance(plan_data, dict):
                for src_key, dst_key in key_map.items():
                    if src_key in plan_data:
                        try:
                            migrated_updates[dst_key] = validate_setting(dst_key, plan_data[src_key])
                        except ValueError:
                            continue

        settings_migrated = list(migrated_updates.keys())
        if not auth_error:
            migrated_updates["v1_migrated"] = True
        if migrated_updates:
            self.set_settings(migrated_updates)

        return {
            "skipped": False,
            "auth_migrated": auth_migrated,
            "auth_error": auth_error,
            "settings_migrated": settings_migrated,
        }
