"""One bounded attempt loop for CLI, monitoring and diagnostics."""
from __future__ import annotations

import math
import queue
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .backend import ALERTS, EngineError, capture, clean_transient, prepare_vod
from .credential import CredentialError
from .retry import RetryError
from .util import build_logger, error_record, utc_stamp, write_json_atomic

LOG = build_logger("recorder.supervisor")
_ALLOWED_ALERT_CODES = frozenset(name for name, _ in ALERTS)
_KNOWN_SOURCE_REASONS = frozenset(
    {"ARCHIVE_NOT_READY", "STREAM_TARGET_NOT_FOUND", "UNBOUND_EPISODE", "AMBIGUOUS_STREAM_TARGET"}
)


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


# Kept for legacy, isolated research scripts. Production uses the instrumented worker.
def build_streamlink_cmd(cfg: SupervisorConfig, url: str, out_path: Path) -> list[str]:
    seg_t, stream_t = effective_streamlink_timeouts(cfg)
    forbidden = {"authorization", "x-authorization", "cookie"}
    cmd = [
        sys.executable, "-m", "streamlink",
        "--retry-streams", str(cfg.streamlink_retry_streams),
        "--retry-max", str(max(1, cfg.streamlink_retry_max)),
        "--stream-segment-attempts", str(cfg.streamlink_segment_attempts),
        "--hls-playlist-reload-attempts", str(cfg.streamlink_playlist_reload_attempts),
        "--stream-segment-threads", str(cfg.streamlink_segment_threads),
        "--stream-segment-timeout", str(seg_t),
        "--stream-timeout", str(stream_t),
        "--skip",
    ]
    for k, v in cfg.extra_headers.items():
        if k.lower() in forbidden:
            continue  # media requests never carry credentials on the command line
        cmd += ["--http-header", f"{k}={v}"]
    cmd += ["-o", str(out_path), url, "best"]
    return cmd


def bounded_resolve(fn, timeout):
    """Control-plane I/O can finish after timeout but can never start a recorder."""
    response = queue.Queue(maxsize=1)

    def run():
        try:
            response.put((fn(), None))
        except Exception as exc:
            response.put((None, exc))

    threading.Thread(target=run, daemon=True).start()
    try:
        value, error = response.get(timeout=max(0, timeout))
    except queue.Empty:
        raise subprocess.TimeoutExpired("resolve", timeout) from None
    if error is not None:
        raise error
    return value


class Supervisor:
    def __init__(self, resolver, mode, cfg, out_dir, task_name, log_dir=None, *,
                 note=None, request=None, assertion=None, reuse=None, on_alert=None):
        self.resolver = resolver
        self.mode = mode
        self.cfg = cfg
        self.task_name = task_name
        self.note = note or (lambda item: None)
        self.on_alert = on_alert
        self.request = request
        self.quality = request["quality"] if request else "best"
        self.assertion = assertion
        self.reuse = reuse
        self.out_dir = Path(out_dir).resolve()
        if request is None:  # standalone diagnostics must also be isolated
            self.out_dir = self.out_dir / "runs" / uuid.uuid4().hex
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.stop_event = threading.Event()
        self.child_pid = self._proc = None
        self.bounds = (None, None)

    def run(self, max_runtime_s=None):
        self.cfg.validate()
        limit = self.cfg.max_runtime_s if max_runtime_s is None else float(max_runtime_s)
        if not math.isfinite(limit) or limit <= 0:
            raise ValueError("INVALID_RUNTIME")
        start = time.monotonic()
        deadline = start + limit
        attempts, previous, reason = [], None, "STOPPED"
        for n in range(self.cfg.restart_max + 1):
            if self.stop_event.is_set():
                reason = "STOPPED"
                break
            if time.monotonic() >= deadline:
                reason = "RUNTIME_LIMIT"
                break
            directory = self.out_dir / f"a{n:03d}"
            directory.mkdir(exist_ok=False)
            t0 = time.monotonic()
            item = dict(attempt=n, started_at=utc_stamp(), exit_code=None, reason="RESOLVING",
                        stage="resolve", output=str(directory / "capture.ts"))
            self.note(item)
            try:
                open_until = min(deadline, t0 + self.cfg.startup_timeout_s)
                desc = bounded_resolve(self.resolver, open_until - time.monotonic())
                camera = str(desc.streaming_type).casefold().replace("_", "-")
                item["camera"] = camera
                if desc.mode != self.mode or (self.request and (str(desc.episode_id) != self.request["episode"]
                       or (camera != self.request["camera"] and not
                           (self.request["camera"] == "main" and camera == "unknown" and self.mode == "live")))):
                    raise EngineError("SOURCE_TARGET_MISMATCH")
                self.bounds = (getattr(desc, "started_at", None), getattr(desc, "ended_at", None))
                plan = None
                if self.mode == "vod":
                    item["stage"] = "plan"
                    plan = prepare_vod(self.cfg, desc.url, self.quality, self.assertion,
                                       max(0, open_until - time.monotonic()))
                    if n == 0 and self.reuse is not None:
                        previous = self.reuse(plan["plan_sha256"])
                item["stage"] = "start"
                if previous:
                    item.update(reason="ALREADY_COMPLETE", plan_sha256=plan["plan_sha256"])
                elif self.stop_event.is_set():
                    item["reason"] = "STOPPED"
                else:
                    capture(self, directory, desc, item, deadline, plan, open_until=open_until)
            except subprocess.TimeoutExpired as exc:
                item["reason"] = "RUNTIME_LIMIT" if time.monotonic() >= deadline else "RESOLVE_TIMEOUT"
                item["error"] = error_record(exc)
                LOG.warning("attempt %d failed at %s: %s: %s", n, item.get("stage"),
                            item["error"]["type"], item["error"]["message"])
            except CredentialError as exc:
                item["reason"] = exc.kind.value
                item["error"] = error_record(exc)
                LOG.warning("attempt %d failed at %s: %s: %s", n, item.get("stage"),
                            item["error"]["type"], item["error"]["message"])
            except RetryError as exc:
                # The inner request policy has already spent its own retry budget.
                item["reason"] = exc.kind
                item["error"] = error_record(exc)
                LOG.warning("attempt %d failed at %s: %s: %s", n, item.get("stage"),
                            item["error"]["type"], item["error"]["message"])
            except EngineError as exc:
                item["reason"] = str(exc)
                item["error"] = error_record(exc)
                LOG.error("attempt %d failed at %s: %s: %s (%s)", n, item.get("stage"),
                          item["error"]["type"], item["error"]["message"], item["error"]["location"])
            except (OSError, ValueError, RuntimeError) as exc:
                if (item.get("stage") == "resolve" and type(exc) is RuntimeError
                        and str(exc) in _KNOWN_SOURCE_REASONS):
                    item["reason"] = str(exc)
                else:
                    item["reason"] = "FAILED_" + type(exc).__name__
                item["error"] = error_record(exc)
                LOG.error("attempt %d failed at %s: %s: %s (%s)", n, item.get("stage"),
                          item["error"]["type"], item["error"]["message"], item["error"]["location"])
            finally:
                item.update(seconds=round(time.monotonic() - t0, 3), ended_at=utc_stamp())
                clean_transient(directory)
                self.note(item)
                write_json_atomic(directory / "attempt.json", item)
            attempts.append(item)
            reason = item["reason"]
            retryable = reason in {"STALLED", "STARTUP_TIMEOUT", "BACKEND_EXIT", "WORKER_EXCEPTION", "NO_PRODUCT"}
            if not retryable or n == self.cfg.restart_max:
                break
            delay = min(self.cfg.restart_base_s * (2 ** n), self.cfg.restart_cap_s,
                        max(0, deadline - time.monotonic()))
            if self.stop_event.wait(delay):
                reason = "STOPPED"
                break
        result = dict(task=self.task_name, mode=self.mode, attempts=attempts, reason=reason,
                      restarts=max(0, len(attempts)-1), stopped=self.stop_event.is_set(),
                      timed_out=reason == "RUNTIME_LIMIT", seconds=round(time.monotonic() - start, 3),
                      work_dir=str(self.out_dir), previous=previous)
        write_json_atomic(self.out_dir / "supervisor.json", result)
        return result

    def emit_alert(self, code: str, attempt: int = 0) -> None:
        """Forward an allowlisted backend alert code in real time without touching ledger rows."""
        if self.on_alert is None or code not in _ALLOWED_ALERT_CODES:
            return
        try:
            self.on_alert(code, int(attempt))
        except Exception:
            pass

    def terminate(self):
        self.stop_event.set()

    def kill_child(self):
        if self._proc and self._proc.poll() is None:
            self._proc.kill()
