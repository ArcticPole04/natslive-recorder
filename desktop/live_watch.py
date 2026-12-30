"""Read-only loopback live-watch bridge (virtual HLS + continuous HTTP-TS + external players).

Hard invariants:
- Strictly read-only against recording runs; zero edits to recorder/ workers or files.
- Binds 127.0.0.1 on an ephemeral port only; requires per-session random URL token
  and loopback Host header (prevents LAN exposure, CSRF, and DNS rebinding).
- Re-anchors every file open from media_root -> runs/<32-hex-run_id>/aNNN/{capture.ts,events.jsonl},
  rejecting symlinks, Windows junctions, and reparse points (Python 3.11+ compatible).
- Reads HLS segment bytes into memory and closes capture.ts BEFORE sending HTTP 200,
  and closes capture.ts between live.ts polls, so slow clients NEVER hold Windows file locks.
- Actively tracks & shuts down client sockets/threads on stop() with bounded join.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_STAGING_DIR_NAME = ".natslive_staging"
_STAGING_FILE_RE = re.compile(r"^[0-9a-f]{32}\.ts$")
_ATTEMPT_RE = re.compile(r"^a\d{3}$")
_STREAM_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")
_RUN_GEN_RE = re.compile(r"^[0-9a-f]{12}$")
_ALLOWED_ASSET_FILES = frozenset({"hls.light.min.js", "watch.css", "watch.js"})
_ASSET_CONTENT_TYPES = {
    "hls.light.min.js": "application/javascript; charset=utf-8",
    "watch.js": "application/javascript; charset=utf-8",
    "watch.css": "text/css; charset=utf-8",
}
_ASSETS_DIR = Path(__file__).resolve().parent / "assets"
_TS_PACKET_SIZE = 188
_DEFAULT_SEG_DURATION_S = 2.0
_LIVE_TAIL_FALLBACK_BYTES = 2 * 1024 * 1024
_STREAM_CHUNK_BYTES = 64 * 1024
_MAX_SEGMENT_BYTES = 32 * 1024 * 1024
_CLIENT_SOCKET_TIMEOUT_S = 1.5
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "worker-src 'self' blob:; "
    "img-src 'self' data:; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


@dataclass(frozen=True)
class WatchStream:
    """Descriptor for one locally watchable live recording stream."""

    stream_id: str
    task_key: str
    episode_id: str
    title: str
    camera: str
    camera_label: str
    run_dir: Path
    media_root: Path
    active: bool = True
    staging_file: Path | None = None
    segment_index: object | None = None
    run_token: str = ""


@dataclass(frozen=True)
class SegmentEntry:
    attempt: str
    index: int
    seq: int
    start: int
    size: int
    duration: float
    epoch: int
    discontinuity: bool
    pdt: str | None = None


def stream_slug(task_key: str) -> str:
    """Convert a desktop task key (e.g. '18350' or '18350::secondary') to a safe URL slug."""
    slug = re.sub(r"[^A-Za-z0-9._-]", "-", task_key.replace("::", "--")).strip("-")
    if not slug or not _STREAM_ID_RE.fullmatch(slug):
        raise ValueError(f"invalid stream id for task_key={task_key!r}")
    return slug


def _is_link_or_reparse(path: Path) -> bool:
    """Detect symlinks, Windows junctions, and any Windows reparse point (Python 3.11+)."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junc = getattr(os.path, "isjunction", None)
    if callable(is_junc):
        try:
            if is_junc(path):
                return True
        except OSError:
            return True
    try:
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    except OSError:
        return True
    return False


def _safe_staging_file(media_root: Path, staging_file: Path) -> Path | None:
    """Re-verify the complete anchor chain media_root -> .natslive_staging -> <32hex>.ts."""
    if not isinstance(staging_file, Path):
        return None
    if not _STAGING_FILE_RE.fullmatch(staging_file.name):
        return None
    try:
        if _is_link_or_reparse(media_root) or not media_root.is_dir():
            return None
        root_res = media_root.resolve()
        staging_dir = media_root / _STAGING_DIR_NAME
        if _is_link_or_reparse(staging_dir) or not staging_dir.is_dir():
            return None
        if staging_dir.resolve() != root_res / _STAGING_DIR_NAME:
            return None
        if _is_link_or_reparse(staging_file) or not staging_file.is_file():
            return None
        expected = root_res / _STAGING_DIR_NAME / staging_file.name
        resolved = staging_file.resolve()
        if resolved != expected:
            return None
        return resolved
    except OSError:
        return None


def _is_v2_stream(stream: WatchStream) -> bool:
    return stream.staging_file is not None and stream.segment_index is not None


def _staging_run_gen(
    anchored_staging: Path,
    *,
    run_token: str = "",
    segment_index: object | None = None,
) -> str:
    if run_token:
        material = f"{anchored_staging}|{run_token}"
    else:
        try:
            st = anchored_staging.stat()
            ino = st.st_ino
            ctime_ns = st.st_ctime_ns
        except OSError:
            ino = 0
            ctime_ns = 0
        idx_id = id(segment_index) if segment_index is not None else 0
        material = f"{anchored_staging}|{idx_id}|{ino}|{ctime_ns}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]


def _seg_to_entry(idx: int, seg: object, fallback_dur: float) -> SegmentEntry | None:
    seq = getattr(seg, "seq", None)
    byte_offset = getattr(seg, "byte_offset", None)
    byte_len = getattr(seg, "byte_len", None)
    duration = getattr(seg, "duration", None)
    discontinuity = bool(getattr(seg, "discontinuity", False))
    if type(seq) is not int or seq < 0:
        return None
    if type(byte_offset) is not int or byte_offset < 0:
        return None
    if type(byte_len) is not int or byte_len <= 0:
        return None
    if (
        isinstance(duration, (int, float))
        and not isinstance(duration, bool)
        and math.isfinite(duration)
        and duration > 0
    ):
        dur = float(duration)
    else:
        dur = fallback_dur
    return SegmentEntry(
        attempt="v2",
        index=idx,
        seq=seq,
        start=byte_offset,
        size=byte_len,
        duration=dur,
        epoch=0,
        discontinuity=discontinuity,
        pdt=None,
    )


def _snapshot_v2_index(
    stream: WatchStream,
    staging_path: Path,
) -> tuple[list[SegmentEntry], bool, float, int]:
    """Read a V2 duck-typed segment_index snapshot without touching events.jsonl."""
    seg_index = stream.segment_index
    if seg_index is None:
        return [], True, _DEFAULT_SEG_DURATION_S, 0
    try:
        ts_size = staging_path.stat().st_size
    except OSError:
        ts_size = 0
    try:
        if hasattr(seg_index, "snapshot_window"):
            raw_segs, ended, target_dur, base_idx = seg_index.snapshot_window()  # type: ignore[union-attr]
        else:
            raw_segs, ended, target_dur = seg_index.snapshot()  # type: ignore[union-attr]
            base_idx = 0
    except Exception:
        return [], False, _DEFAULT_SEG_DURATION_S, ts_size
    eff_target = (
        float(target_dur)
        if isinstance(target_dur, (int, float))
        and not isinstance(target_dur, bool)
        and math.isfinite(target_dur)
        and target_dur > 0
        else _DEFAULT_SEG_DURATION_S
    )
    entries: list[SegmentEntry] = []
    for offset, seg in enumerate(raw_segs):
        entry = _seg_to_entry(int(base_idx) + offset, seg, eff_target)
        if entry is None:
            continue
        if entry.start + entry.size <= ts_size:
            entries.append(entry)
    return entries, bool(ended), eff_target, ts_size


def _get_v2_segment(
    stream: WatchStream,
    staging_path: Path,
    index: int,
) -> SegmentEntry | None:
    if index < 0 or stream.segment_index is None:
        return None
    try:
        ts_size = staging_path.stat().st_size
    except OSError:
        return None
    try:
        if hasattr(stream.segment_index, "snapshot_window"):
            raw_segs, _ended, target_dur, base_idx = stream.segment_index.snapshot_window()  # type: ignore[union-attr]
        else:
            raw_segs, _ended, target_dur = stream.segment_index.snapshot()  # type: ignore[union-attr]
            base_idx = 0
    except Exception:
        return None
    pos = index - int(base_idx)
    if pos < 0 or pos >= len(raw_segs):
        return None
    eff_target = (
        float(target_dur)
        if isinstance(target_dur, (int, float))
        and not isinstance(target_dur, bool)
        and math.isfinite(target_dur)
        and target_dur > 0
        else _DEFAULT_SEG_DURATION_S
    )
    entry = _seg_to_entry(index, raw_segs[pos], eff_target)
    if entry is None or entry.start + entry.size > ts_size:
        return None
    return entry


def _safe_run_dir(media_root: Path, run_dir: Path) -> Path | None:
    if not _RUN_ID_RE.fullmatch(run_dir.name):
        return None
    try:
        if _is_link_or_reparse(media_root) or not media_root.is_dir():
            return None
        root_res = media_root.resolve()
        runs_dir = media_root / "runs"
        if _is_link_or_reparse(runs_dir) or not runs_dir.is_dir():
            return None
        if runs_dir.resolve() != root_res / "runs":
            return None
        if _is_link_or_reparse(run_dir) or not run_dir.is_dir():
            return None
        expected = root_res / "runs" / run_dir.name
        resolved = run_dir.resolve()
        if resolved != expected:
            return None
        return resolved
    except OSError:
        return None


def _safe_attempt_dirs(media_root: Path, run_dir: Path) -> list[Path]:
    anchored_run = _safe_run_dir(media_root, run_dir)
    if anchored_run is None:
        return []
    out: list[Path] = []
    try:
        children = sorted(anchored_run.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for child in children:
        if not _ATTEMPT_RE.fullmatch(child.name):
            continue
        if _is_link_or_reparse(child) or not child.is_dir():
            continue
        try:
            if child.resolve() != anchored_run / child.name:
                continue
        except OSError:
            continue
        out.append(child)
    return out


def _resolve_anchored_attempt_file(
    media_root: Path,
    run_dir: Path,
    attempt_name: str,
    filename: str,
) -> Path | None:
    """Re-verify the complete anchor chain media_root -> runs/<rid> -> aNNN -> filename."""
    if not _ATTEMPT_RE.fullmatch(attempt_name) or filename not in ("capture.ts", "events.jsonl"):
        return None
    anchored_run = _safe_run_dir(media_root, run_dir)
    if anchored_run is None:
        return None
    att_dir = anchored_run / attempt_name
    try:
        if _is_link_or_reparse(att_dir) or not att_dir.is_dir():
            return None
        if att_dir.resolve() != anchored_run / attempt_name:
            return None
        target = att_dir / filename
        if _is_link_or_reparse(target) or not target.is_file():
            return None
        if target.resolve() != att_dir / filename:
            return None
        return target
    except OSError:
        return None


def _sanitize_pdt(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 64 or any(c in cleaned for c in "\r\n\0"):
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", cleaned):
        return None
    return cleaned


_EVENTS_READ_CHUNK_BYTES = 1 * 1024 * 1024
_EVENTS_MAX_READ_PER_UPDATE = 4 * 1024 * 1024
_EVENTS_MAX_LINE_BYTES = 64 * 1024
_MAX_CONCURRENT_REQUESTS = 32
_MAX_CONCURRENT_SEGMENTS = 4


class _AttemptParserState:
    def __init__(self, attempt_name: str):
        self.attempt_name = attempt_name
        self.events_offset = 0
        self.target_duration = _DEFAULT_SEG_DURATION_S
        self.observed: dict[int, tuple[float, int, str | None]] = {}
        self.entries: list[SegmentEntry] = []
        self.ts_offset = 0
        self.prev_seq: int | None = None
        self.prev_epoch: int | None = None
        self._discarding_oversized_line = False

    def update(self, events_path: Path) -> None:
        try:
            size = events_path.stat().st_size
        except OSError:
            return
        if size < self.events_offset:
            self.events_offset = 0
            self.target_duration = _DEFAULT_SEG_DURATION_S
            self.observed.clear()
            self.entries.clear()
            self.ts_offset = 0
            self.prev_seq = None
            self.prev_epoch = None
            self._discarding_oversized_line = False
        if size == self.events_offset:
            return
        read_budget = _EVENTS_MAX_READ_PER_UPDATE
        raw_chunks: list[bytes] = []
        try:
            with events_path.open("rb") as fh:
                fh.seek(self.events_offset)
                while read_budget > 0:
                    chunk = fh.read(min(_EVENTS_READ_CHUNK_BYTES, read_budget))
                    if not chunk:
                        break
                    raw_chunks.append(chunk)
                    read_budget -= len(chunk)
        except OSError:
            return
        raw = b"".join(raw_chunks)
        if self._discarding_oversized_line:
            first_nl = raw.find(b"\n")
            if first_nl < 0:
                self.events_offset += len(raw)
                return
            self.events_offset += first_nl + 1
            raw = raw[first_nl + 1 :]
            self._discarding_oversized_line = False
            if not raw:
                return
        last_nl = raw.rfind(b"\n")
        if last_nl < 0:
            if len(raw) >= _EVENTS_MAX_LINE_BYTES:
                # Discard this entire oversized physical line until its terminating newline.
                self.events_offset += len(raw)
                self._discarding_oversized_line = True
            return
        complete = raw[: last_nl + 1]
        self.events_offset += len(complete)
        for line in complete.splitlines():
            if not line.strip() or len(line) > _EVENTS_MAX_LINE_BYTES:
                continue
            try:
                row = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(row, dict):
                continue
            tag = row.get("event")
            if tag == "SOURCE":
                td = row.get("target_duration_s")
                if (
                    isinstance(td, (int, float))
                    and not isinstance(td, bool)
                    and math.isfinite(td)
                    and td > 0
                ):
                    self.target_duration = float(td)
            elif tag == "OBSERVED":
                seq = row.get("seq")
                dur = row.get("duration")
                epoch = row.get("epoch", 0)
                if (
                    type(seq) is int
                    and seq >= 0
                    and type(epoch) is int
                    and epoch >= 0
                    and isinstance(dur, (int, float))
                    and not isinstance(dur, bool)
                    and math.isfinite(dur)
                    and dur > 0
                ):
                    self.observed[seq] = (float(dur), epoch, _sanitize_pdt(row.get("pdt")))
            elif tag == "BUFFERED":
                seq = row.get("seq")
                seg_size = row.get("size")
                if type(seq) is int and seq >= 0 and type(seg_size) is int and seg_size > 0:
                    obs = self.observed.get(seq)
                    dur = obs[0] if obs else self.target_duration
                    epoch = obs[1] if obs else (self.prev_epoch or 0)
                    pdt = obs[2] if obs else None
                    discontinuity = (
                        self.prev_seq is not None
                        and (seq != self.prev_seq + 1 or epoch != self.prev_epoch)
                    )
                    idx = len(self.entries)
                    self.entries.append(
                        SegmentEntry(
                            attempt=self.attempt_name,
                            index=idx,
                            seq=seq,
                            start=self.ts_offset,
                            size=seg_size,
                            duration=dur,
                            epoch=epoch,
                            discontinuity=discontinuity,
                            pdt=pdt,
                        )
                    )
                    self.ts_offset += seg_size
                    self.prev_seq = seq
                    self.prev_epoch = epoch


class LiveIndexCache:
    """Thread-safe incremental parser cache with explicit eviction for finished runs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[tuple[str, str], _AttemptParserState] = {}

    def prune(self, valid_run_dirs: set[str]) -> None:
        """Evict cached parser states for runs no longer exposed by the watch server."""
        with self._lock:
            for key in list(self._states):
                if key[0] not in valid_run_dirs:
                    self._states.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._states.clear()

    def snapshot(self, media_root: Path, run_dir: Path) -> tuple[list[SegmentEntry], float, int]:
        """Return (visible_segments, target_duration_s, total_capture_bytes)."""
        anchored_run = _safe_run_dir(media_root, run_dir)
        if anchored_run is None:
            return [], _DEFAULT_SEG_DURATION_S, 0
        run_key = str(anchored_run)
        attempts = _safe_attempt_dirs(media_root, anchored_run)
        all_segments: list[SegmentEntry] = []
        target_dur = _DEFAULT_SEG_DURATION_S
        total_bytes = 0
        had_prior_segments = False
        with self._lock:
            for att_dir in attempts:
                ts_path = _resolve_anchored_attempt_file(media_root, anchored_run, att_dir.name, "capture.ts")
                if ts_path is None:
                    continue
                try:
                    ts_size = ts_path.stat().st_size
                except OSError:
                    continue
                total_bytes += ts_size
                ev_path = _resolve_anchored_attempt_file(media_root, anchored_run, att_dir.name, "events.jsonl")
                if ev_path is None:
                    continue
                cache_key = (run_key, att_dir.name)
                state = self._states.get(cache_key)
                if state is None:
                    state = _AttemptParserState(att_dir.name)
                    self._states[cache_key] = state
                state.update(ev_path)
                target_dur = max(target_dur, state.target_duration)
                visible_in_attempt = [
                    seg for seg in state.entries if seg.start + seg.size <= ts_size
                ]
                if not visible_in_attempt:
                    continue
                for pos, seg in enumerate(visible_in_attempt):
                    if pos == 0 and had_prior_segments and not seg.discontinuity:
                        seg = SegmentEntry(
                            attempt=seg.attempt,
                            index=seg.index,
                            seq=seg.seq,
                            start=seg.start,
                            size=seg.size,
                            duration=seg.duration,
                            epoch=seg.epoch,
                            discontinuity=True,
                            pdt=seg.pdt,
                        )
                    all_segments.append(seg)
                had_prior_segments = True
        return all_segments, target_dur, total_bytes

    def get_segment(
        self,
        media_root: Path,
        run_dir: Path,
        attempt: str,
        index: int,
    ) -> tuple[Path, SegmentEntry] | None:
        if not _ATTEMPT_RE.fullmatch(attempt) or index < 0:
            return None
        anchored_run = _safe_run_dir(media_root, run_dir)
        if anchored_run is None:
            return None
        ts_path = _resolve_anchored_attempt_file(media_root, anchored_run, attempt, "capture.ts")
        ev_path = _resolve_anchored_attempt_file(media_root, anchored_run, attempt, "events.jsonl")
        if ts_path is None or ev_path is None:
            return None
        try:
            ts_size = ts_path.stat().st_size
        except OSError:
            return None
        with self._lock:
            cache_key = (str(anchored_run), attempt)
            state = self._states.get(cache_key)
            if state is None:
                state = _AttemptParserState(attempt)
                self._states[cache_key] = state
            state.update(ev_path)
            if index >= len(state.entries):
                return None
            seg = state.entries[index]
        if seg.start + seg.size > ts_size:
            return None
        return ts_path, seg


def render_hls_playlist(
    segments: list[SegmentEntry],
    target_duration: float,
    *,
    active: bool,
    run_gen: str,
) -> str:
    """Render an EVENT HLS playlist with run-scoped segment URLs preventing cross-run cache collisions."""
    max_dur = max([target_duration, *(s.duration for s in segments)], default=_DEFAULT_SEG_DURATION_S)
    target_int = max(1, int(math.ceil(max_dur)))
    media_seq = segments[0].index if segments else 0
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{target_int}",
        f"#EXT-X-MEDIA-SEQUENCE:{media_seq}",
    ]
    if media_seq == 0:
        lines.append("#EXT-X-PLAYLIST-TYPE:EVENT")
    for seg in segments:
        if seg.discontinuity:
            lines.append("#EXT-X-DISCONTINUITY")
        if seg.pdt:
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{seg.pdt}")
        lines.append(f"#EXTINF:{seg.duration:.3f},")
        lines.append(f"seg/{run_gen}/{seg.attempt}/{seg.index}.ts")
    if not active:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def find_ts_sync_offset(ts_path: Path, approx_offset: int) -> int:
    """Align a byte offset forward to 3 consecutive MPEG-TS 0x47 sync bytes (188-byte stride)."""
    start = max(0, int(approx_offset))
    try:
        with ts_path.open("rb") as fh:
            fh.seek(start)
            buf = fh.read(_STREAM_CHUNK_BYTES)
    except OSError:
        return start
    limit = len(buf) - 2 * _TS_PACKET_SIZE
    for i in range(max(0, limit)):
        if (
            buf[i] == 0x47
            and buf[i + _TS_PACKET_SIZE] == 0x47
            and buf[i + 2 * _TS_PACKET_SIZE] == 0x47
        ):
            return start + i
    return start


class _WatchHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, server_address, handler_cls, owner: LiveWatchServer):
        self.owner = owner
        self._conn_lock = threading.Lock()
        self._closing = False
        self._active_sockets: set[socket.socket] = set()
        self._active_threads: set[threading.Thread] = set()
        super().__init__(server_address, handler_cls)

    def process_request(self, request, client_address) -> None:
        t = threading.Thread(
            target=self.process_request_thread,
            args=(request, client_address),
            daemon=self.daemon_threads,
        )
        with self._conn_lock:
            if (
                self._closing
                or self.owner.stop_event.is_set()
                or len(self._active_sockets) >= _MAX_CONCURRENT_REQUESTS
            ):
                try:
                    request.sendall(
                        b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Content-Length: 19\r\n"
                        b"Connection: close\r\n\r\n"
                        b"Service Unavailable"
                    )
                except OSError:
                    pass
                try:
                    request.close()
                except OSError:
                    pass
                return
            self._active_sockets.add(request)
            self._active_threads.add(t)
        t.start()

    def process_request_thread(self, request, client_address) -> None:
        cur_thread = threading.current_thread()
        try:
            try:
                request.settimeout(_CLIENT_SOCKET_TIMEOUT_S)
            except OSError:
                pass
            super().process_request_thread(request, client_address)
        finally:
            with self._conn_lock:
                self._active_sockets.discard(request)
                self._active_threads.discard(cur_thread)

    def mark_closing(self) -> None:
        with self._conn_lock:
            self._closing = True

    def abort_active_connections(self) -> list[threading.Thread]:
        with self._conn_lock:
            sockets = list(self._active_sockets)
            threads = list(self._active_threads)
        for sock in sockets:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
            except OSError:
                pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        return threads

    def handle_error(self, request, client_address) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError)):
            return
        if self.owner.stop_event.is_set() and isinstance(exc, OSError):
            return
        super().handle_error(request, client_address)


class _WatchRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = _CLIENT_SOCKET_TIMEOUT_S

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _send_common_headers(
        self,
        content_type: str,
        *,
        content_length: int | None = None,
        cache_control: str = "no-store",
        csp: bool = False,
        extra: dict[str, str] | None = None,
    ) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        if csp:
            self.send_header("Content-Security-Policy", _CSP_HEADER)
        if content_length is not None:
            self.send_header("Content-Length", str(content_length))
        else:
            self.send_header("Connection", "close")
            self.close_connection = True
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache_control: str = "no-store",
        csp: bool = False,
        extra: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        suppress_body = head_only or self.command == "HEAD"
        self.send_response(status)
        self._send_common_headers(
            content_type,
            content_length=len(body),
            cache_control=cache_control,
            csp=csp,
            extra=extra,
        )
        if not suppress_body and body:
            try:
                view = memoryview(body)
                for offset in range(0, len(body), _STREAM_CHUNK_BYTES):
                    if self.server.owner.stop_event.is_set():  # type: ignore[attr-defined]
                        self.close_connection = True
                        break
                    self.wfile.write(view[offset : offset + _STREAM_CHUNK_BYTES])
                self.wfile.flush()
            except OSError:
                self.close_connection = True

    def _check_access(self, *, head_only: bool = False) -> tuple[str, dict[str, list[str]]] | None:
        owner: LiveWatchServer = self.server.owner  # type: ignore[attr-defined]
        host = (self.headers.get("Host") or "").strip().lower()
        allowed_hosts = {f"127.0.0.1:{owner.port}", f"localhost:{owner.port}"}
        if host not in allowed_hosts:
            self._send_bytes(
                HTTPStatus.FORBIDDEN, b"Forbidden", "text/plain; charset=utf-8", head_only=head_only
            )
            return None
        parsed = urlsplit(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if not parts or not hmac.compare_digest(parts[0], owner.token):
            self._send_bytes(
                HTTPStatus.FORBIDDEN, b"Forbidden", "text/plain; charset=utf-8", head_only=head_only
            )
            return None
        rel = "/" + "/".join(parts[1:])
        return rel, parse_qs(parsed.query)

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch(head_only=True)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch(head_only=False)

    def _dispatch(self, *, head_only: bool) -> None:
        owner: LiveWatchServer = self.server.owner  # type: ignore[attr-defined]
        if owner.stop_event.is_set():
            self.close_connection = True
            return
        checked = self._check_access(head_only=head_only)
        if checked is None:
            return
        rel, query = checked

        if rel == "/" and not urlsplit(self.path).path.endswith("/"):
            self._send_bytes(
                HTTPStatus.FOUND,
                b"",
                "text/plain; charset=utf-8",
                extra={"Location": f"/{owner.token}/watch"},
                head_only=head_only,
            )
            return

        if rel in ("/", "/watch"):
            html_path = _ASSETS_DIR / "watch.html"
            if not html_path.is_file():
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Not Found", "text/plain; charset=utf-8", head_only=head_only)
                return
            body = html_path.read_bytes()
            self._send_bytes(
                HTTPStatus.OK,
                body,
                "text/html; charset=utf-8",
                cache_control="no-store",
                csp=True,
                head_only=head_only,
            )
            return

        if rel.startswith("/assets/"):
            asset_name = rel[len("/assets/"):]
            if asset_name not in _ALLOWED_ASSET_FILES:
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Not Found", "text/plain; charset=utf-8", head_only=head_only)
                return
            asset_path = _ASSETS_DIR / asset_name
            if not asset_path.is_file():
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Not Found", "text/plain; charset=utf-8", head_only=head_only)
                return
            body = asset_path.read_bytes()
            ctype = _ASSET_CONTENT_TYPES.get(asset_name, "application/octet-stream")
            self._send_bytes(
                HTTPStatus.OK,
                body,
                ctype,
                cache_control="private, max-age=3600",
                head_only=head_only,
            )
            return

        if rel == "/streams.json":
            payload = owner.streams_payload()
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, body, "application/json; charset=utf-8", head_only=head_only)
            return

        # /streams/<sid>/live.m3u8 | /streams/<sid>/live.ts | /streams/<sid>/seg/<run_gen>/<attempt>/<idx>.ts
        parts = [p for p in rel.split("/") if p]
        if len(parts) < 3 or parts[0] != "streams":
            self._send_bytes(HTTPStatus.NOT_FOUND, b"Not Found", "text/plain; charset=utf-8", head_only=head_only)
            return
        sid = parts[1]
        if not _STREAM_ID_RE.fullmatch(sid):
            self._send_bytes(HTTPStatus.NOT_FOUND, b"Not Found", "text/plain; charset=utf-8", head_only=head_only)
            return
        stream = owner.get_stream(sid)
        if stream is None:
            self._send_bytes(HTTPStatus.NOT_FOUND, b"Stream Not Found", "text/plain; charset=utf-8", head_only=head_only)
            return
        if _is_v2_stream(stream):
            self._dispatch_v2_stream(owner, sid, stream, parts, query, head_only=head_only)
            return
        run_dir = _safe_run_dir(stream.media_root, stream.run_dir)
        if run_dir is None:
            self._send_bytes(HTTPStatus.NOT_FOUND, b"Run Unavailable", "text/plain; charset=utf-8", head_only=head_only)
            return
        run_gen = owner.run_gen_of(run_dir)

        if len(parts) == 3 and parts[2] == "live.m3u8":
            segments, target_dur, _total_bytes = owner.cache.snapshot(stream.media_root, run_dir)
            if not segments:
                if stream.active:
                    self._send_bytes(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        b"Waiting for first segment",
                        "text/plain; charset=utf-8",
                        extra={"Retry-After": "1"},
                        head_only=head_only,
                    )
                else:
                    self._send_bytes(
                        HTTPStatus.NOT_FOUND,
                        b"No HLS segments",
                        "text/plain; charset=utf-8",
                        head_only=head_only,
                    )
                return
            m3u8 = render_hls_playlist(
                segments, target_dur, active=stream.active, run_gen=run_gen
            ).encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK,
                m3u8,
                "application/vnd.apple.mpegurl; charset=utf-8",
                cache_control="no-store",
                head_only=head_only,
            )
            return

        if len(parts) == 6 and parts[2] == "seg" and parts[5].endswith(".ts"):
            req_gen = parts[3]
            attempt = parts[4]
            idx_str = parts[5][:-3]
            if not (_RUN_GEN_RE.fullmatch(req_gen) and hmac.compare_digest(req_gen, run_gen)):
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Stale Run Generation", "text/plain; charset=utf-8", head_only=head_only)
                return
            if not (idx_str.isascii() and idx_str.isdigit()) or len(idx_str) > 10:
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Invalid Segment", "text/plain; charset=utf-8", head_only=head_only)
                return
            try:
                idx = int(idx_str)
            except ValueError:
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Invalid Segment", "text/plain; charset=utf-8", head_only=head_only)
                return
            found = owner.cache.get_segment(stream.media_root, run_dir, attempt, idx)
            if found is None:
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Segment Not Found", "text/plain; charset=utf-8", head_only=head_only)
                return
            _ts_path, seg = found
            self._serve_segment_slice(
                stream.media_root, run_dir, attempt, seg.start, seg.size, head_only=head_only
            )
            return

        if len(parts) == 3 and parts[2] == "live.ts":
            from_mode = (query.get("from") or ["live"])[0].strip().lower()
            if from_mode not in ("live", "start"):
                from_mode = "live"
            self._serve_live_ts(owner, sid, stream, run_dir, from_mode=from_mode, head_only=head_only)
            return

        self._send_bytes(HTTPStatus.NOT_FOUND, b"Not Found", "text/plain; charset=utf-8", head_only=head_only)

    def _dispatch_v2_stream(
        self,
        owner: LiveWatchServer,
        sid: str,
        stream: WatchStream,
        parts: list[str],
        query: dict[str, list[str]],
        *,
        head_only: bool,
    ) -> None:
        if stream.staging_file is None:
            self._send_bytes(HTTPStatus.NOT_FOUND, b"Staging Unavailable", "text/plain; charset=utf-8", head_only=head_only)
            return
        staging_path = _safe_staging_file(stream.media_root, stream.staging_file)
        if staging_path is None:
            self._send_bytes(HTTPStatus.NOT_FOUND, b"Staging Unavailable", "text/plain; charset=utf-8", head_only=head_only)
            return
        run_gen = _staging_run_gen(
            staging_path,
            run_token=stream.run_token,
            segment_index=stream.segment_index,
        )

        if len(parts) == 3 and parts[2] == "live.m3u8":
            segments, ended, target_dur, _total_bytes = _snapshot_v2_index(stream, staging_path)
            is_active = bool(stream.active and not ended)
            if not segments:
                if is_active:
                    self._send_bytes(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        b"Waiting for first segment",
                        "text/plain; charset=utf-8",
                        extra={"Retry-After": "1"},
                        head_only=head_only,
                    )
                else:
                    self._send_bytes(
                        HTTPStatus.NOT_FOUND,
                        b"No HLS segments",
                        "text/plain; charset=utf-8",
                        head_only=head_only,
                    )
                return
            m3u8 = render_hls_playlist(
                segments, target_dur, active=is_active, run_gen=run_gen
            ).encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK,
                m3u8,
                "application/vnd.apple.mpegurl; charset=utf-8",
                cache_control="no-store",
                head_only=head_only,
            )
            return

        if len(parts) == 6 and parts[2] == "seg" and parts[5].endswith(".ts"):
            req_gen = parts[3]
            attempt = parts[4]
            idx_str = parts[5][:-3]
            if not (_RUN_GEN_RE.fullmatch(req_gen) and hmac.compare_digest(req_gen, run_gen)):
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Stale Run Generation", "text/plain; charset=utf-8", head_only=head_only)
                return
            if attempt != "v2" or not (idx_str.isascii() and idx_str.isdigit()) or len(idx_str) > 10:
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Invalid Segment", "text/plain; charset=utf-8", head_only=head_only)
                return
            try:
                idx = int(idx_str)
            except ValueError:
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Invalid Segment", "text/plain; charset=utf-8", head_only=head_only)
                return
            seg = _get_v2_segment(stream, staging_path, idx)
            if seg is None:
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Segment Not Found", "text/plain; charset=utf-8", head_only=head_only)
                return
            self._serve_file_slice(
                lambda: _safe_staging_file(stream.media_root, stream.staging_file),  # type: ignore[arg-type]
                seg.start,
                seg.size,
                head_only=head_only,
                cache_control="no-store",
            )
            return

        if len(parts) == 3 and parts[2] == "live.ts":
            from_mode = (query.get("from") or ["live"])[0].strip().lower()
            if from_mode not in ("live", "start"):
                from_mode = "live"
            self._serve_v2_live_ts(owner, sid, stream, staging_path, from_mode=from_mode, head_only=head_only)
            return

        self._send_bytes(HTTPStatus.NOT_FOUND, b"Not Found", "text/plain; charset=utf-8", head_only=head_only)

    def _serve_file_slice(
        self,
        path_resolver: Callable[[], Path | None],
        start: int,
        size: int,
        *,
        head_only: bool,
        cache_control: str = "private, max-age=3600",
    ) -> None:
        """Read segment bytes into memory and close the file handle BEFORE sending HTTP 200."""
        if start < 0 or size <= 0 or size > _MAX_SEGMENT_BYTES:
            self._send_bytes(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE if size > _MAX_SEGMENT_BYTES else HTTPStatus.BAD_REQUEST,
                b"Segment Too Large" if size > _MAX_SEGMENT_BYTES else b"Invalid Segment Range",
                "text/plain; charset=utf-8",
                head_only=head_only,
            )
            return
        ts_path = path_resolver()
        if ts_path is None:
            self._send_bytes(HTTPStatus.NOT_FOUND, b"Segment Unavailable", "text/plain; charset=utf-8", head_only=head_only)
            return
        if head_only:
            try:
                if ts_path.stat().st_size < start + size:
                    self._send_bytes(HTTPStatus.NOT_FOUND, b"Segment Truncated", "text/plain; charset=utf-8", head_only=True)
                    return
            except OSError:
                self._send_bytes(HTTPStatus.NOT_FOUND, b"Segment Unavailable", "text/plain; charset=utf-8", head_only=True)
                return
            self.send_response(HTTPStatus.OK)
            self._send_common_headers(
                "video/mp2t",
                content_length=size,
                cache_control=cache_control,
            )
            return

        # Open -> read exact slice -> close handle BEFORE writing a single byte over the socket!
        # Bounded semaphore caps concurrent in-memory segment buffers across parallel clients.
        owner: LiveWatchServer = self.server.owner  # type: ignore[attr-defined]
        if not owner._segment_sem.acquire(timeout=10.0):
            self._send_bytes(
                HTTPStatus.SERVICE_UNAVAILABLE,
                b"Too Many Segment Requests",
                "text/plain; charset=utf-8",
            )
            return
        try:
            try:
                with ts_path.open("rb") as fh:
                    fh.seek(start)
                    data = fh.read(size)
            except OSError:
                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    b"Segment Read Failed",
                    "text/plain; charset=utf-8",
                )
                return
            if len(data) != size:
                self._send_bytes(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    b"Segment Incomplete",
                    "text/plain; charset=utf-8",
                )
                return
            self._send_bytes(
                HTTPStatus.OK,
                data,
                "video/mp2t",
                cache_control=cache_control,
            )
        finally:
            owner._segment_sem.release()

    def _serve_segment_slice(
        self,
        media_root: Path,
        run_dir: Path,
        attempt: str,
        start: int,
        size: int,
        *,
        head_only: bool,
    ) -> None:
        self._serve_file_slice(
            lambda: _resolve_anchored_attempt_file(media_root, run_dir, attempt, "capture.ts"),
            start,
            size,
            head_only=head_only,
        )

    def _pick_v2_initial_cursor(
        self,
        stream: WatchStream,
        staging_path: Path,
        from_mode: str,
    ) -> int | None:
        try:
            st_size = staging_path.stat().st_size
        except OSError:
            return None
        if st_size <= 0:
            return None
        if from_mode == "start":
            return 0
        segments, _ended, _td, _tb = _snapshot_v2_index(stream, staging_path)
        if segments:
            anchor = segments[-2] if len(segments) >= 2 else segments[-1]
            return anchor.start
        approx = max(0, st_size - _LIVE_TAIL_FALLBACK_BYTES)
        return find_ts_sync_offset(staging_path, approx)

    def _serve_v2_live_ts(
        self,
        owner: LiveWatchServer,
        sid: str,
        stream: WatchStream,
        staging_path: Path,
        *,
        from_mode: str,
        head_only: bool,
    ) -> None:
        cur_media = stream.media_root
        if stream.staging_file is None:
            self._send_bytes(
                HTTPStatus.NOT_FOUND,
                b"No staging ts",
                "text/plain; charset=utf-8",
                head_only=head_only,
            )
            return
        cur_staging_req = stream.staging_file
        cur_staging = staging_path
        pos = self._pick_v2_initial_cursor(stream, cur_staging, from_mode)
        if pos is None and not head_only:
            wait_until = time.monotonic() + 3.0
            while pos is None and not owner.stop_event.is_set() and time.monotonic() < wait_until:
                live_s = owner.get_stream(sid)
                if not live_s:
                    break
                if _is_v2_stream(live_s):
                    if live_s.staging_file is None:
                        break
                    next_p = _safe_staging_file(live_s.media_root, live_s.staging_file)
                    if next_p is not None:
                        cur_media, cur_staging_req, cur_staging = live_s.media_root, live_s.staging_file, next_p
                    _segs, ended, _td, _tb = _snapshot_v2_index(live_s, cur_staging)
                    if not (live_s.active and not ended):
                        break
                    pos = self._pick_v2_initial_cursor(live_s, cur_staging, from_mode)
                elif not live_s.active:
                    break
                if pos is None:
                    owner.stop_event.wait(0.15)
        if pos is None:
            live_s = owner.get_stream(sid)
            still_active = False
            if live_s and _is_v2_stream(live_s):
                _segs, ended, _td, _tb = _snapshot_v2_index(live_s, cur_staging)
                still_active = bool(live_s.active and not ended)
            if still_active:
                self._send_bytes(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    b"Waiting for staging ts",
                    "text/plain; charset=utf-8",
                    extra={"Retry-After": "1"},
                    head_only=head_only,
                )
            else:
                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    b"No staging ts",
                    "text/plain; charset=utf-8",
                    head_only=head_only,
                )
            return

        self.send_response(HTTPStatus.OK)
        self._send_common_headers("video/mp2t", content_length=None, cache_control="no-store")
        if head_only:
            return

        idle_since: float | None = None
        while not owner.stop_event.is_set():
            ts_path = _safe_staging_file(cur_media, cur_staging_req)
            chunk = b""
            if ts_path is not None:
                try:
                    with ts_path.open("rb") as fh:
                        fh.seek(pos)
                        chunk = fh.read(_STREAM_CHUNK_BYTES)
                except OSError:
                    chunk = b""
            if chunk:
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except OSError:
                    break
                pos += len(chunk)
                idle_since = None
                continue

            cur_stream = owner.get_stream(sid)
            ended = False
            if cur_stream is not None and _is_v2_stream(cur_stream):
                if cur_stream.staging_file is not None:
                    next_p = _safe_staging_file(cur_stream.media_root, cur_stream.staging_file)
                    if next_p is not None and next_p != cur_staging:
                        cur_media = cur_stream.media_root
                        cur_staging_req = cur_stream.staging_file
                        cur_staging = next_p
                        pos = 0
                        idle_since = None
                        continue
                if cur_stream.segment_index is not None:
                    try:
                        _segs, ended, _td = cur_stream.segment_index.snapshot()  # type: ignore[union-attr]
                    except Exception:
                        ended = False

            is_active = bool(cur_stream and cur_stream.active and not ended)
            if not is_active:
                if idle_since is None:
                    idle_since = time.monotonic()
                elif time.monotonic() - idle_since >= 0.4:
                    break
            owner.stop_event.wait(0.15)

    def _pick_initial_ts_cursor(
        self,
        owner: LiveWatchServer,
        media_root: Path,
        run_dir: Path,
        from_mode: str,
    ) -> tuple[str, int] | None:
        attempts = _safe_attempt_dirs(media_root, run_dir)
        candidates: list[tuple[str, Path, int]] = []
        for att_dir in attempts:
            ts_path = _resolve_anchored_attempt_file(media_root, run_dir, att_dir.name, "capture.ts")
            if ts_path is None:
                continue
            try:
                st_size = ts_path.stat().st_size
            except OSError:
                continue
            if st_size > 0:
                candidates.append((att_dir.name, ts_path, st_size))
        if not candidates:
            return None
        if from_mode == "start":
            return candidates[0][0], 0
        att_name, ts_path, st_size = candidates[-1]
        segments, _td, _tb = owner.cache.snapshot(media_root, run_dir)
        att_segs = [s for s in segments if s.attempt == att_name]
        if att_segs:
            anchor = att_segs[-2] if len(att_segs) >= 2 else att_segs[-1]
            return att_name, anchor.start
        approx = max(0, st_size - _LIVE_TAIL_FALLBACK_BYTES)
        return att_name, find_ts_sync_offset(ts_path, approx)

    def _serve_live_ts(
        self,
        owner: LiveWatchServer,
        sid: str,
        stream: WatchStream,
        run_dir: Path,
        *,
        from_mode: str,
        head_only: bool,
    ) -> None:
        cur_media = stream.media_root
        cur_run = run_dir
        cursor = self._pick_initial_ts_cursor(owner, cur_media, cur_run, from_mode)
        if cursor is None and not head_only:
            wait_until = time.monotonic() + 3.0
            while cursor is None and not owner.stop_event.is_set() and time.monotonic() < wait_until:
                live_s = owner.get_stream(sid)
                if not (live_s and live_s.active):
                    break
                next_run = _safe_run_dir(live_s.media_root, live_s.run_dir)
                if next_run is not None:
                    cur_media, cur_run = live_s.media_root, next_run
                owner.stop_event.wait(0.15)
                cursor = self._pick_initial_ts_cursor(owner, cur_media, cur_run, from_mode)
        if cursor is None:
            live_s = owner.get_stream(sid)
            if live_s and live_s.active:
                self._send_bytes(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    b"Waiting for capture.ts",
                    "text/plain; charset=utf-8",
                    extra={"Retry-After": "1"},
                    head_only=head_only,
                )
            else:
                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    b"No capture.ts",
                    "text/plain; charset=utf-8",
                    head_only=head_only,
                )
            return

        self.send_response(HTTPStatus.OK)
        self._send_common_headers("video/mp2t", content_length=None, cache_control="no-store")
        if head_only:
            return

        current_att_name, pos = cursor
        idle_since: float | None = None
        while not owner.stop_event.is_set():
            # Always re-verify full anchor chain media_root -> runs/<rid> -> aNNN -> capture.ts
            ts_path = _resolve_anchored_attempt_file(cur_media, cur_run, current_att_name, "capture.ts")
            chunk = b""
            if ts_path is not None:
                try:
                    with ts_path.open("rb") as fh:
                        fh.seek(pos)
                        chunk = fh.read(_STREAM_CHUNK_BYTES)
                except OSError:
                    chunk = b""
            if chunk:
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except OSError:
                    break
                pos += len(chunk)
                idle_since = None
                continue

            attempts = _safe_attempt_dirs(cur_media, cur_run)
            newer_att: str | None = None
            for att_dir in attempts:
                if att_dir.name > current_att_name:
                    next_ts = _resolve_anchored_attempt_file(cur_media, cur_run, att_dir.name, "capture.ts")
                    if next_ts is not None:
                        try:
                            if next_ts.stat().st_size > 0:
                                newer_att = att_dir.name
                                break
                        except OSError:
                            continue
            if newer_att is not None:
                current_att_name = newer_att
                pos = 0
                idle_since = None
                continue

            cur_stream = owner.get_stream(sid)
            if cur_stream is not None:
                next_run = _safe_run_dir(cur_stream.media_root, cur_stream.run_dir)
                if next_run is not None and next_run != cur_run:
                    next_cursor = self._pick_initial_ts_cursor(owner, cur_stream.media_root, next_run, "start")
                    if next_cursor is not None:
                        cur_media = cur_stream.media_root
                        cur_run = next_run
                        current_att_name, pos = next_cursor
                        idle_since = None
                        continue

            is_active = bool(cur_stream and cur_stream.active)
            if not is_active:
                if idle_since is None:
                    idle_since = time.monotonic()
                elif time.monotonic() - idle_since >= 0.4:
                    break
            owner.stop_event.wait(0.15)


class LiveWatchServer:
    """On-demand loopback HTTP server bridging active live captures to browsers & external players."""

    def __init__(self, streams_provider: Callable[[], list[WatchStream]]):
        self._provider = streams_provider
        self.token = secrets.token_urlsafe(24)
        self.cache = LiveIndexCache()
        self.stop_event = threading.Event()
        self._httpd: _WatchHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._segment_sem = threading.BoundedSemaphore(_MAX_CONCURRENT_SEGMENTS)

    @property
    def port(self) -> int:
        if self._httpd is None:
            return 0
        return int(self._httpd.server_address[1])

    @property
    def running(self) -> bool:
        return self._httpd is not None and not self.stop_event.is_set()

    def run_gen_of(self, run_dir: Path) -> str:
        """Opaque per-session generation token derived from run_id (never leaks filesystem paths)."""
        return hmac.new(
            self.token.encode("utf-8"),
            run_dir.name.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:12]

    def start(self) -> str:
        with self._lock:
            if self._httpd is not None and not self.stop_event.is_set():
                return self.base_url
            self.stop_event.clear()
            httpd = _WatchHTTPServer(("127.0.0.1", 0), _WatchRequestHandler, self)
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True)
            thread.start()
            self._httpd = httpd
            self._thread = thread
            return self.base_url

    def stop(self) -> None:
        with self._lock:
            httpd = self._httpd
            thread = self._thread
            self._httpd = None
            self._thread = None
            self.stop_event.set()
        if httpd is not None:
            httpd.mark_closing()
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if thread is not None:
            thread.join(timeout=3.0)
        req_threads: list[threading.Thread] = []
        if httpd is not None:
            req_threads = httpd.abort_active_connections()
        deadline = time.monotonic() + 3.0
        for req_t in req_threads:
            rem = max(0.0, deadline - time.monotonic())
            req_t.join(timeout=rem)
        self.cache.clear()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/{self.token}"

    def watch_page_url(self, *, episode_id: str = "", theme_mode: str = "") -> str:
        params: list[tuple[str, str]] = []
        if episode_id:
            params.append(("episode", str(episode_id)))
        tm = str(theme_mode or "").strip().lower()
        if tm in ("light", "dark"):
            params.append(("theme", tm))
        if params:
            return f"{self.base_url}/watch?{urlencode(params)}"
        return f"{self.base_url}/watch"

    def hls_url(self, stream_id: str) -> str:
        return f"{self.base_url}/streams/{stream_id}/live.m3u8"

    def ts_url(self, stream_id: str, *, from_mode: str = "live") -> str:
        mode = "start" if from_mode == "start" else "live"
        return f"{self.base_url}/streams/{stream_id}/live.ts?from={mode}"

    def _current_streams(self) -> list[WatchStream]:
        try:
            items = self._provider()
        except Exception:
            return []
        return [s for s in items if isinstance(s, WatchStream) and _STREAM_ID_RE.fullmatch(s.stream_id)]

    def get_stream(self, stream_id: str) -> WatchStream | None:
        for item in self._current_streams():
            if item.stream_id == stream_id:
                return item
        return None

    def streams_payload(self) -> dict:
        out = []
        valid_runs: set[str] = set()
        for s in self._current_streams():
            if _is_v2_stream(s):
                if s.staging_file is None:
                    continue
                staging_path = _safe_staging_file(s.media_root, s.staging_file)
                if staging_path is None:
                    continue
                run_gen = _staging_run_gen(
                    staging_path,
                    run_token=s.run_token,
                    segment_index=s.segment_index,
                )
                segments, ended, _td, total_bytes = _snapshot_v2_index(s, staging_path)
                duration_s = round(sum(seg.duration for seg in segments), 2)
                out.append(
                    {
                        "stream_id": s.stream_id,
                        "run_gen": run_gen,
                        "episode_id": s.episode_id,
                        "title": s.title[:160],
                        "camera": s.camera,
                        "camera_label": s.camera_label,
                        "active": bool(s.active and not ended),
                        "segment_count": len(segments),
                        "duration_s": duration_s,
                        "live_bytes": total_bytes,
                        "has_hls": len(segments) > 0,
                        "has_ts": total_bytes > 0,
                        "hls_url": f"streams/{s.stream_id}/live.m3u8",
                        "ts_url": f"streams/{s.stream_id}/live.ts?from=live",
                    }
                )
                continue
            run_dir = _safe_run_dir(s.media_root, s.run_dir)
            if run_dir is None:
                continue
            valid_runs.add(str(run_dir))
            run_gen = self.run_gen_of(run_dir)
            segments, _td, total_bytes = self.cache.snapshot(s.media_root, run_dir)
            duration_s = round(sum(seg.duration for seg in segments), 2)
            out.append(
                {
                    "stream_id": s.stream_id,
                    "run_gen": run_gen,
                    "episode_id": s.episode_id,
                    "title": s.title[:160],
                    "camera": s.camera,
                    "camera_label": s.camera_label,
                    "active": bool(s.active),
                    "segment_count": len(segments),
                    "duration_s": duration_s,
                    "live_bytes": total_bytes,
                    "has_hls": len(segments) > 0,
                    "has_ts": total_bytes > 0,
                    "hls_url": f"streams/{s.stream_id}/live.m3u8",
                    "ts_url": f"streams/{s.stream_id}/live.ts?from=live",
                }
            )
        self.cache.prune(valid_runs)
        return {"streams": out}


def discover_players() -> dict[str, Path]:
    """Discover locally installed external media players (preferring real executables)."""
    found: dict[str, Path] = {}
    vlc_candidates = [
        Path(r"C:\Program Files\VideoLAN\VLC\vlc.exe"),
        Path(r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe"),
    ]
    for cand in vlc_candidates:
        if cand.is_file():
            found["vlc"] = cand
            break
    if "vlc" not in found:
        which_vlc = shutil.which("vlc")
        if which_vlc:
            found["vlc"] = Path(which_vlc)
    for name in ("ffplay", "mpv"):
        exe = shutil.which(name)
        if exe:
            found[name] = Path(exe)
    return found


def _safe_title(title: str) -> str:
    cleaned = re.sub(r"[\r\n\0]+", " ", str(title or "NATSLIVE")).strip()
    if cleaned.startswith("-"):
        cleaned = " " + cleaned
    return cleaned[:120] or "NATSLIVE"


def build_external_player_cmd(
    player_kind: str,
    executable: Path,
    url: str,
    *,
    title: str = "NATSLIVE",
    muted: bool = False,
    new_instance: bool = False,
) -> list[str]:
    parsed = urlsplit(url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port:
        raise ValueError("仅允许向本地回环地址（127.0.0.1）拉起外部播放器")
    safe_t = _safe_title(title)
    exe_str = str(executable)
    if player_kind == "vlc":
        cmd = [exe_str, "--meta-title", safe_t, "--network-caching=1500"]
        if new_instance:
            cmd.append("--no-one-instance")
        if muted:
            cmd.append("--no-audio")
        cmd.append(url)
        return cmd
    if player_kind == "ffplay":
        cmd = [exe_str, "-window_title", safe_t, "-fflags", "nobuffer", "-flags", "low_delay"]
        if muted:
            cmd.append("-an")
        cmd.append(url)
        return cmd
    if player_kind == "mpv":
        cmd = [exe_str, f"--force-media-title={safe_t}"]
        if muted:
            cmd.append("--mute=yes")
        cmd.append(url)
        return cmd
    raise ValueError(f"不支持的外部播放器类型: {player_kind}")


def launch_external_player(
    player_kind: str,
    url: str,
    *,
    title: str = "NATSLIVE",
    muted: bool = False,
    new_instance: bool = False,
    players: dict[str, Path] | None = None,
) -> subprocess.Popen:
    available = players if players is not None else discover_players()
    exe = available.get(player_kind)
    if exe is None or not exe.is_file():
        raise FileNotFoundError(f"未找到外部播放器：{player_kind}")
    cmd = build_external_player_cmd(
        player_kind,
        exe,
        url,
        title=title,
        muted=muted,
        new_instance=new_instance,
    )
    creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) if os.name == "nt" else 0
    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
