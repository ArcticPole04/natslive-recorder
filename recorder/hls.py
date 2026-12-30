"""V2 unified urllib3 HLS segment engine (M2).

Provides strict M3U8 parsing, variant selection, proxy-aware bounded urllib3
HTTP fetching with manual validated redirects, bounded-memory out-of-order
concurrent segment downloads, strictly in-order disk writes, seamless live
403/401 re-resolve, and a thread-safe in-memory `LiveSegmentIndex`.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import urllib.request
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit

import urllib3

from .api import ProxyConfigError
from .util import (
    StorageError,
    VALID_PROXY_MODES,
    clean_iso_timestamp,
    normalize_proxy_url,
    redact_error,
    resolve_proxy_for_url,
    write_json_atomic,
)

__all__ = [
    "HlsConfig",
    "HlsError",
    "HlsHttpClient",
    "HlsResponse",
    "HlsResult",
    "LiveSegmentIndex",
    "MAX_LIVE_SEGMENT_THREADS",
    "MAX_VOD_SEGMENT_THREADS",
    "MasterPlaylist",
    "MediaPlaylist",
    "Segment",
    "SegmentGap",
    "UnsupportedStreamError",
    "Variant",
    "WrittenSegment",
    "parse_m3u8",
    "record_hls",
    "select_variant",
    "validate_media_uri",
]

MAX_LIVE_SEGMENT_THREADS = 10
MAX_VOD_SEGMENT_THREADS = 32
_RESUME_VERSION = 1
_RESUME_TAIL_BYTES = 64 * 1024
_MAX_RESUME_JSON_BYTES = 2 * 1024 * 1024
_CHECKPOINT_INTERVAL_S = 2.0
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_VALID_GAP_REASONS = frozenset({"FETCH_FAILED", "WINDOW_SKIPPED", "DECLARED_GAP"})

_READ_CHUNK_BYTES = 16 * 1024
_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
_AUTH_EXPIRED_STATUSES = frozenset({401, 403})
_MISSING_STATUSES = frozenset({404, 410})
_SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})
_QUALITY_RE = re.compile(r"^([1-9][0-9]*)p$")
_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_RESOLUTION_RE = re.compile(r"^([0-9]+)[xX]([0-9]+)$")
_PROGRESS_INTERVAL_S = 0.5


class HlsError(RuntimeError):
    """Base error for HLS parsing, transport, and recording failures."""


class _CancelledFetch(HlsError):
    """Internal sentinel raised when an in-flight HTTP fetch is cancelled."""


class _StopSignal:
    """Combines an internal stop event with an optional external cancel event."""

    def __init__(
        self,
        stop_event: threading.Event,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self._stop_event = stop_event
        self._cancel_event = cancel_event

    def is_set(self) -> bool:
        return self._stop_event.is_set() or (
            self._cancel_event is not None and self._cancel_event.is_set()
        )

    def wait(self, timeout: float | None = None) -> bool:
        if self._cancel_event is None:
            return self._stop_event.wait(timeout)
        if self.is_set():
            return True
        if timeout is None:
            while not self.is_set():
                self._stop_event.wait(0.05)
            return True
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self.is_set():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return self.is_set()
            self._stop_event.wait(min(0.05, remaining))


class UnsupportedStreamError(HlsError):
    """Stream uses a layout, encryption, URI, or quality not supported by M2."""


@dataclass(frozen=True)
class Variant:
    uri: str
    bandwidth: int
    width: int | None
    height: int | None
    audio_group: str = ""
    video_group: str = ""


@dataclass(frozen=True)
class Segment:
    seq: int
    uri: str
    duration: float
    discontinuity: bool = False
    pdt_ts: float | None = None
    gap: bool = False


@dataclass(frozen=True)
class MasterPlaylist:
    variants: tuple[Variant, ...]
    separate_av_groups: frozenset[str]


@dataclass(frozen=True)
class MediaPlaylist:
    segments: tuple[Segment, ...]
    media_sequence: int
    target_duration_s: float | None
    is_endlist: bool
    discontinuity_sequence: int = 0


@dataclass(frozen=True)
class WrittenSegment:
    seq: int
    byte_offset: int
    byte_len: int
    duration: float
    discontinuity: bool = False
    pdt_ts: float | None = None


class LiveSegmentIndex:
    """Thread-safe bounded in-memory index of written segments for live consumers."""

    DEFAULT_MAX_SEGMENTS = 4096

    def __init__(self, *, max_segments: int = DEFAULT_MAX_SEGMENTS) -> None:
        cap = max(1, int(max_segments))
        self._lock = threading.Lock()
        self._max_segments = cap
        self._segments: deque[WrittenSegment] = deque()
        self._base_index = 0
        self._ended = False
        self._target_duration_s: float | None = None

    @property
    def base_index(self) -> int:
        with self._lock:
            return self._base_index

    def append(self, seg: WrittenSegment) -> None:
        with self._lock:
            if len(self._segments) >= self._max_segments:
                self._segments.popleft()
                self._base_index += 1
            self._segments.append(seg)

    def set_target_duration(self, target_duration_s: float | None) -> None:
        with self._lock:
            self._target_duration_s = target_duration_s

    def mark_ended(self) -> None:
        with self._lock:
            self._ended = True

    def snapshot(self) -> tuple[list[WrittenSegment], bool, float | None]:
        with self._lock:
            return list(self._segments), self._ended, self._target_duration_s

    def snapshot_window(self) -> tuple[list[WrittenSegment], bool, float | None, int]:
        with self._lock:
            return list(self._segments), self._ended, self._target_duration_s, self._base_index


@dataclass(frozen=True)
class SegmentGap:
    seq: int
    duration_s: float
    reason: str  # "FETCH_FAILED" | "WINDOW_SKIPPED" | "DECLARED_GAP"
    playlist_index: int | None = None
    media_offset_s: float | None = None
    segment_uri: str = ""
    detail: str = ""


def _sanitize_segment_name(uri: str) -> str:
    """Extract a secret-free TS filename/path label from a media segment URI."""
    raw = str(uri or "").strip()
    if not raw:
        return ""
    try:
        path = urlsplit(raw).path
    except ValueError:
        return ""
    cleaned = path.strip("/")
    if not cleaned:
        return ""
    name = cleaned.rsplit("/", 1)[-1].strip()
    if not name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return ""
    return name[:120]


def _is_strict_int(value: object) -> bool:
    return type(value) is int


def _is_strict_finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


@dataclass(frozen=True)
class HlsConfig:
    mode: str = "live"
    quality: str = "best"
    segment_threads: int = 4
    connect_timeout_s: float = 5.0
    read_timeout_s: float = 6.0
    segment_max_attempts: int = 4
    playlist_timeout_s: float = 10.0
    stall_timeout_s: float = 90.0
    max_runtime_s: float | None = 14400.0
    max_segment_bytes: int = 32 * 1024 * 1024
    max_playlist_bytes: int = 4 * 1024 * 1024
    max_buffer_bytes: int = 48 * 1024 * 1024
    write_buffer_bytes: int = 256 * 1024
    max_re_resolves: int = 6
    re_resolve_cooldown_s: float = 2.0
    retry_backoff_base_s: float = 0.25
    poll_min_s: float = 0.4
    poll_max_s: float = 3.0
    proxy_mode: str = "system"
    proxy_url: str = ""

    def validate(self) -> None:
        if self.mode not in ("live", "vod"):
            raise ValueError(f"INVALID_MODE: {self.mode!r}")
        if not isinstance(self.quality, str) or (
            self.quality != "best" and not _QUALITY_RE.fullmatch(self.quality)
        ):
            raise ValueError(f"INVALID_QUALITY: {self.quality!r}")
        max_threads = MAX_VOD_SEGMENT_THREADS if self.mode == "vod" else MAX_LIVE_SEGMENT_THREADS
        if not _is_strict_int(self.segment_threads) or not (1 <= self.segment_threads <= max_threads):
            raise ValueError(f"INVALID_SEGMENT_THREADS: {self.segment_threads!r}")
        for name in (
            "connect_timeout_s",
            "read_timeout_s",
            "playlist_timeout_s",
            "stall_timeout_s",
            "poll_min_s",
            "poll_max_s",
        ):
            val = getattr(self, name)
            if not _is_strict_finite_number(val) or float(val) <= 0.0:
                raise ValueError(f"INVALID_{name.upper()}: {val!r}")
        if float(self.poll_max_s) < float(self.poll_min_s):
            raise ValueError("INVALID_POLL_RANGE: poll_max_s < poll_min_s")
        if self.max_runtime_s is not None:
            if not _is_strict_finite_number(self.max_runtime_s) or float(self.max_runtime_s) <= 0.0:
                raise ValueError(f"INVALID_MAX_RUNTIME_S: {self.max_runtime_s!r}")
        for name in ("re_resolve_cooldown_s", "retry_backoff_base_s"):
            val = getattr(self, name)
            if not _is_strict_finite_number(val) or float(val) < 0.0:
                raise ValueError(f"INVALID_{name.upper()}: {val!r}")
        if not _is_strict_int(self.segment_max_attempts) or self.segment_max_attempts < 1:
            raise ValueError(f"INVALID_SEGMENT_MAX_ATTEMPTS: {self.segment_max_attempts!r}")
        if not _is_strict_int(self.max_re_resolves) or self.max_re_resolves < 0:
            raise ValueError(f"INVALID_MAX_RE_RESOLVES: {self.max_re_resolves!r}")
        for name in (
            "max_segment_bytes",
            "max_playlist_bytes",
            "max_buffer_bytes",
            "write_buffer_bytes",
        ):
            val = getattr(self, name)
            if not _is_strict_int(val) or val < 1:
                raise ValueError(f"INVALID_{name.upper()}: {val!r}")
        if not isinstance(self.proxy_mode, str) or self.proxy_mode not in VALID_PROXY_MODES:
            raise ValueError(f"INVALID_PROXY_MODE: {self.proxy_mode!r}")
        if not isinstance(self.proxy_url, str):
            raise ValueError(f"INVALID_PROXY_URL: {self.proxy_url!r}")
        if self.proxy_mode == "custom":
            normalize_proxy_url(self.proxy_url)


@dataclass
class HlsResult:
    staging_path: Path
    mode: str
    ended_cleanly: bool
    cancelled: bool
    stop_reason: str
    bytes_written: int
    duration_s: float
    expected_duration_s: float
    segments_written: int
    segments_missing: int
    gaps: list[SegmentGap] = field(default_factory=list)
    discontinuities: int = 0
    reconnects: int = 0
    first_pdt_ts: float | None = None
    last_pdt_end_ts: float | None = None
    selected_height: int | None = None
    target_duration_s: float | None = None
    playlist_start_seq: int | None = None
    playlist_total_segments: int | None = None
    error: str = ""
    resumed: bool = False
    resumed_bytes: int = 0
    resumed_segments: int = 0


@dataclass(frozen=True)
class HlsResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    final_url: str


def validate_media_uri(url: str) -> str:
    """Validate that a media URI is HTTP(S), has a hostname, and has no userinfo or control chars."""
    if not isinstance(url, str):
        raise UnsupportedStreamError("INVALID_URI")
    if any(ch in url for ch in ("\r", "\n", "\x00")):
        raise UnsupportedStreamError("INVALID_URI")
    candidate = url.strip()
    if not candidate:
        raise UnsupportedStreamError("INVALID_URI")
    try:
        parts = urlsplit(candidate)
    except ValueError as exc:
        raise UnsupportedStreamError("INVALID_URI") from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise UnsupportedStreamError("UNSUPPORTED_URI")
    if not parts.hostname:
        raise UnsupportedStreamError("INVALID_URI")
    if parts.username is not None or parts.password is not None:
        raise UnsupportedStreamError("INVALID_URI")
    try:
        port = parts.port
    except ValueError:
        raise UnsupportedStreamError("INVALID_URI") from None
    if port is not None and not (1 <= port <= 65535):
        raise UnsupportedStreamError("INVALID_URI")
    return candidate


def _url_origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    default_port = 443 if scheme == "https" else 80
    return scheme, host, parts.port or default_port


def _parse_attrs(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _ATTR_RE.finditer(raw):
        key = match.group(1).upper()
        val = match.group(2)
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1]
        attrs[key] = val
    return attrs


def _parse_int_attr(raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _parse_pdt_epoch(raw: str) -> float | None:
    cleaned = clean_iso_timestamp(raw.strip())
    if not cleaned:
        return None
    try:
        return datetime.fromisoformat(cleaned.replace("Z", "+00:00").replace("z", "+00:00")).timestamp()
    except ValueError:
        return None


def _is_m4s_uri(uri: str) -> bool:
    return urlsplit(uri).path.lower().endswith(".m4s")


def parse_m3u8(text: str, base_uri: str) -> MasterPlaylist | MediaPlaylist:
    """Parse an HLS Master or Media M3U8 playlist strictly."""
    validated_base = validate_media_uri(base_uri)
    lines = [line.strip() for line in text.lstrip("\ufeff").splitlines()]
    non_empty = [line for line in lines if line]
    if not non_empty or non_empty[0] != "#EXTM3U":
        raise UnsupportedStreamError("UNSUPPORTED_PLAYLIST")

    is_master = any(
        line.startswith("#EXT-X-STREAM-INF:") or line.startswith("#EXT-X-MEDIA:")
        for line in non_empty
    )

    if is_master:
        separate_av_groups: set[str] = set()
        variants: list[Variant] = []
        pending_stream_inf: dict[str, str] | None = None
        for line in non_empty:
            if line.startswith("#EXT-X-I-FRAMES-ONLY"):
                raise UnsupportedStreamError("UNSUPPORTED_PLAYLIST")
            if line.startswith("#EXT-X-I-FRAME-STREAM-INF:"):
                continue
            if line.startswith("#EXT-X-MEDIA:"):
                attrs = _parse_attrs(line.split(":", 1)[1])
                media_type = attrs.get("TYPE", "").upper()
                group_id = attrs.get("GROUP-ID", "")
                media_uri = attrs.get("URI", "")
                if media_type in ("AUDIO", "VIDEO") and group_id and media_uri:
                    separate_av_groups.add(group_id)
                continue
            if line.startswith("#EXT-X-STREAM-INF:"):
                pending_stream_inf = _parse_attrs(line.split(":", 1)[1])
                continue
            if line.startswith("#"):
                continue
            if pending_stream_inf is not None:
                abs_uri = validate_media_uri(urljoin(validated_base, line))
                bw = _parse_int_attr(pending_stream_inf.get("BANDWIDTH"))
                if bw is None:
                    bw = _parse_int_attr(pending_stream_inf.get("AVERAGE-BANDWIDTH")) or 0
                if bw < 0:
                    raise UnsupportedStreamError("UNSUPPORTED_PLAYLIST")
                width: int | None = None
                height: int | None = None
                res_raw = pending_stream_inf.get("RESOLUTION", "")
                if res_raw:
                    res_match = _RESOLUTION_RE.fullmatch(res_raw.strip())
                    if res_match:
                        width = int(res_match.group(1))
                        height = int(res_match.group(2))
                variants.append(
                    Variant(
                        uri=abs_uri,
                        bandwidth=bw,
                        width=width,
                        height=height,
                        audio_group=pending_stream_inf.get("AUDIO", ""),
                        video_group=pending_stream_inf.get("VIDEO", ""),
                    )
                )
                pending_stream_inf = None
        if not variants:
            raise UnsupportedStreamError("UNSUPPORTED_PLAYLIST")
        return MasterPlaylist(
            variants=tuple(variants),
            separate_av_groups=frozenset(separate_av_groups),
        )

    media_sequence = 0
    discontinuity_sequence = 0
    target_duration_s: float | None = None
    is_endlist = False
    segments: list[Segment] = []
    seq = 0
    pending_duration: float | None = None
    pending_discontinuity = False
    pending_pdt: float | None = None
    pending_gap = False

    for line in non_empty:
        if line.startswith("#EXT-X-I-FRAMES-ONLY"):
            raise UnsupportedStreamError("UNSUPPORTED_PLAYLIST")
        if line.startswith("#EXT-X-KEY:"):
            attrs = _parse_attrs(line.split(":", 1)[1])
            if attrs.get("METHOD", "").upper() != "NONE":
                raise UnsupportedStreamError("UNSUPPORTED_ENCRYPTION")
            continue
        if line.startswith("#EXT-X-MAP:") or line.startswith("#EXT-X-BYTERANGE:"):
            raise UnsupportedStreamError("UNSUPPORTED_LAYOUT")
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            parsed = _parse_int_attr(line.split(":", 1)[1])
            if parsed is None or parsed < 0:
                raise UnsupportedStreamError("UNSUPPORTED_PLAYLIST")
            media_sequence = parsed
            seq = parsed
            continue
        if line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE:"):
            parsed = _parse_int_attr(line.split(":", 1)[1])
            if parsed is None or parsed < 0:
                raise UnsupportedStreamError("UNSUPPORTED_PLAYLIST")
            discontinuity_sequence = parsed
            continue
        if line.startswith("#EXT-X-TARGETDURATION:"):
            raw_td = line.split(":", 1)[1].strip()
            try:
                td_val = float(raw_td)
            except ValueError as exc:
                raise UnsupportedStreamError("INVALID_DURATION") from exc
            if not math.isfinite(td_val) or td_val <= 0.0:
                raise UnsupportedStreamError("INVALID_DURATION")
            target_duration_s = td_val
            continue
        if line.startswith("#EXT-X-ENDLIST"):
            is_endlist = True
            continue
        if line.startswith("#EXT-X-DISCONTINUITY"):
            pending_discontinuity = True
            continue
        if line.startswith("#EXT-X-GAP"):
            pending_gap = True
            continue
        if line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            pending_pdt = _parse_pdt_epoch(line.split(":", 1)[1])
            continue
        if line.startswith("#EXTINF:"):
            dur_part = line.split(":", 1)[1].split(",", 1)[0].strip()
            try:
                dur_val = float(dur_part)
            except ValueError as exc:
                raise UnsupportedStreamError("INVALID_DURATION") from exc
            if not math.isfinite(dur_val) or dur_val <= 0.0:
                raise UnsupportedStreamError("INVALID_DURATION")
            pending_duration = dur_val
            continue
        if line.startswith("#"):
            continue
        abs_uri = validate_media_uri(urljoin(validated_base, line))
        if _is_m4s_uri(abs_uri):
            raise UnsupportedStreamError("UNSUPPORTED_LAYOUT")
        if pending_duration is None:
            raise UnsupportedStreamError("INVALID_DURATION")
        segments.append(
            Segment(
                seq=seq,
                uri=abs_uri,
                duration=pending_duration,
                discontinuity=pending_discontinuity,
                pdt_ts=pending_pdt,
                gap=pending_gap,
            )
        )
        seq += 1
        pending_duration = None
        pending_discontinuity = False
        pending_pdt = None
        pending_gap = False

    return MediaPlaylist(
        segments=tuple(segments),
        media_sequence=media_sequence,
        target_duration_s=target_duration_s,
        is_endlist=is_endlist,
        discontinuity_sequence=discontinuity_sequence,
    )


def select_variant(master: MasterPlaylist, quality: str = "best") -> Variant:
    """Select a variant from a MasterPlaylist by quality ('best' or '<N>p')."""
    if not master.variants:
        raise UnsupportedStreamError("QUALITY_UNAVAILABLE")
    if quality == "best":
        chosen = max(master.variants, key=lambda v: (v.height or 0, v.bandwidth))
    else:
        match = _QUALITY_RE.fullmatch(quality)
        if not match:
            raise UnsupportedStreamError("QUALITY_UNAVAILABLE")
        target_height = int(match.group(1))
        candidates = [v for v in master.variants if v.height == target_height]
        if not candidates:
            raise UnsupportedStreamError("QUALITY_UNAVAILABLE")
        chosen = max(candidates, key=lambda v: v.bandwidth)

    if chosen.audio_group in master.separate_av_groups or chosen.video_group in master.separate_av_groups:
        raise UnsupportedStreamError("SEPARATE_AV_TRACKS")
    return chosen


def _strip_auth_headers(headers: dict[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    return {
        k: v
        for k, v in headers.items()
        if k.lower() != "x-authorization"
    }


class HlsHttpClient:
    """Thread-safe, proxy-aware urllib3 HTTP client with validated redirects and bounded reads."""

    def __init__(
        self,
        *,
        pool_maxsize: int = 10,
        proxy_mode: str = "system",
        proxy_url: str = "",
    ) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._pool_maxsize = max(2, int(pool_maxsize))
        self._proxy_mode = proxy_mode
        self._proxy_url = proxy_url
        self._direct: urllib3.PoolManager | None = None
        self._proxies: dict[tuple[str, str], urllib3.ProxyManager] = {}

    def __enter__(self) -> HlsHttpClient:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            direct = self._direct
            self._direct = None
            proxies = list(self._proxies.values())
            self._proxies.clear()
        if direct is not None:
            direct.clear()
        for manager in proxies:
            manager.clear()

    def _manager_for(self, url: str) -> urllib3.PoolManager | urllib3.ProxyManager:
        validate_media_uri(url)
        resolved = resolve_proxy_for_url(
            url,
            proxy_mode=self._proxy_mode,
            proxy_url=self._proxy_url,
            getproxies_fn=urllib.request.getproxies,
            proxy_bypass_fn=urllib.request.proxy_bypass,
        )
        if resolved is not None:
            sanitized, basic_auth = resolved
            proxy_headers = (
                urllib3.make_headers(proxy_basic_auth=basic_auth)
                if basic_auth is not None
                else None
            )
            auth_key = proxy_headers.get("proxy-authorization", "") if proxy_headers else ""
            cache_key = (sanitized, auth_key)
            with self._lock:
                if self._closed:
                    raise RuntimeError("TRANSPORT_CLOSED")
                manager = self._proxies.get(cache_key)
                if manager is None:
                    kwargs = {"maxsize": self._pool_maxsize}
                    if proxy_headers:
                        manager = urllib3.ProxyManager(sanitized, proxy_headers=proxy_headers, **kwargs)
                    else:
                        manager = urllib3.ProxyManager(sanitized, **kwargs)
                    self._proxies[cache_key] = manager
                return manager
        with self._lock:
            if self._closed:
                raise RuntimeError("TRANSPORT_CLOSED")
            if self._direct is None:
                self._direct = urllib3.PoolManager(maxsize=self._pool_maxsize)
            return self._direct

    def get(
        self,
        url: str,
        *,
        connect_timeout: float = 5.0,
        read_timeout: float = 6.0,
        max_bytes: int = 32 * 1024 * 1024,
        headers: dict[str, str] | None = None,
        cancel_event: threading.Event | _StopSignal | None = None,
    ) -> HlsResponse:
        current_url = validate_media_uri(url)
        safe_headers = _strip_auth_headers(headers)
        timeout = urllib3.Timeout(connect=connect_timeout, read=read_timeout)
        limit = max(0, int(max_bytes))

        for hop in range(_MAX_REDIRECTS + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise _CancelledFetch("CANCELLED")
            manager = self._manager_for(current_url)
            resp = manager.request(
                "GET",
                current_url,
                headers=safe_headers,
                retries=False,
                redirect=False,
                preload_content=False,
                timeout=timeout,
            )
            status = int(resp.status)
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            if status in _REDIRECT_STATUSES:
                location = resp_headers.get("location", "")
                resp.close()
                if not location:
                    raise HlsError("INVALID_REDIRECT")
                if hop >= _MAX_REDIRECTS:
                    raise HlsError("TOO_MANY_REDIRECTS")
                next_url = validate_media_uri(urljoin(current_url, location))
                if _url_origin(next_url) != _url_origin(current_url):
                    safe_headers = {
                        k: v
                        for k, v in safe_headers.items()
                        if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
                    }
                current_url = next_url
                continue

            close_conn = False
            try:
                read_fn = getattr(resp, "read1", resp.read)
                chunks: list[bytes] = []
                total = 0
                remaining = limit
                while remaining > 0:
                    if cancel_event is not None and cancel_event.is_set():
                        close_conn = True
                        raise _CancelledFetch("CANCELLED")
                    chunk = read_fn(min(_READ_CHUNK_BYTES, remaining))
                    if cancel_event is not None and cancel_event.is_set():
                        close_conn = True
                        raise _CancelledFetch("CANCELLED")
                    if not chunk:
                        if getattr(resp, "length_remaining", None) not in (None, 0):
                            # Decoder (e.g. gzip) may buffer header bytes before yielding output.
                            chunk = resp.read(1)
                            if not chunk:
                                break
                        else:
                            break
                    if len(chunk) > remaining:
                        close_conn = True
                        raise HlsError("RESPONSE_TOO_LARGE")
                    chunks.append(chunk)
                    total += len(chunk)
                    remaining = limit - total
                if remaining == 0:
                    if cancel_event is not None and cancel_event.is_set():
                        close_conn = True
                        raise _CancelledFetch("CANCELLED")
                    extra = read_fn(1)
                    if cancel_event is not None and cancel_event.is_set():
                        close_conn = True
                        raise _CancelledFetch("CANCELLED")
                    if extra:
                        close_conn = True
                        raise HlsError("RESPONSE_TOO_LARGE")
                return HlsResponse(
                    status=status,
                    headers=resp_headers,
                    body=b"".join(chunks),
                    final_url=current_url,
                )
            except BaseException:
                close_conn = True
                raise
            finally:
                if close_conn:
                    resp.close()
                else:
                    resp.release_conn()

        raise HlsError("TOO_MANY_REDIRECTS")


@dataclass
class _FetchedSegment:
    seq: int
    duration: float
    discontinuity: bool
    pdt_ts: float | None
    data: bytes | None = None
    missing_reason: str = ""
    auth_expired: bool = False
    generation: int = 0
    error: str = ""


def _wait_interruptible(seconds: float, cancel_event: threading.Event | _StopSignal | None) -> bool:
    """Sleep up to `seconds`; return True if cancelled."""
    if seconds <= 0:
        return bool(cancel_event and cancel_event.is_set())
    if cancel_event is not None:
        return cancel_event.wait(seconds)
    time.sleep(seconds)
    return False


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _resolve_media_playlist(
    url: str,
    cfg: HlsConfig,
    client: HlsHttpClient,
) -> tuple[str, MediaPlaylist, int | None, int]:
    """Fetch `url` (resolving Master -> Media if needed).

    Returns (media_url, media_playlist, selected_height, http_status).
    """
    resp = client.get(
        url,
        connect_timeout=cfg.connect_timeout_s,
        read_timeout=cfg.playlist_timeout_s,
        max_bytes=cfg.max_playlist_bytes,
    )
    if resp.status != 200:
        return resp.final_url, MediaPlaylist((), 0, None, False), None, resp.status

    text = resp.body.decode("utf-8", errors="replace")
    parsed = parse_m3u8(text, resp.final_url)
    if isinstance(parsed, MediaPlaylist):
        return resp.final_url, parsed, None, 200

    variant = select_variant(parsed, cfg.quality)
    child_resp = client.get(
        variant.uri,
        connect_timeout=cfg.connect_timeout_s,
        read_timeout=cfg.playlist_timeout_s,
        max_bytes=cfg.max_playlist_bytes,
    )
    if child_resp.status != 200:
        return child_resp.final_url, MediaPlaylist((), 0, None, False), variant.height, child_resp.status

    child_text = child_resp.body.decode("utf-8", errors="replace")
    child_parsed = parse_m3u8(child_text, child_resp.final_url)
    if not isinstance(child_parsed, MediaPlaylist):
        raise UnsupportedStreamError("UNSUPPORTED_PLAYLIST")
    return child_resp.final_url, child_parsed, variant.height, 200


def _fetch_segment_with_retries(
    seg: Segment,
    cfg: HlsConfig,
    client: HlsHttpClient,
    generation: int,
    cancel_event: threading.Event | _StopSignal | None,
) -> _FetchedSegment:
    last_err = ""
    for attempt in range(cfg.segment_max_attempts):
        if cancel_event is not None and cancel_event.is_set():
            return _FetchedSegment(
                seq=seg.seq,
                duration=seg.duration,
                discontinuity=seg.discontinuity,
                pdt_ts=seg.pdt_ts,
                missing_reason="CANCELLED",
                generation=generation,
            )
        try:
            resp = client.get(
                seg.uri,
                connect_timeout=cfg.connect_timeout_s,
                read_timeout=cfg.read_timeout_s,
                max_bytes=cfg.max_segment_bytes,
                cancel_event=cancel_event,
            )
            if resp.status == 200:
                return _FetchedSegment(
                    seq=seg.seq,
                    duration=seg.duration,
                    discontinuity=seg.discontinuity,
                    pdt_ts=seg.pdt_ts,
                    data=resp.body,
                    generation=generation,
                )
            if resp.status in _AUTH_EXPIRED_STATUSES:
                return _FetchedSegment(
                    seq=seg.seq,
                    duration=seg.duration,
                    discontinuity=seg.discontinuity,
                    pdt_ts=seg.pdt_ts,
                    auth_expired=True,
                    generation=generation,
                    error=f"HTTP_{resp.status}",
                )
            if resp.status in _MISSING_STATUSES:
                return _FetchedSegment(
                    seq=seg.seq,
                    duration=seg.duration,
                    discontinuity=seg.discontinuity,
                    pdt_ts=seg.pdt_ts,
                    missing_reason="FETCH_FAILED",
                    generation=generation,
                    error=f"HTTP_{resp.status}",
                )
            last_err = f"HTTP_{resp.status}"
            if resp.status not in _RETRYABLE_STATUSES:
                break
        except _CancelledFetch:
            return _FetchedSegment(
                seq=seg.seq,
                duration=seg.duration,
                discontinuity=seg.discontinuity,
                pdt_ts=seg.pdt_ts,
                missing_reason="CANCELLED",
                generation=generation,
            )
        except ProxyConfigError:
            raise
        except (UnsupportedStreamError, ValueError) as exc:
            last_err = redact_error(exc)
            break
        except HlsError as exc:
            last_err = redact_error(exc)
            if "RESPONSE_TOO_LARGE" in str(exc):
                break
        except (urllib3.exceptions.HTTPError, OSError, RuntimeError) as exc:
            last_err = redact_error(exc)

        if attempt + 1 < cfg.segment_max_attempts:
            delay = cfg.retry_backoff_base_s * (2 ** attempt)
            if _wait_interruptible(delay, cancel_event):
                return _FetchedSegment(
                    seq=seg.seq,
                    duration=seg.duration,
                    discontinuity=seg.discontinuity,
                    pdt_ts=seg.pdt_ts,
                    missing_reason="CANCELLED",
                    generation=generation,
                )

    return _FetchedSegment(
        seq=seg.seq,
        duration=seg.duration,
        discontinuity=seg.discontinuity,
        pdt_ts=seg.pdt_ts,
        missing_reason="FETCH_FAILED",
        generation=generation,
        error=last_err,
    )


def _vod_playlist_fingerprint(playlist: MediaPlaylist) -> str:
    """Stable SHA-256 fingerprint of a VOD media playlist ignoring signed query params/hosts."""
    h = hashlib.sha256()
    h.update(f"mseq={playlist.media_sequence};n={len(playlist.segments)}\n".encode("ascii"))
    for seg in playlist.segments:
        path_only = urlsplit(seg.uri).path
        h.update(
            f"{seg.seq}|{path_only}|{round(seg.duration, 3):.3f}|{int(seg.discontinuity)}|{int(seg.gap)}\n".encode(
                "utf-8"
            )
        )
    return h.hexdigest()


def _try_load_vod_resume(
    out_path: Path,
    resume_path: Path,
    cfg: HlsConfig,
    playlist: MediaPlaylist,
    selected_height: int | None,
    fingerprint: str,
) -> dict | None:
    """Validate and load a VOD resume checkpoint alongside its partial `.ts` file."""
    if not playlist.segments:
        return None
    if out_path.is_symlink() or resume_path.is_symlink():
        return None
    if not out_path.is_file() or not resume_path.is_file():
        return None
    try:
        if resume_path.stat().st_size > _MAX_RESUME_JSON_BYTES:
            return None
        data = json.loads(resume_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("version") is not _RESUME_VERSION and (
        type(data.get("version")) is not int or data.get("version") != _RESUME_VERSION
    ):
        return None
    if data.get("mode") != "vod":
        return None
    if data.get("quality") != cfg.quality:
        return None
    if data.get("selected_height") != selected_height:
        return None
    if data.get("playlist_fingerprint") != fingerprint:
        return None
    if not _is_strict_int(data.get("media_sequence")) or data["media_sequence"] != playlist.media_sequence:
        return None
    if not _is_strict_int(data.get("total_segments")) or data["total_segments"] != len(playlist.segments):
        return None

    bytes_written = data.get("bytes_written")
    segments_written = data.get("segments_written")
    segments_missing = data.get("segments_missing")
    discontinuities = data.get("discontinuities")
    next_write_seq = data.get("next_write_seq")
    duration_s = data.get("duration_s")
    expected_duration_s = data.get("expected_duration_s")
    first_pdt_ts = data.get("first_pdt_ts")
    last_pdt_end_ts = data.get("last_pdt_end_ts")
    tail_sha256 = data.get("tail_sha256")
    raw_gaps = data.get("gaps")

    if not _is_strict_int(bytes_written) or bytes_written <= 0:
        return None
    if not _is_strict_int(segments_written) or segments_written < 0:
        return None
    if not _is_strict_int(segments_missing) or segments_missing < 0:
        return None
    if not _is_strict_int(discontinuities) or discontinuities < 0:
        return None
    if not _is_strict_int(next_write_seq):
        return None
    first_seq = playlist.segments[0].seq
    last_seq = playlist.segments[-1].seq
    if not (first_seq < next_write_seq <= last_seq + 1):
        return None
    if segments_written + segments_missing != (next_write_seq - first_seq):
        return None
    if not _is_strict_finite_number(duration_s) or float(duration_s) < 0.0:
        return None
    if not _is_strict_finite_number(expected_duration_s) or float(expected_duration_s) < 0.0:
        return None
    if first_pdt_ts is not None and not _is_strict_finite_number(first_pdt_ts):
        return None
    if last_pdt_end_ts is not None and not _is_strict_finite_number(last_pdt_end_ts):
        return None
    if not isinstance(tail_sha256, str) or not _HEX64_RE.fullmatch(tail_sha256):
        return None
    if not isinstance(raw_gaps, list) or len(raw_gaps) != segments_missing:
        return None

    vod_meta_by_seq: dict[int, tuple[int, float, str]] = {}
    acc_off = 0.0
    for idx, seg in enumerate(playlist.segments, start=1):
        vod_meta_by_seq[seg.seq] = (idx, round(acc_off, 3), _sanitize_segment_name(seg.uri))
        acc_off += float(seg.duration)

    gaps: list[SegmentGap] = []
    seen_gap_seqs: set[int] = set()
    for entry in raw_gaps:
        if not isinstance(entry, dict):
            return None
        g_seq = entry.get("seq")
        g_dur = entry.get("duration_s")
        g_reason = entry.get("reason")
        if not _is_strict_int(g_seq) or not (first_seq <= g_seq < next_write_seq):
            return None
        if g_seq in seen_gap_seqs:
            return None
        if not _is_strict_finite_number(g_dur) or float(g_dur) < 0.0:
            return None
        if not isinstance(g_reason, str) or g_reason not in _VALID_GAP_REASONS:
            return None
        meta_idx, meta_off, meta_uri = vod_meta_by_seq.get(g_seq, (None, None, ""))
        g_idx = entry.get("playlist_index")
        if g_idx is not None:
            if not _is_strict_int(g_idx) or g_idx < 1:
                return None
        else:
            g_idx = meta_idx
        g_off = entry.get("media_offset_s")
        if g_off is not None:
            if not _is_strict_finite_number(g_off) or float(g_off) < 0.0:
                return None
            g_off_val: float | None = float(g_off)
        else:
            g_off_val = meta_off
        g_uri_raw = entry.get("segment_uri")
        if g_uri_raw is not None:
            if not isinstance(g_uri_raw, str):
                return None
            # Prefer current playlist's segment filename; never fall back to raw/signed URI text.
            g_uri = meta_uri or _sanitize_segment_name(g_uri_raw)
        else:
            g_uri = meta_uri
        g_detail_raw = entry.get("detail")
        if g_detail_raw is not None and not isinstance(g_detail_raw, str):
            return None
        g_detail = redact_error(g_detail_raw, limit=160) if isinstance(g_detail_raw, str) and g_detail_raw.strip() else ""
        seen_gap_seqs.add(g_seq)
        gaps.append(
            SegmentGap(
                seq=g_seq,
                duration_s=float(g_dur),
                reason=g_reason,
                playlist_index=g_idx,
                media_offset_s=g_off_val,
                segment_uri=g_uri,
                detail=g_detail,
            )
        )

    try:
        file_size = out_path.stat().st_size
        if file_size < bytes_written:
            return None
        tail_len = min(bytes_written, _RESUME_TAIL_BYTES)
        tail_offset = bytes_written - tail_len
        with out_path.open("rb") as fh:
            fh.seek(tail_offset)
            tail_bytes = fh.read(tail_len)
        if len(tail_bytes) != tail_len:
            return None
    except OSError:
        return None

    if hashlib.sha256(tail_bytes).hexdigest() != tail_sha256:
        return None

    return {
        "bytes_written": bytes_written,
        "segments_written": segments_written,
        "segments_missing": segments_missing,
        "discontinuities": discontinuities,
        "next_write_seq": next_write_seq,
        "duration_s": float(duration_s),
        "expected_duration_s": float(expected_duration_s),
        "first_pdt_ts": float(first_pdt_ts) if first_pdt_ts is not None else None,
        "last_pdt_end_ts": float(last_pdt_end_ts) if last_pdt_end_ts is not None else None,
        "gaps": gaps,
        "gap_seqs": seen_gap_seqs,
        "tail_bytes": tail_bytes,
    }


def _write_vod_checkpoint(
    resume_path: Path,
    cfg: HlsConfig,
    playlist: MediaPlaylist,
    fingerprint: str,
    result: HlsResult,
    next_write_seq: int,
    tail_ring: bytearray,
) -> None:
    if resume_path.is_symlink():
        return
    committed_gaps = [
        g for g in sorted(result.gaps, key=lambda x: x.seq) if g.seq < next_write_seq
    ]
    committed_missing = len(committed_gaps)
    committed_expected_dur = result.duration_s + sum(g.duration_s for g in committed_gaps)
    payload = {
        "version": _RESUME_VERSION,
        "mode": "vod",
        "quality": cfg.quality,
        "selected_height": result.selected_height,
        "media_sequence": playlist.media_sequence,
        "total_segments": len(playlist.segments),
        "next_write_seq": next_write_seq,
        "bytes_written": result.bytes_written,
        "duration_s": result.duration_s,
        "expected_duration_s": committed_expected_dur,
        "segments_written": result.segments_written,
        "segments_missing": committed_missing,
        "gaps": [
            {
                "seq": g.seq,
                "duration_s": g.duration_s,
                "reason": g.reason,
                "playlist_index": g.playlist_index,
                "media_offset_s": g.media_offset_s,
                "segment_uri": g.segment_uri,
                "detail": g.detail,
            }
            for g in committed_gaps
        ],
        "discontinuities": result.discontinuities,
        "first_pdt_ts": result.first_pdt_ts,
        "last_pdt_end_ts": result.last_pdt_end_ts,
        "playlist_fingerprint": fingerprint,
        "tail_sha256": hashlib.sha256(tail_ring).hexdigest(),
    }
    write_json_atomic(resume_path, payload)


def record_hls(
    url: str,
    staging_path: str | Path,
    cfg: HlsConfig,
    *,
    cancel_event: threading.Event | None = None,
    re_resolve: Callable[[], str] | None = None,
    segment_index: LiveSegmentIndex | None = None,
    on_progress: Callable[[dict], None] | None = None,
    http_client: HlsHttpClient | None = None,
    resume_state_path: str | Path | None = None,
) -> HlsResult:
    """Record an HLS live or VOD stream into a staging file (with optional VOD resume)."""
    cfg.validate()
    initial_url = validate_media_uri(url)
    out_path = Path(staging_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.is_symlink():
        raise HlsError("INVALID_STAGING_PATH")
    resume_path = Path(resume_state_path) if (cfg.mode == "vod" and resume_state_path is not None) else None

    own_client = http_client is None
    client = http_client if http_client is not None else HlsHttpClient(
        pool_maxsize=max(10, cfg.segment_threads * 2 + 2),
        proxy_mode=cfg.proxy_mode,
        proxy_url=cfg.proxy_url,
    )

    result = HlsResult(
        staging_path=out_path,
        mode=cfg.mode,
        ended_cleanly=False,
        cancelled=False,
        stop_reason="",
        bytes_written=0,
        duration_s=0.0,
        expected_duration_s=0.0,
        segments_written=0,
        segments_missing=0,
    )

    start_mono = time.monotonic()
    last_activity_mono = start_mono
    last_progress_mono = 0.0
    last_checkpoint_mono = 0.0
    last_re_resolve_mono = -1e9
    url_generation = 0
    max_in_flight = max(2, cfg.segment_threads * 2)

    file_obj = None
    created_file = False
    failed_with_exception = False
    executor: ThreadPoolExecutor | None = None
    stop_event = threading.Event()
    stop_signal = _StopSignal(stop_event, cancel_event)
    tail_ring = bytearray()
    vod_fingerprint = ""
    initial_playlist: MediaPlaylist | None = None
    next_write_seq = 0
    checkpoint_dirty = False

    def _save_checkpoint_safe() -> None:
        nonlocal last_checkpoint_mono, checkpoint_dirty
        if (
            cfg.mode != "vod"
            or resume_path is None
            or initial_playlist is None
            or not vod_fingerprint
            or result.bytes_written <= 0
            or file_obj is None
        ):
            return
        try:
            _write_vod_checkpoint(
                resume_path,
                cfg,
                initial_playlist,
                vod_fingerprint,
                result,
                next_write_seq,
                tail_ring,
            )
            last_checkpoint_mono = time.monotonic()
            checkpoint_dirty = False
        except (OSError, StorageError):
            pass

    try:
        media_url, playlist, selected_height, status = _resolve_media_playlist(
            initial_url, cfg, client
        )
        if status in _AUTH_EXPIRED_STATUSES and cfg.mode == "live" and re_resolve is not None and cfg.max_re_resolves > 0:
            try:
                new_url = validate_media_uri(re_resolve())
            except Exception as exc:
                result.error = redact_error(exc)
                result.stop_reason = "FATAL_ERROR"
                return result
            result.reconnects += 1
            url_generation += 1
            last_re_resolve_mono = time.monotonic()
            media_url, playlist, selected_height, status = _resolve_media_playlist(
                new_url, cfg, client
            )
        if status != 200:
            raise HlsError(f"PLAYLIST_HTTP_{status}")

        if cfg.mode == "vod" and not playlist.is_endlist:
            raise UnsupportedStreamError("FINITE_MEDIA_PLAYLIST_REQUIRED")

        initial_playlist = playlist
        resumed_state: dict | None = None
        if cfg.mode == "vod" and resume_path is not None:
            vod_fingerprint = _vod_playlist_fingerprint(playlist)
            resumed_state = _try_load_vod_resume(
                out_path,
                resume_path,
                cfg,
                playlist,
                selected_height,
                vod_fingerprint,
            )
            if resumed_state is not None:
                file_obj = out_path.open("r+b", buffering=cfg.write_buffer_bytes)
                file_obj.truncate(resumed_state["bytes_written"])
                file_obj.seek(resumed_state["bytes_written"])
                tail_ring[:] = resumed_state["tail_bytes"]
            else:
                if out_path.exists() and not out_path.is_symlink():
                    out_path.unlink(missing_ok=True)
                if resume_path.exists() and not resume_path.is_symlink():
                    resume_path.unlink(missing_ok=True)
                file_obj = out_path.open("xb", buffering=cfg.write_buffer_bytes)
                created_file = True
        else:
            file_obj = out_path.open("xb", buffering=cfg.write_buffer_bytes)
            created_file = True

        result.selected_height = selected_height
        result.target_duration_s = playlist.target_duration_s
        if segment_index is not None:
            segment_index.set_target_duration(playlist.target_duration_s)

        is_endlist = playlist.is_endlist
        pending_segments: dict[int, Segment] = {}
        latest_uris: dict[int, str] = {}
        submitted_seqs: set[int] = set()
        recorded_gap_seqs: set[int] = set()
        auth_retried_seqs: set[int] = set()
        in_flight: dict[Future[_FetchedSegment], tuple[Segment, int]] = {}
        in_flight_seqs: set[int] = set()
        ready_map: dict[int, _FetchedSegment] = {}
        buffer_bytes = 0

        playlist_start_seq = (
            playlist.segments[0].seq if playlist.segments else playlist.media_sequence
        )
        result.playlist_start_seq = playlist_start_seq
        vod_seg_meta: dict[int, tuple[int, float, str]] = {}
        vod_total_segments: int | None = None
        vod_expected_duration_s: float = 0.0
        if cfg.mode == "vod":
            vod_total_segments = len(playlist.segments)
            result.playlist_total_segments = vod_total_segments
            acc_off = 0.0
            for idx, seg in enumerate(playlist.segments, start=1):
                vod_seg_meta[seg.seq] = (idx, round(acc_off, 3), _sanitize_segment_name(seg.uri))
                acc_off += float(seg.duration)
            vod_expected_duration_s = acc_off

        gap_idx_by_seq: dict[int, int] = {}
        if resumed_state is not None:
            result.bytes_written = resumed_state["bytes_written"]
            result.duration_s = resumed_state["duration_s"]
            result.expected_duration_s = resumed_state["expected_duration_s"]
            result.segments_written = resumed_state["segments_written"]
            result.segments_missing = resumed_state["segments_missing"]
            result.discontinuities = resumed_state["discontinuities"]
            result.first_pdt_ts = resumed_state["first_pdt_ts"]
            result.last_pdt_end_ts = resumed_state["last_pdt_end_ts"]
            result.gaps = list(resumed_state["gaps"])
            for g_i, g_obj in enumerate(result.gaps):
                gap_idx_by_seq[g_obj.seq] = g_i
            result.resumed = True
            result.resumed_bytes = resumed_state["bytes_written"]
            result.resumed_segments = resumed_state["segments_written"]
            recorded_gap_seqs.update(resumed_state["gap_seqs"])
            next_write_seq = resumed_state["next_write_seq"]
            highest_seen_seq = next_write_seq - 1
        elif playlist.segments:
            next_write_seq = playlist.segments[0].seq
            highest_seen_seq = playlist.segments[0].seq - 1
        else:
            next_write_seq = playlist.media_sequence
            highest_seen_seq = playlist.media_sequence - 1

        in_order_offset_s = float(result.expected_duration_s)

        def _record_gap(
            seq: int,
            dur: float,
            reason: str,
            *,
            uri: str = "",
            detail: str = "",
        ) -> None:
            if seq in recorded_gap_seqs:
                return
            recorded_gap_seqs.add(seq)
            if seq in vod_seg_meta:
                pl_idx, media_off, seg_name = vod_seg_meta[seq]
            else:
                pl_idx = (seq - playlist_start_seq + 1) if seq >= playlist_start_seq else None
                media_off = None
                seg_name = _sanitize_segment_name(uri or latest_uris.get(seq, ""))
            if not seg_name and uri:
                seg_name = _sanitize_segment_name(uri)
            clean_detail = redact_error(detail, limit=160) if detail else ""
            gap_idx_by_seq[seq] = len(result.gaps)
            result.gaps.append(
                SegmentGap(
                    seq=seq,
                    duration_s=dur,
                    reason=reason,
                    playlist_index=pl_idx,
                    media_offset_s=media_off,
                    segment_uri=seg_name,
                    detail=clean_detail,
                )
            )
            result.segments_missing += 1
            result.expected_duration_s += dur

        def _ingest_playlist(pl: MediaPlaylist, *, is_initial: bool = False) -> None:
            nonlocal highest_seen_seq, is_endlist, last_activity_mono
            if pl.target_duration_s is not None:
                result.target_duration_s = pl.target_duration_s
                if segment_index is not None:
                    segment_index.set_target_duration(pl.target_duration_s)
            if pl.is_endlist:
                is_endlist = True

            est_dur = pl.target_duration_s or 2.0
            if not is_initial and cfg.mode == "live" and pl.media_sequence > highest_seen_seq + 1:
                for skipped_seq in range(highest_seen_seq + 1, pl.media_sequence):
                    if skipped_seq in submitted_seqs or skipped_seq in ready_map:
                        continue
                    _record_gap(skipped_seq, est_dur, "WINDOW_SKIPPED")
                    ready_map[skipped_seq] = _FetchedSegment(
                        seq=skipped_seq,
                        duration=est_dur,
                        discontinuity=False,
                        pdt_ts=None,
                        missing_reason="WINDOW_SKIPPED",
                    )
                    submitted_seqs.add(skipped_seq)
                highest_seen_seq = pl.media_sequence - 1

            for seg in pl.segments:
                if seg.seq > highest_seen_seq:
                    highest_seen_seq = seg.seq
                    last_activity_mono = time.monotonic()
                if seg.seq < next_write_seq:
                    continue
                latest_uris[seg.seq] = seg.uri
                if seg.seq in submitted_seqs or seg.seq in ready_map:
                    continue
                if seg.gap:
                    _record_gap(seg.seq, seg.duration, "DECLARED_GAP", uri=seg.uri)
                    ready_map[seg.seq] = _FetchedSegment(
                        seq=seg.seq,
                        duration=seg.duration,
                        discontinuity=seg.discontinuity,
                        pdt_ts=seg.pdt_ts,
                        missing_reason="DECLARED_GAP",
                    )
                    submitted_seqs.add(seg.seq)
                    continue
                pending_segments[seg.seq] = seg
            if cfg.mode == "live" and highest_seen_seq >= playlist_start_seq:
                result.playlist_total_segments = highest_seen_seq - playlist_start_seq + 1

        def _do_re_resolve() -> bool:
            nonlocal media_url, url_generation, last_re_resolve_mono, last_activity_mono
            if cfg.mode != "live" or re_resolve is None or result.reconnects >= cfg.max_re_resolves:
                return False
            since_last = time.monotonic() - last_re_resolve_mono
            if since_last < cfg.re_resolve_cooldown_s:
                if _wait_interruptible(cfg.re_resolve_cooldown_s - since_last, stop_signal):
                    return False
            try:
                new_url = validate_media_uri(re_resolve())
            except Exception as exc:
                result.error = redact_error(exc)
                return False
            result.reconnects += 1
            url_generation += 1
            last_re_resolve_mono = time.monotonic()
            try:
                new_media_url, new_pl, new_height, new_status = _resolve_media_playlist(
                    new_url, cfg, client
                )
            except Exception as exc:
                result.error = redact_error(exc)
                return False
            if new_status != 200:
                result.error = f"RE_RESOLVE_HTTP_{new_status}"
                return False
            media_url = new_media_url
            if new_height is not None:
                result.selected_height = new_height
            _ingest_playlist(new_pl, is_initial=False)
            last_activity_mono = time.monotonic()
            return True

        def _emit_progress(force: bool = False) -> None:
            nonlocal last_progress_mono
            if on_progress is None:
                return
            now = time.monotonic()
            if not force and (now - last_progress_mono) < _PROGRESS_INTERVAL_S:
                return
            last_progress_mono = now
            try:
                on_progress(
                    {
                        "bytes_written": result.bytes_written,
                        "duration_s": result.duration_s,
                        "expected_duration_s": (
                            vod_expected_duration_s
                            if cfg.mode == "vod" and vod_expected_duration_s > 0
                            else result.expected_duration_s
                        ),
                        "segments_written": result.segments_written,
                        "resumed_segments": result.resumed_segments,
                        "segments_missing": result.segments_missing,
                        "segments_total": (
                            vod_total_segments
                            if cfg.mode == "vod"
                            else result.playlist_total_segments
                        ),
                        "reconnects": result.reconnects,
                        "elapsed_s": now - start_mono,
                    }
                )
            except Exception:
                pass

        def _drain_ready() -> None:
            nonlocal next_write_seq, buffer_bytes, last_activity_mono, checkpoint_dirty, in_order_offset_s
            written_batch: list[WrittenSegment] = []
            wrote_any = False
            advanced = False
            while next_write_seq in ready_map:
                if ready_map[next_write_seq].missing_reason == "CANCELLED":
                    break
                item = ready_map.pop(next_write_seq)
                if item.data is not None:
                    byte_offset = result.bytes_written
                    byte_len = len(item.data)
                    buffer_bytes -= byte_len
                    file_obj.write(item.data)
                    if cfg.mode == "vod" and resume_path is not None:
                        if byte_len >= _RESUME_TAIL_BYTES:
                            tail_ring[:] = item.data[-_RESUME_TAIL_BYTES:]
                        else:
                            tail_ring.extend(item.data)
                            if len(tail_ring) > _RESUME_TAIL_BYTES:
                                del tail_ring[:-_RESUME_TAIL_BYTES]
                    result.bytes_written += byte_len
                    result.duration_s += item.duration
                    result.expected_duration_s += item.duration
                    in_order_offset_s += item.duration
                    result.segments_written += 1
                    if item.discontinuity:
                        result.discontinuities += 1
                    if item.pdt_ts is not None:
                        if result.first_pdt_ts is None:
                            result.first_pdt_ts = item.pdt_ts
                        result.last_pdt_end_ts = item.pdt_ts + item.duration
                    if segment_index is not None:
                        written_batch.append(
                            WrittenSegment(
                                seq=item.seq,
                                byte_offset=byte_offset,
                                byte_len=byte_len,
                                duration=item.duration,
                                discontinuity=item.discontinuity,
                                pdt_ts=item.pdt_ts,
                            )
                        )
                    last_activity_mono = time.monotonic()
                    wrote_any = True
                else:
                    g_pos = gap_idx_by_seq.get(item.seq)
                    if g_pos is not None:
                        cur_gap = result.gaps[g_pos]
                        if cur_gap.media_offset_s is None:
                            result.gaps[g_pos] = SegmentGap(
                                seq=cur_gap.seq,
                                duration_s=cur_gap.duration_s,
                                reason=cur_gap.reason,
                                playlist_index=cur_gap.playlist_index,
                                media_offset_s=round(in_order_offset_s, 3),
                                segment_uri=cur_gap.segment_uri,
                                detail=cur_gap.detail,
                            )
                    in_order_offset_s += item.duration
                drained_seq = next_write_seq
                next_write_seq += 1
                submitted_seqs.discard(drained_seq)
                latest_uris.pop(drained_seq, None)
                pending_segments.pop(drained_seq, None)
                recorded_gap_seqs.discard(drained_seq)
                gap_idx_by_seq.pop(drained_seq, None)
                advanced = True
            if wrote_any:
                file_obj.flush()
                checkpoint_dirty = True
                if segment_index is not None:
                    for ws in written_batch:
                        segment_index.append(ws)
                _emit_progress(force=False)
                if (
                    cfg.mode == "vod"
                    and resume_path is not None
                    and (time.monotonic() - last_checkpoint_mono) >= _CHECKPOINT_INTERVAL_S
                ):
                    _save_checkpoint_safe()
            elif advanced and result.bytes_written > 0:
                checkpoint_dirty = True

        def _submit_available() -> None:
            if not pending_segments:
                return
            # Deadlock-free rule: head-of-line `next_write_seq` is ALWAYS admitted.
            if (
                next_write_seq in pending_segments
                and next_write_seq not in in_flight_seqs
                and next_write_seq not in ready_map
            ):
                seg = pending_segments.pop(next_write_seq)
                submitted_seqs.add(seg.seq)
                in_flight_seqs.add(seg.seq)
                fut = executor.submit(
                    _fetch_segment_with_retries, seg, cfg, client, url_generation, stop_signal
                )
                in_flight[fut] = (seg, url_generation)

            for seq in sorted(pending_segments):
                if len(in_flight) >= max_in_flight or buffer_bytes >= cfg.max_buffer_bytes:
                    break
                seg = pending_segments.pop(seq)
                submitted_seqs.add(seg.seq)
                in_flight_seqs.add(seg.seq)
                fut = executor.submit(
                    _fetch_segment_with_retries, seg, cfg, client, url_generation, stop_signal
                )
                in_flight[fut] = (seg, url_generation)

        def _handle_completed_future(fut: Future[_FetchedSegment]) -> None:
            nonlocal buffer_bytes
            seg, _gen = in_flight.pop(fut)
            in_flight_seqs.discard(seg.seq)
            item = fut.result()

            if item.auth_expired:
                if (
                    cfg.mode == "live"
                    and re_resolve is not None
                    and seg.seq not in auth_retried_seqs
                ):
                    auth_retried_seqs.add(seg.seq)
                    refreshed = False
                    if item.generation < url_generation and seg.seq in latest_uris:
                        refreshed = True
                    else:
                        refreshed = _do_re_resolve()
                    if refreshed and seg.seq in latest_uris:
                        new_seg = Segment(
                            seq=seg.seq,
                            uri=latest_uris[seg.seq],
                            duration=seg.duration,
                            discontinuity=seg.discontinuity,
                            pdt_ts=seg.pdt_ts,
                            gap=seg.gap,
                        )
                        submitted_seqs.discard(seg.seq)
                        pending_segments[seg.seq] = new_seg
                        return
                _record_gap(
                    seg.seq,
                    seg.duration,
                    "FETCH_FAILED",
                    uri=seg.uri,
                    detail=item.error,
                )
                ready_map[seg.seq] = item
                return

            if item.data is None:
                if item.missing_reason != "CANCELLED":
                    _record_gap(
                        seg.seq,
                        seg.duration,
                        "FETCH_FAILED",
                        uri=seg.uri,
                        detail=item.error,
                    )
                ready_map[seg.seq] = item
                return

            buffer_bytes += len(item.data)
            ready_map[seg.seq] = item

        _ingest_playlist(playlist, is_initial=True)
        if result.resumed:
            _emit_progress(force=True)
        executor = ThreadPoolExecutor(max_workers=cfg.segment_threads)
        next_poll_mono = time.monotonic() + _clamp(
            (result.target_duration_s or 2.0) / 2.0,
            cfg.poll_min_s,
            cfg.poll_max_s,
        )

        while True:
            _drain_ready()

            if cancel_event is not None and cancel_event.is_set():
                stop_event.set()
                result.cancelled = True
                result.stop_reason = "CANCELLED"
                break

            now = time.monotonic()
            if cfg.max_runtime_s is not None and (now - start_mono) >= cfg.max_runtime_s:
                stop_event.set()
                result.stop_reason = "MAX_RUNTIME"
                break

            _submit_available()

            if not in_flight and not pending_segments:
                if is_endlist:
                    _drain_ready()
                    result.ended_cleanly = True
                    result.stop_reason = "VOD_COMPLETE" if cfg.mode == "vod" else "ENDLIST"
                    break
                if (now - last_activity_mono) >= cfg.stall_timeout_s:
                    stop_event.set()
                    result.stop_reason = "STALL_TIMEOUT"
                    break

            if cfg.mode == "live" and not is_endlist and now >= next_poll_mono:
                try:
                    pl_resp = client.get(
                        media_url,
                        connect_timeout=cfg.connect_timeout_s,
                        read_timeout=cfg.playlist_timeout_s,
                        max_bytes=cfg.max_playlist_bytes,
                        cancel_event=stop_signal,
                    )
                    if pl_resp.status == 200:
                        pl_text = pl_resp.body.decode("utf-8", errors="replace")
                        parsed_pl = parse_m3u8(pl_text, pl_resp.final_url)
                        if isinstance(parsed_pl, MediaPlaylist):
                            media_url = pl_resp.final_url
                            _ingest_playlist(parsed_pl, is_initial=False)
                    elif pl_resp.status in _AUTH_EXPIRED_STATUSES:
                        _do_re_resolve()
                except _CancelledFetch:
                    if cancel_event is not None and cancel_event.is_set():
                        result.cancelled = True
                        result.stop_reason = "CANCELLED"
                        break
                except UnsupportedStreamError:
                    raise
                except Exception as exc:
                    result.error = redact_error(exc)
                poll_delay = _clamp(
                    (result.target_duration_s or 2.0) / 2.0,
                    cfg.poll_min_s,
                    cfg.poll_max_s,
                )
                next_poll_mono = time.monotonic() + poll_delay
                _drain_ready()
                _submit_available()

            if in_flight:
                wait_timeout = 0.05
                if cfg.mode == "live" and not is_endlist:
                    wait_timeout = max(0.01, min(wait_timeout, next_poll_mono - time.monotonic()))
                done, _ = wait(
                    list(in_flight.keys()),
                    timeout=wait_timeout,
                    return_when=FIRST_COMPLETED,
                )
                for fut in done:
                    _handle_completed_future(fut)
                _drain_ready()
            else:
                if is_endlist:
                    continue
                delay = max(0.01, next_poll_mono - time.monotonic())
                delay = min(delay, 0.1)
                if _wait_interruptible(delay, stop_signal):
                    if cancel_event is not None and cancel_event.is_set():
                        result.cancelled = True
                        result.stop_reason = "CANCELLED"
                    break

        file_obj.flush()
        os.fsync(file_obj.fileno())
        if cfg.mode == "vod" and resume_path is not None and result.bytes_written > 0:
            _save_checkpoint_safe()
        result.gaps.sort(key=lambda g: g.seq)
        _emit_progress(force=True)
        return result
    except BaseException:
        failed_with_exception = True
        raise
    finally:
        stop_event.set()
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        if file_obj is not None:
            if (
                failed_with_exception
                and checkpoint_dirty
                and cfg.mode == "vod"
                and resume_path is not None
                and result.bytes_written > 0
            ):
                try:
                    file_obj.flush()
                    os.fsync(file_obj.fileno())
                    _save_checkpoint_safe()
                except (OSError, StorageError):
                    pass
            file_obj.close()
        if created_file and result.bytes_written == 0 and (failed_with_exception or result.cancelled):
            out_path.unlink(missing_ok=True)
            if resume_path is not None and not resume_path.is_symlink():
                resume_path.unlink(missing_ok=True)
        if segment_index is not None:
            segment_index.mark_ended()
        if own_client:
            client.close()
