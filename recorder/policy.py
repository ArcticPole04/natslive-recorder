"""Supervisor configuration, strict validation, and timeout alignment policy."""
from __future__ import annotations

import math
from dataclasses import dataclass, field


def validate_thread_count(value, *, allow_none: bool = False) -> int | None:
    if value is None and allow_none:
        return None
    if type(value) is not int or not (1 <= value <= 10):
        raise ValueError("INVALID_RETRY_BUDGET")
    return value


def validate_segment_timeout(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("INVALID_TIMEOUT")
    try:
        seconds = float(value)
    except (OverflowError, ValueError):
        raise ValueError("INVALID_TIMEOUT") from None
    if not math.isfinite(seconds) or not (1.0 <= seconds <= 60.0):
        raise ValueError("INVALID_TIMEOUT")
    return seconds


@dataclass
class SupervisorConfig:
    live_backend: str = "streamlink"
    vod_backend: str = "n_m3u8dl_re"
    streamlink_pythonpath: str = ""
    n_m3u8dl_exe: str = ""
    streamlink_retry_streams: int = 2
    streamlink_retry_max: int = 3
    streamlink_segment_attempts: int = 12
    streamlink_playlist_reload_attempts: int = 10
    streamlink_segment_threads: int = 1
    n_m3u8dl_thread_count: int | None = None
    n_m3u8dl_retry_count: int = 20
    restart_max: int = 10
    restart_base_s: float = 2.0
    restart_cap_s: float = 30.0
    poll_interval_s: float = 0.2
    extra_headers: dict[str, str] = field(default_factory=dict)
    startup_timeout_s: float = 90
    stall_timeout_s: float = 90
    streamlink_segment_timeout: float = 6.0
    max_runtime_s: float = 14400

    def validate(self):
        for value in (self.startup_timeout_s, self.stall_timeout_s, self.max_runtime_s, self.poll_interval_s):
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(value) or value <= 0:
                raise ValueError("INVALID_TIMEOUT")
        validate_segment_timeout(self.streamlink_segment_timeout)
        validate_thread_count(self.streamlink_segment_threads)
        validate_thread_count(self.n_m3u8dl_thread_count, allow_none=True)
        if not (0 <= self.restart_max <= 50
                and 1 <= self.streamlink_segment_attempts <= 100 and 1 <= self.streamlink_playlist_reload_attempts <= 100
                and 1 <= self.n_m3u8dl_retry_count <= 100 and 0 <= self.restart_base_s <= self.restart_cap_s <= 300):
            raise ValueError("INVALID_RETRY_BUDGET")


def effective_streamlink_timeouts(cfg: SupervisorConfig) -> tuple[float, float]:
    stream_t = min(float(cfg.stall_timeout_s), 75.0)
    seg_t = min(float(cfg.streamlink_segment_timeout), stream_t * 0.5)
    return seg_t, stream_t
