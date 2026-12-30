"""Unified V2 single-brain job orchestrator and Live->VOD self-healing engine (M3)."""
from __future__ import annotations

import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
from typing import Any

from .api import SourceClient
from .auth import CredentialError
from .db import AppDB, VALID_CONTAINERS
from .hls import HlsConfig, HlsResult, LiveSegmentIndex, record_hls
from .metadata import EpisodeMeta, merge_episode_meta, parse_iso_epoch
from .naming import build_series_output_path, ensure_within
from .remux import (
    DeliveryResult,
    FfmpegTools,
    MediaMetrics,
    build_continuity_payload,
    check_vod_quality_regression,
    deliver_recording,
    find_ffmpeg_tools,
    grade_recording,
    probe_media,
)
from .util import build_logger, move_to_recycle_bin, redact_error

__all__ = [
    "ActiveJobView",
    "HEAL_RETRY_DELAYS_S",
    "JobOrchestrator",
    "JobRunOutcome",
    "STAGING_DIR_NAME",
    "is_known_single_camera_list",
    "resolve_effective_cameras",
]

HEAL_RETRY_DELAYS_S: tuple[float, ...] = (
    60.0,
    120.0,
    300.0,
    600.0,
    900.0,
    1200.0,
    1800.0,
    1800.0,
    2400.0,
    2400.0,
    3600.0,
    3600.0,
)
STAGING_DIR_NAME = ".natslive_staging"
_ACTIVE_DB_STATES = frozenset({"RUNNING", "HEALING_WAIT"})
_SECONDARY_PREFERRED = ("sub", "second")
_LIVE_START_LEAD_S = 30.0
_HEAL_SUFFIX = "回放完整版"


@dataclass(frozen=True)
class ActiveJobView:
    """Read-only snapshot of a currently running recording job for UI and live_watch."""

    job_id: str
    eid: str
    camera: str
    mode: str
    title: str
    staging_path: Path
    output_dir: Path
    segment_index: LiveSegmentIndex
    started_at: float
    bytes_written: int = 0
    segments_written: int = 0
    resumed_segments: int = 0
    segments_total: int | None = None
    duration_s: float = 0.0
    expected_duration_s: float = 0.0
    speed_bps: float = 0.0
    reconnects: int = 0
    run_token: str = ""


@dataclass(frozen=True)
class JobRunOutcome:
    """Structured summary of a single `run_job()` invocation."""

    job_id: str
    eid: str
    camera: str
    mode: str
    final_state: str
    grade: str
    file_path: Path | None = None
    artifact_id: str | None = None
    superseded_live: bool = False
    quality_degraded: bool = False
    kept_both: bool = False
    summary: str = ""
    error: str = ""


@dataclass
class _ActiveEntry:
    job_id: str
    eid: str
    camera: str
    mode: str
    title: str
    staging_path: Path
    output_dir: Path
    segment_index: LiveSegmentIndex
    started_at: float
    cancel_event: threading.Event
    bytes_written: int = 0
    segments_written: int = 0
    resumed_segments: int = 0
    segments_total: int | None = None
    duration_s: float = 0.0
    expected_duration_s: float = 0.0
    speed_bps: float = 0.0
    reconnects: int = 0
    run_token: str = ""
    speed_samples: deque[tuple[float, int]] = field(default_factory=lambda: deque(maxlen=16))


_SPEED_WINDOW_S = 5.0


def _compute_live_speed_bps(
    samples: deque[tuple[float, int]],
    now_mono: float,
    window_s: float = _SPEED_WINDOW_S,
) -> float:
    """Compute recent transfer speed over a strict sliding window; decay to 0 on stall."""
    while samples and (now_mono - samples[0][0]) > window_s:
        samples.popleft()
    if len(samples) < 2:
        return 0.0
    t0, b0 = samples[0]
    t1, b1 = samples[-1]
    if (now_mono - t1) > window_s:
        return 0.0
    dt = t1 - t0
    if dt <= 0.05 or b1 < b0:
        return 0.0
    return (b1 - b0) / dt


def _normalize_cameras(cameras: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in cameras:
        cam = str(raw or "").strip().casefold()
        if not cam:
            continue
        if cam not in seen:
            seen.add(cam)
            result.append(cam)
    if not result:
        raise ValueError("at least one camera must be specified")
    return result


def _pick_secondary_camera(available: list[str]) -> str | None:
    norm_map = {str(c).strip().casefold(): str(c).strip().casefold() for c in available if str(c).strip()}
    for pref in _SECONDARY_PREFERRED:
        if pref in norm_map:
            return norm_map[pref]
    for cam in available:
        c = str(cam).strip().casefold()
        if c and c != "main":
            return c
    return None


def is_known_single_camera_list(known_cameras: Iterable[str] | None) -> bool:
    """Return True iff metadata authoritatively lists camera(s) and none is secondary."""
    if not known_cameras:
        return False
    cleaned = [str(c or "").strip().casefold() for c in known_cameras if str(c or "").strip()]
    if not cleaned:
        return False
    return _pick_secondary_camera(cleaned) is None


def resolve_effective_cameras(
    requested_cameras: Iterable[str],
    known_ep_cameras: Iterable[str] | None = None,
) -> list[str]:
    """Silently omit secondary when booking dual-camera on a known single-camera episode.

    Unknown metadata (`known_ep_cameras` empty) keeps all requested cameras so runtime
    probing can still detect and explicitly report missing secondary cameras.
    """
    cam_list = _normalize_cameras(requested_cameras)
    if (
        len(cam_list) > 1
        and "main" in cam_list
        and "secondary" in cam_list
        and is_known_single_camera_list(known_ep_cameras)
    ):
        return [c for c in cam_list if c != "secondary"]
    return cam_list


def _format_size(num_bytes: int) -> str:
    n = max(0, int(num_bytes))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{n / (1024 * 1024 * 1024):.2f} GB"


def _safe_unlink_file(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists() and not path.is_symlink():
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _episode_row_to_meta(row: dict[str, Any]) -> EpisodeMeta:
    eid = str(row.get("eid") or "")
    gid = str(row.get("gid") or "")
    cams_raw = row.get("cameras") or ()
    cams = tuple(str(c) for c in cams_raw) if isinstance(cams_raw, (list, tuple)) else ()
    return EpisodeMeta(
        eid=eid,
        gid=gid,
        title=str(row.get("title") or ""),
        program_id=str(row.get("program_id") or ""),
        series=str(row.get("series") or ""),
        cast=str(row.get("cast_name") or ""),
        description=str(row.get("description") or ""),
        start_ts=row.get("start_ts"),
        end_ts=row.get("end_ts"),
        is_live=bool(row.get("is_live")),
        cameras=cams,
        has_archive=bool(row.get("has_archive")),
    )


def _artifact_to_metrics(artifact: dict[str, Any]) -> MediaMetrics:
    width = artifact.get("width")
    height = artifact.get("height")
    fps = artifact.get("fps")
    duration_s = artifact.get("duration_s")
    bytes_size = int(artifact.get("bytes") or 0)
    bitrate_bps = artifact.get("bitrate_bps")
    codec = str(artifact.get("codec") or "")
    return MediaMetrics(
        has_video=True,
        has_audio=True,
        video_codec=codec,
        audio_codec="aac",
        width=int(width) if width is not None else None,
        height=int(height) if height is not None else None,
        fps=float(fps) if fps is not None else None,
        duration_s=float(duration_s) if duration_s is not None else None,
        bytes_size=bytes_size,
        bitrate_bps=int(bitrate_bps) if bitrate_bps is not None else None,
    )


def _missing_duration_from_result(hls_res: HlsResult) -> float:
    total = 0.0
    for gap in getattr(hls_res, "gaps", ()) or ():
        dur = getattr(gap, "duration_s", 0.0)
        if isinstance(dur, (int, float)) and dur > 0:
            total += float(dur)
    return total


def _is_archive_not_ready(exc: BaseException) -> bool:
    return "ARCHIVE_NOT_READY" in str(exc).upper()


_TERMINAL_ARCHIVE_ERRORS = (
    "ARCHIVE_UNAVAILABLE",
    "ARCHIVE_MEMBERSHIP_REQUIRED",
    "EPISODE_CANCELLED",
    "EPISODE_LIVE_ENDED",
)


def _terminal_archive_error_code(exc: BaseException) -> str:
    msg = str(exc).upper()
    for code in _TERMINAL_ARCHIVE_ERRORS:
        if code in msg:
            return code
    return ""


def _episode_is_ended_row(ep: dict[str, Any] | None, now_ts: float) -> bool:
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
    try:
        return int(end_ts) <= int(now_ts)
    except (TypeError, ValueError):
        return False


class JobOrchestrator:
    """Single-brain scheduler and Live->VOD self-healing orchestrator."""

    def __init__(
        self,
        db: AppDB,
        source: SourceClient,
        *,
        repo_root: str | Path | None = None,
        hls_runner=record_hls,
        deliver_fn=deliver_recording,
        probe_fn=probe_media,
        recycle_fn=move_to_recycle_bin,
        ffmpeg_tools: FfmpegTools | None = None,
        clock: Callable[[], float] = time.time,
        on_update: Callable[[dict], None] | None = None,
    ) -> None:
        self.db = db
        self.source = source
        self._repo_root = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[1]
        self._hls_runner = hls_runner
        self._deliver_fn = deliver_fn
        self._probe_fn = probe_fn
        self._recycle_fn = recycle_fn
        self._ffmpeg_tools = ffmpeg_tools
        self._clock = clock
        self._on_update = on_update
        self.log = build_logger("recorder.orchestrator")

        self._lock = threading.Lock()
        self._shutting_down = threading.Event()
        self._active: dict[str, _ActiveEntry] = {}
        self._starting: set[str] = set()
        self._cancel_events: dict[str, threading.Event] = {}
        self._threads: dict[str, threading.Thread] = {}

    def _emit_update(self, payload: dict[str, Any]) -> None:
        if self._on_update is None:
            return
        try:
            self._on_update(payload)
        except Exception as exc:
            self.log.warning("on_update callback failed: %s", redact_error(exc))

    # ── Paths & startup recovery ──────────────────────────────────────────

    def output_dir(self) -> Path:
        raw = str(self.db.get_setting("output_dir") or "").strip()
        if raw:
            return Path(raw).resolve()
        return (self._repo_root / "recordings").resolve()

    def staging_dir(self) -> Path:
        return self.output_dir() / STAGING_DIR_NAME

    def startup_recovery(self) -> dict[str, Any]:
        staging = self.staging_dir()
        target = staging if staging.exists() else None
        result = self.db.recover_crashed_jobs(target)
        self._emit_update({"event": "startup_recovery", **result})
        return result

    # ── Schedule sync ─────────────────────────────────────────────────────

    def sync_schedule(self, *, enrich_public: bool = False, max_enrich: int = 6) -> dict[str, Any]:
        if self._shutting_down.is_set():
            return {"episodes": 0, "aborted": True}
        episodes, meta = self.source.fetch_schedule()
        processed: list[EpisodeMeta] = []
        enriched_count = 0
        limit = max(0, int(max_enrich))

        for ep in episodes:
            if self._shutting_down.is_set():
                return {"episodes": 0, "aborted": True}
            current = ep
            if enrich_public and enriched_count < limit:
                existing = self.db.get_episode(ep.eid)
                has_series_in_db = bool(
                    existing and (existing.get("series") or existing.get("program_id"))
                )
                has_series_in_ep = bool(ep.series and ep.program_id)
                if not has_series_in_db and not has_series_in_ep:
                    try:
                        pub = self.source.fetch_public_metadata(ep.eid)
                        current = merge_episode_meta(ep, pub)
                        enriched_count += 1
                    except Exception as exc:
                        self.log.warning(
                            "public metadata enrich failed for eid=%s: %s",
                            ep.eid,
                            redact_error(exc),
                        )
            processed.append(current)

        if self._shutting_down.is_set():
            return {"episodes": 0, "aborted": True}
        self.db.upsert_schedule_batch(processed)

        summary = {"episodes": len(processed), **meta}
        self._emit_update({"event": "schedule_synced", **summary})
        return summary

    # ── Booking, manual add, cancellation ─────────────────────────────────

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
        eid_clean = str(eid or "").strip()
        if not eid_clean:
            raise ValueError("eid must be non-empty")
        ep_row = self.db.get_episode(eid_clean)
        if isinstance(ep_row, dict):
            if ep_row.get("is_cancelled"):
                raise RuntimeError("EPISODE_CANCELLED")
            if mode == "live" and _episode_is_ended_row(ep_row, self._clock()):
                raise RuntimeError("EPISODE_LIVE_ENDED")
        known_cams = ep_row.get("cameras") if isinstance(ep_row, dict) else None
        cam_list = resolve_effective_cameras(cameras, known_cams)
        jobs: list[dict[str, Any]] = []

        for cam in cam_list:
            existing = self.db.get_job_by_target(eid_clean, cam)
            if existing is not None and existing["state"] in _ACTIVE_DB_STATES:
                jobs.append(existing)
                continue
            try:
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
            except ValueError as exc:
                if str(exc) in ("JOB_RUNNING", "JOB_ACTIVE"):
                    current = self.db.get_job_by_target(eid_clean, cam)
                    if current is not None:
                        jobs.append(current)
                        continue
                raise
            jobs.append(job)

        self._emit_update({"event": "booked", "eid": eid_clean, "job_ids": [j["job_id"] for j in jobs]})
        return jobs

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
        enrich_public: bool = True,
    ) -> dict[str, Any]:
        lookup = self.source.lookup_episode(raw_ref, enrich_public=enrich_public)
        ep: EpisodeMeta = lookup["episode"]
        has_live = bool(lookup.get("has_live"))
        self.db.upsert_episodes([ep])
        if ep.program_id:
            self.db.upsert_program(ep.program_id, ep.series, ep.cast)

        if ep.is_cancelled:
            raise RuntimeError("EPISODE_CANCELLED")

        if mode == "auto":
            chosen_mode = "live" if has_live else "vod"
        elif mode in ("live", "vod"):
            chosen_mode = mode
        else:
            raise ValueError(f"invalid mode: {mode!r}")

        if chosen_mode == "vod":
            if ep.archive_status == "unavailable":
                raise RuntimeError("ARCHIVE_UNAVAILABLE")
            if ep.archive_status == "gold_required":
                raise RuntimeError("ARCHIVE_MEMBERSHIP_REQUIRED")

        effective_cams = resolve_effective_cameras(cameras, ep.cameras)
        jobs = self.book_episode(
            ep.eid,
            cameras=effective_cams,
            mode=chosen_mode,
            important=important,
            auto_replay=auto_replay,
            quality_override=quality_override,
            max_runtime_override=max_runtime_override,
        )
        return {"episode": ep, "jobs": jobs, "mode": chosen_mode}

    def retry_job(self, job_id: str) -> dict[str, Any]:
        """Re-queue a FAILED, INTERRUPTED, or CANCELLED job back to BOOKED."""
        jid = str(job_id or "").strip()
        if not jid:
            raise ValueError("job_id must be non-empty")
        job = self.db.get_job(jid)
        if job is None:
            raise LookupError(f"job not found: {jid}")
        with self._lock:
            if jid in self._active or jid in self._starting:
                raise RuntimeError("JOB_RUNNING")
        ok = self.db.transition_job(
            jid,
            ("FAILED", "INTERRUPTED", "CANCELLED"),
            "BOOKED",
            retries=0,
            next_retry_at=None,
            last_error="",
        )
        if not ok:
            current = self.db.get_job(jid)
            if current is not None and current.get("state") == "RUNNING":
                raise RuntimeError("JOB_RUNNING")
            raise RuntimeError("JOB_NOT_RETRYABLE")
        updated = self.db.get_job(jid)
        if updated is None:
            raise RuntimeError("JOB_NOT_FOUND_AFTER_RETRY")
        self._emit_update({"event": "retried", "job_id": jid, "eid": updated["eid"]})
        return updated

    def dismiss_job(self, job_id: str) -> bool:
        """Clear a FAILED or INTERRUPTED job from active attention by marking CANCELLED."""
        jid = str(job_id or "").strip()
        if not jid:
            return False
        with self._lock:
            if jid in self._active or jid in self._starting:
                return False
        ok = self.db.transition_job(jid, ("FAILED", "INTERRUPTED"), "CANCELLED")
        if ok:
            self._emit_update({"event": "dismissed", "job_id": jid})
        return ok

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            ev = self._cancel_events.get(job_id)
            if ev is not None:
                ev.set()
                return True
            entry = self._active.get(job_id)
            if entry is not None:
                entry.cancel_event.set()
                return True
        ok = self.db.transition_job(job_id, ("BOOKED", "HEALING_WAIT", "INTERRUPTED"), "CANCELLED")
        if ok:
            self._emit_update({"event": "cancelled", "job_id": job_id})
        return ok

    # ── Read-only live monitoring views ───────────────────────────────────

    def active_watch_streams(self) -> list[ActiveJobView]:
        now_mono = time.monotonic()
        with self._lock:
            out: list[ActiveJobView] = []
            for e in self._active.values():
                live_speed = _compute_live_speed_bps(e.speed_samples, now_mono)
                e.speed_bps = live_speed
                out.append(
                    ActiveJobView(
                        job_id=e.job_id,
                        eid=e.eid,
                        camera=e.camera,
                        mode=e.mode,
                        title=e.title,
                        staging_path=e.staging_path,
                        output_dir=e.output_dir,
                        segment_index=e.segment_index,
                        started_at=e.started_at,
                        bytes_written=e.bytes_written,
                        segments_written=e.segments_written,
                        resumed_segments=e.resumed_segments,
                        segments_total=e.segments_total,
                        duration_s=e.duration_s,
                        expected_duration_s=e.expected_duration_s,
                        speed_bps=live_speed,
                        reconnects=e.reconnects,
                        run_token=e.run_token,
                    )
                )
            return out

    # ── Non-blocking scheduler tick ───────────────────────────────────────

    def tick(self, now: float | None = None) -> list[str]:
        now_ts = self._clock() if now is None else float(now)
        max_concurrent = int(self.db.get_setting("max_concurrent") or 2)

        with self._lock:
            # Prune finished threads so bookkeeping stays bounded.
            finished = [jid for jid, t in self._threads.items() if not t.is_alive()]
            for jid in finished:
                self._threads.pop(jid, None)
            busy_ids = set(self._active.keys()) | set(self._starting)
            available = max(0, max_concurrent - len(busy_ids))

        if available <= 0:
            return []

        candidates: list[dict[str, Any]] = []
        for job in self.db.list_jobs(states=("BOOKED", "HEALING_WAIT")):
            if job["job_id"] in busy_ids:
                continue
            if job["state"] == "BOOKED":
                if job["mode"] == "vod":
                    candidates.append(job)
                else:
                    ep = self.db.get_episode(job["eid"])
                    if ep is None:
                        continue
                    if ep.get("is_cancelled"):
                        self.db.transition_job(
                            job["job_id"], ("BOOKED",), "CANCELLED", last_error="EPISODE_CANCELLED"
                        )
                        title = str(ep.get("title") or f"episode-{job['eid']}")
                        self.db.add_notice(
                            "warn",
                            f"场次已取消：{title}",
                            "官方已取消本场播出，已自动取消对应预约任务。",
                            job_id=job["job_id"],
                        )
                        self._emit_update({"event": "cancelled", "job_id": job["job_id"]})
                        continue
                    start_ts = ep.get("start_ts")
                    if str(ep.get("live_status") or "").upper() == "PLANNING" and start_ts is None:
                        continue
                    if ep.get("is_live") or (start_ts is not None and start_ts <= now_ts + _LIVE_START_LEAD_S):
                        candidates.append(job)
            elif job["state"] == "HEALING_WAIT":
                next_retry = job.get("next_retry_at")
                if next_retry is None or float(next_retry) <= now_ts:
                    candidates.append(job)

        candidates.sort(
            key=lambda j: (
                0 if j.get("important") else 1,
                0 if j.get("camera") == "main" else 1,
                0 if j.get("mode") == "live" else 1,
                str(j.get("created_at") or ""),
                str(j.get("job_id") or ""),
            )
        )

        dispatched: list[str] = []
        for job in candidates[:available]:
            jid = job["job_id"]
            with self._lock:
                if jid in self._active or jid in self._starting:
                    continue
                self._starting.add(jid)
                thread = threading.Thread(
                    target=self._run_job_thread,
                    args=(jid,),
                    name=f"natslive-job-{jid[:8]}",
                    daemon=True,
                )
                self._threads[jid] = thread
            dispatched.append(jid)
            thread.start()
        return dispatched

    def _run_job_thread(self, job_id: str) -> None:
        try:
            self.run_job(job_id)
        except Exception as exc:
            err_text = redact_error(exc)
            self.log.warning("background job %s crashed: %s", job_id, err_text)
            try:
                current = self.db.get_job(job_id)
                if current is not None and current.get("state") in ("BOOKED", "HEALING_WAIT", "RUNNING"):
                    self.db.transition_job(
                        job_id,
                        ("BOOKED", "HEALING_WAIT", "RUNNING"),
                        "FAILED",
                        last_error=err_text,
                    )
            except Exception as inner_exc:
                self.log.warning("failed to mark crashed job %s as FAILED: %s", job_id, redact_error(inner_exc))
        finally:
            with self._lock:
                self._starting.discard(job_id)

    # ── Core job execution & Live->VOD self-healing ───────────────────────

    def _find_prior_live_artifact(self, eid: str, camera: str) -> dict[str, Any] | None:
        artifacts = self.db.list_artifacts(eid=eid, active_only=True)
        matches = [
            a
            for a in artifacts
            if a.get("camera") == camera
            and a.get("mode") == "live"
            and a.get("grade") == "USABLE"
        ]
        return matches[-1] if matches else None

    def _schedule_heal_retry(
        self,
        job: dict[str, Any],
        *,
        prior_live: dict[str, Any] | None,
        reason: str,
        title: str,
    ) -> JobRunOutcome:
        job_id = job["job_id"]
        eid = job["eid"]
        camera = job["camera"]
        retries = int(job.get("retries") or 0)

        if retries < len(HEAL_RETRY_DELAYS_S):
            delay = HEAL_RETRY_DELAYS_S[retries]
            next_retry_at = self._clock() + delay
            self.db.transition_job(
                job_id,
                ("RUNNING",),
                "HEALING_WAIT",
                mode="vod",
                retries=retries + 1,
                next_retry_at=next_retry_at,
                last_error=reason,
            )
            return JobRunOutcome(
                job_id=job_id,
                eid=eid,
                camera=camera,
                mode="vod",
                final_state="HEALING_WAIT",
                grade="FAILED",
                summary=f"回放尚未就绪，将于 {int(delay)}s 后重试（第 {retries + 1}/{len(HEAL_RETRY_DELAYS_S)} 次）",
                error=reason,
            )

        if prior_live is not None:
            self.db.transition_job(
                job_id,
                ("RUNNING",),
                "DONE",
                last_error=reason,
            )
            self.db.add_notice(
                "warn",
                f"回放补全重试耗尽，已保留直播版：{title}",
                f"经过 {len(HEAL_RETRY_DELAYS_S)} 次等待仍未获取到可用回放（{reason}），已保留现有直播成片。",
                job_id=job_id,
            )
            return JobRunOutcome(
                job_id=job_id,
                eid=eid,
                camera=camera,
                mode="vod",
                final_state="DONE",
                grade="USABLE",
                file_path=Path(prior_live["file_path"]) if prior_live.get("file_path") else None,
                artifact_id=prior_live.get("artifact_id"),
                summary="回放补全重试耗尽，已保留直播版",
                error=reason,
            )

        self.db.transition_job(
            job_id,
            ("RUNNING",),
            "FAILED",
            last_error=reason,
        )
        self.db.add_notice(
            "warn",
            f"回放获取失败：{title}",
            f"经过 {len(HEAL_RETRY_DELAYS_S)} 次重试仍未获取到可用回放（{reason}）。",
            job_id=job_id,
        )
        return JobRunOutcome(
            job_id=job_id,
            eid=eid,
            camera=camera,
            mode="vod",
            final_state="FAILED",
            grade="FAILED",
            summary="回放重试耗尽，录制失败",
            error=reason,
        )

    def _resolve_camera_for_job(self, eid: str, camera: str, mode: str) -> str:
        if camera != "secondary":
            return camera
        if mode == "live":
            available = self.source.list_live_cameras(eid)
            if not available:
                ep = self.db.get_episode(eid)
                if isinstance(ep, dict) and ep.get("is_cancelled"):
                    raise RuntimeError("EPISODE_CANCELLED")
                if _episode_is_ended_row(ep, self._clock()):
                    raise RuntimeError("EPISODE_LIVE_ENDED")
                raise RuntimeError("LIVE_STREAM_UNAVAILABLE")
        else:
            available = self.source.list_archive_cameras(eid)
            if not available:
                raise RuntimeError("ARCHIVE_NOT_READY")
        picked = _pick_secondary_camera(available)
        if picked is None:
            raise LookupError("NO_CAMERA")
        return picked

    def _settle_terminal_archive_error(
        self,
        job: dict[str, Any],
        *,
        prior_live: dict[str, Any] | None,
        code: str,
        title: str,
    ) -> JobRunOutcome:
        job_id = job["job_id"]
        eid = job["eid"]
        camera = job["camera"]
        reason_map = {
            "ARCHIVE_UNAVAILABLE": "本场无可用回放（未提供或已过观看期限）",
            "ARCHIVE_MEMBERSHIP_REQUIRED": "本场回放仅限 NATSLIVE Gold 会员观看",
            "EPISODE_CANCELLED": "本场次已被官方取消",
            "EPISODE_LIVE_ENDED": "本场直播已结束",
        }
        reason_cn = reason_map.get(code, code)
        if prior_live is not None:
            self.db.transition_job(job_id, ("RUNNING",), "DONE", last_error=code)
            self.db.add_notice(
                "info",
                f"已保留直播版成片：{title}",
                f"{reason_cn}，已为您保留现有直播成片。",
                job_id=job_id,
            )
            return JobRunOutcome(
                job_id=job_id,
                eid=eid,
                camera=camera,
                mode="vod",
                final_state="DONE",
                grade="USABLE",
                file_path=Path(prior_live["file_path"]) if prior_live.get("file_path") else None,
                artifact_id=prior_live.get("artifact_id"),
                summary=f"{reason_cn}，已保留直播版",
                error=code,
            )
        self.db.transition_job(job_id, ("RUNNING",), "FAILED", last_error=code)
        self.db.add_notice("warn", f"回放不可用：{title}", reason_cn, job_id=job_id)
        return JobRunOutcome(
            job_id=job_id,
            eid=eid,
            camera=camera,
            mode="vod",
            final_state="FAILED",
            grade="FAILED",
            summary=reason_cn,
            error=code,
        )

    def _resolve_tools(self, settings: dict[str, object]) -> FfmpegTools:
        if self._ffmpeg_tools is not None:
            return self._ffmpeg_tools
        return find_ffmpeg_tools(
            configured_ffmpeg=str(settings.get("ffmpeg_path") or ""),
            repo_root=self._repo_root,
        )

    def _resolve_bounds(self, eid: str, hls_res: HlsResult) -> tuple[float | None, float | None]:
        if not hls_res.ended_cleanly:
            return None, None
        try:
            started_iso, ended_iso = self.source.live_bounds(eid)
        except Exception as exc:
            self.log.warning("live_bounds lookup failed for eid=%s: %s", eid, redact_error(exc))
            return None, None
        start_ep = parse_iso_epoch(started_iso) if started_iso else None
        end_ep = parse_iso_epoch(ended_iso) if ended_iso else None
        return (
            float(start_ep) if start_ep is not None else None,
            float(end_ep) if end_ep is not None else None,
        )

    def _record_delivery_artifact(
        self,
        job: dict[str, Any],
        mode: str,
        delivery: DeliveryResult,
        hls_res: HlsResult,
        grade: str,
        *,
        late_start_s: float = 0.0,
        early_end_s: float = 0.0,
        note: str = "",
    ) -> str:
        metrics = delivery.metrics
        seg_written = int(getattr(hls_res, "segments_written", 0) or 0)
        seg_missing = int(getattr(hls_res, "segments_missing", 0) or 0)
        missing_dur = _missing_duration_from_result(hls_res)
        continuity_payload = build_continuity_payload(
            hls_res,
            delivery,
            late_start_s=late_start_s,
            early_end_s=early_end_s,
        )
        continuity_json = json.dumps(continuity_payload, ensure_ascii=False, separators=(",", ":"))
        return self.db.record_artifact(
            job["job_id"],
            eid=job["eid"],
            camera=job["camera"],
            mode=mode,
            file_path=str(delivery.file_path),
            container=delivery.container or "mp4",
            grade=grade,
            duration_s=metrics.duration_s,
            bytes_size=int(metrics.bytes_size or 0),
            width=metrics.width,
            height=metrics.height,
            fps=metrics.fps,
            bitrate_bps=metrics.bitrate_bps,
            codec=metrics.video_codec,
            segments_total=seg_written + seg_missing,
            segments_missing=seg_missing,
            missing_duration_s=missing_dur,
            late_start_s=late_start_s,
            reconnects=int(getattr(hls_res, "reconnects", 0) or 0),
            note=note or delivery.note,
            continuity_json=continuity_json,
        )

    def _promote_vod_file(
        self,
        vod_path: Path,
        canonical_target: Path,
        out_dir: Path,
    ) -> Path:
        try:
            ensure_within(out_dir, vod_path)
            ensure_within(out_dir, canonical_target)
        except ValueError:
            return vod_path
        if vod_path.resolve() == canonical_target.resolve():
            return vod_path
        if canonical_target.exists():
            return vod_path
        try:
            os.replace(vod_path, canonical_target)
            return canonical_target
        except OSError as exc:
            self.log.warning("failed to rename VOD into canonical path: %s", redact_error(exc))
            return vod_path

    def run_job(
        self,
        job_id: str,
        *,
        container_override: str | None = None,
        output_dir_override: str | Path | None = None,
    ) -> JobRunOutcome:
        container_ov: str | None = None
        if container_override is not None:
            container_ov = str(container_override).strip().lower()
            if container_ov not in VALID_CONTAINERS:
                raise ValueError(f"invalid container_override: {container_override!r}")

        output_dir_ov: Path | None = None
        if output_dir_override is not None:
            raw_out_ov = str(output_dir_override).strip()
            if raw_out_ov:
                output_dir_ov = Path(raw_out_ov).resolve()

        claimed = False
        registered = False
        cancel_event: threading.Event | None = None
        run_token = ""
        eid = ""
        camera = "main"
        mode = "live"
        staging_path: Path | None = None
        resume_path: Path | None = None

        with self._lock:
            if job_id in self._active:
                existing = self._active[job_id]
                return JobRunOutcome(
                    job_id=job_id,
                    eid=existing.eid,
                    camera=existing.camera,
                    mode=existing.mode,
                    final_state="RUNNING",
                    grade="FAILED",
                    summary="任务正在运行中",
                )
            self._starting.add(job_id)
            claimed = self.db.transition_job(
                job_id,
                ("BOOKED", "HEALING_WAIT", "INTERRUPTED"),
                "RUNNING",
            )
            if not claimed:
                self._starting.discard(job_id)
                current = self.db.get_job(job_id)
                return JobRunOutcome(
                    job_id=job_id,
                    eid=current["eid"] if current else "",
                    camera=current["camera"] if current else "main",
                    mode=current["mode"] if current else "live",
                    final_state=current["state"] if current else "FAILED",
                    grade="FAILED",
                    summary="任务状态已变更，跳过重复执行",
                )
            cancel_event = threading.Event()
            run_token = uuid.uuid4().hex[:12]
            self._cancel_events[job_id] = cancel_event

        try:
            job = self.db.get_job(job_id)
            if job is None:
                return JobRunOutcome(
                    job_id=job_id,
                    eid="",
                    camera="main",
                    mode="live",
                    final_state="FAILED",
                    grade="FAILED",
                    error="JOB_NOT_FOUND",
                )

            eid = job["eid"]
            camera = job["camera"]
            mode = job["mode"]
            settings = self.db.get_all_settings()
            episode = self.db.get_episode(eid) or {
                "eid": eid,
                "gid": "",
                "title": f"episode-{eid}",
                "program_id": "",
                "series": "",
                "cast_name": "",
                "description": "",
                "start_ts": None,
                "end_ts": None,
                "is_live": False,
                "cameras": [],
                "has_archive": False,
            }
            title = str(episode.get("title") or f"episode-{eid}")
            prior_live = self._find_prior_live_artifact(eid, camera) if mode == "vod" else None

            def _cancelled_before_hls() -> JobRunOutcome:
                self.db.transition_job(job_id, ("RUNNING",), "CANCELLED", last_error="CANCELLED")
                self.db.add_notice(
                    "info",
                    f"已取消录制：{title}",
                    "任务已在启动前取消。",
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode=mode,
                    final_state="CANCELLED",
                    grade="FAILED",
                    summary="已取消",
                )

            # 1. Resolve actual camera name
            try:
                resolved_cam = self._resolve_camera_for_job(eid, camera, mode)
            except LookupError:
                if cancel_event.is_set():
                    return _cancelled_before_hls()
                self.db.transition_job(job_id, ("RUNNING",), "FAILED", last_error="NO_CAMERA")
                self.db.add_notice(
                    "warn",
                    f"副机位不可用：{title}",
                    "开播后实测本场未提供副机位，主机位录制不受影响。",
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode=mode,
                    final_state="FAILED",
                    grade="FAILED",
                    summary="本场未提供副机位",
                    error="NO_CAMERA",
                )
            except CredentialError as exc:
                if cancel_event.is_set():
                    return _cancelled_before_hls()
                self.db.transition_job(job_id, ("RUNNING",), "FAILED", last_error="AUTH_REQUIRED")
                self.db.add_notice(
                    "warn",
                    "登录态已失效，需要重新登录",
                    f"录制「{title}」时鉴权失败：{redact_error(exc)}",
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode=mode,
                    final_state="FAILED",
                    grade="FAILED",
                    summary="需要重新登录",
                    error="AUTH_REQUIRED",
                )
            except Exception as exc:
                if cancel_event.is_set():
                    return _cancelled_before_hls()
                if mode == "vod":
                    term_code = _terminal_archive_error_code(exc)
                    if term_code:
                        return self._settle_terminal_archive_error(
                            job,
                            prior_live=prior_live,
                            code=term_code,
                            title=title,
                        )
                    if _is_archive_not_ready(exc):
                        return self._schedule_heal_retry(
                            job,
                            prior_live=prior_live,
                            reason="ARCHIVE_NOT_READY",
                            title=title,
                        )
                err_text = redact_error(exc)
                self.db.transition_job(job_id, ("RUNNING",), "FAILED", last_error=err_text)
                self.db.add_notice(
                    "warn",
                    f"机位解析失败：{title}",
                    err_text,
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode=mode,
                    final_state="FAILED",
                    grade="FAILED",
                    summary="机位解析失败",
                    error=err_text,
                )

            if cancel_event.is_set():
                return _cancelled_before_hls()

            # 2. Resolve stream target URL
            try:
                if mode == "live":
                    target = self.source.resolve_live(eid, resolved_cam)
                else:
                    target = self.source.resolve_archive(eid, resolved_cam)
            except CredentialError as exc:
                if cancel_event.is_set():
                    return _cancelled_before_hls()
                self.db.transition_job(job_id, ("RUNNING",), "FAILED", last_error="AUTH_REQUIRED")
                self.db.add_notice(
                    "warn",
                    "登录态已失效，需要重新登录",
                    f"录制「{title}」时鉴权失败：{redact_error(exc)}",
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode=mode,
                    final_state="FAILED",
                    grade="FAILED",
                    summary="需要重新登录",
                    error="AUTH_REQUIRED",
                )
            except Exception as exc:
                if cancel_event.is_set():
                    return _cancelled_before_hls()
                if mode == "vod":
                    term_code = _terminal_archive_error_code(exc)
                    if term_code:
                        return self._settle_terminal_archive_error(
                            job,
                            prior_live=prior_live,
                            code=term_code,
                            title=title,
                        )
                    if _is_archive_not_ready(exc):
                        return self._schedule_heal_retry(
                            job,
                            prior_live=prior_live,
                            reason="ARCHIVE_NOT_READY",
                            title=title,
                        )
                err_text = redact_error(exc)
                if mode == "vod" and prior_live is not None:
                    return self._schedule_heal_retry(
                        job,
                        prior_live=prior_live,
                        reason=err_text,
                        title=title,
                    )
                self.db.transition_job(job_id, ("RUNNING",), "FAILED", last_error=err_text)
                self.db.add_notice(
                    "warn",
                    f"流地址解析失败：{title}",
                    err_text,
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode=mode,
                    final_state="FAILED",
                    grade="FAILED",
                    summary="流地址解析失败",
                    error=err_text,
                )

            # 3. Ensure series metadata is populated (best-effort)
            if not (episode.get("series") or episode.get("program_id")):
                try:
                    pub = self.source.fetch_public_metadata(eid)
                    merged = merge_episode_meta(_episode_row_to_meta(episode), pub)
                    self.db.upsert_episodes([merged])
                    if merged.program_id:
                        self.db.upsert_program(merged.program_id, merged.series, merged.cast)
                    episode = self.db.get_episode(eid) or episode
                    title = str(episode.get("title") or title)
                except Exception as exc:
                    self.log.warning(
                        "public metadata enrich failed during run_job eid=%s: %s",
                        eid,
                        redact_error(exc),
                    )
            elif episode.get("program_id"):
                self.db.upsert_program(
                    str(episode["program_id"]),
                    str(episode.get("series") or ""),
                    str(episode.get("cast_name") or ""),
                )

            series_folder = self.db.resolve_series_folder(
                str(episode.get("program_id") or ""),
                str(episode.get("series") or ""),
                str(episode.get("cast_name") or ""),
            )

            # 4. Abort before launching HLS if cancelled or shutting down during startup window
            if cancel_event.is_set():
                return _cancelled_before_hls()

            # Prepare staging file & register live view
            out_dir = output_dir_ov if output_dir_ov is not None else self.output_dir()
            staging_root = (out_dir / STAGING_DIR_NAME) if output_dir_ov is not None else self.staging_dir()
            staging_root.mkdir(parents=True, exist_ok=True)
            staging_path = staging_root / f"{job_id}.ts"
            resume_path = staging_root / f"{job_id}.resume.json"
            if mode == "live":
                _safe_unlink_file(staging_path)
                _safe_unlink_file(resume_path)

            seg_index = LiveSegmentIndex()
            entry = _ActiveEntry(
                job_id=job_id,
                eid=eid,
                camera=camera,
                mode=mode,
                title=title,
                staging_path=staging_path,
                output_dir=out_dir,
                segment_index=seg_index,
                started_at=self._clock(),
                cancel_event=cancel_event,
                run_token=run_token,
            )
            with self._lock:
                self._active[job_id] = entry
                self._starting.discard(job_id)
                registered = True
            self._emit_update({"event": "started", "job_id": job_id, "eid": eid, "camera": camera, "mode": mode})

            def _progress(info: dict[str, Any]) -> None:
                now_mono = time.monotonic()
                with self._lock:
                    cur = self._active.get(job_id)
                    if cur is not None:
                        if "bytes_written" in info:
                            cur_bytes = int(info["bytes_written"] or 0)
                            cur.bytes_written = cur_bytes
                            cur.speed_samples.append((now_mono, cur_bytes))
                            cur.speed_bps = _compute_live_speed_bps(cur.speed_samples, now_mono)
                        if "segments_written" in info:
                            cur.segments_written = int(info["segments_written"] or 0)
                        if "resumed_segments" in info:
                            cur.resumed_segments = max(0, int(info["resumed_segments"] or 0))
                        if "segments_total" in info:
                            raw_tot = info["segments_total"]
                            cur.segments_total = (
                                int(raw_tot)
                                if isinstance(raw_tot, int) and not isinstance(raw_tot, bool) and raw_tot > 0
                                else None
                            )
                        if "duration_s" in info:
                            cur.duration_s = float(info["duration_s"] or 0.0)
                        if "expected_duration_s" in info:
                            cur.expected_duration_s = float(info["expected_duration_s"] or 0.0)
                        if "reconnects" in info:
                            cur.reconnects = int(info["reconnects"] or 0)

            quality = str(job.get("quality_override") or settings.get("quality") or "best")
            max_runtime_s = float(
                job.get("max_runtime_override") or settings.get("max_runtime_s") or 14400
            )
            if mode == "vod":
                segment_threads = int(settings.get("vod_segment_threads") or 16)
                max_buffer_bytes = max(
                    48 * 1024 * 1024,
                    min(192 * 1024 * 1024, segment_threads * 8 * 1024 * 1024),
                )
                read_timeout_s = 10.0
            else:
                segment_threads = int(settings.get("segment_threads") or 4)
                max_buffer_bytes = 48 * 1024 * 1024
                read_timeout_s = 6.0
            container = container_ov if container_ov is not None else str(settings.get("container") or "mp4").lower()
            proxy_mode = str(settings.get("proxy_mode") or "system")
            proxy_url = str(settings.get("proxy_url") or "")
            hls_cfg = HlsConfig(
                mode=mode,
                quality=quality,
                segment_threads=segment_threads,
                read_timeout_s=read_timeout_s,
                max_buffer_bytes=max_buffer_bytes,
                max_runtime_s=max_runtime_s,
                proxy_mode=proxy_mode,
                proxy_url=proxy_url,
            )
            re_resolve_cb = (
                (lambda: self.source.resolve_live(eid, resolved_cam).url)
                if mode == "live"
                else None
            )

            if cancel_event.is_set():
                return _cancelled_before_hls()

            hls_res = self._hls_runner(
                target.url,
                staging_path,
                hls_cfg,
                cancel_event=cancel_event,
                re_resolve=re_resolve_cb,
                segment_index=seg_index,
                on_progress=_progress,
                resume_state_path=resume_path if mode == "vod" else None,
            )

            cancelled_now = bool(cancel_event.is_set() or getattr(hls_res, "cancelled", False))

            # Cancelled VOD: preserve staging + resume checkpoint without remuxing orphan partial output
            if cancelled_now and mode == "vod":
                bytes_saved = int(getattr(hls_res, "bytes_written", 0) or 0)
                if bytes_saved <= 0:
                    _safe_unlink_file(staging_path)
                    _safe_unlink_file(resume_path)
                self.db.transition_job(job_id, ("RUNNING",), "CANCELLED", last_error="CANCELLED")
                if prior_live is not None:
                    body_msg = "任务已按用户请求停止，已保留现有直播版。"
                    if bytes_saved > 0:
                        body_msg += (
                            f"已保留断点续传缓存（{_format_size(bytes_saved)}），"
                            "重新开始将自动续传；点击「打开下载缓存目录」可检查文件。"
                        )
                    self.db.add_notice(
                        "info",
                        f"已取消回放补全：{title}",
                        body_msg,
                        job_id=job_id,
                    )
                    return JobRunOutcome(
                        job_id=job_id,
                        eid=eid,
                        camera=camera,
                        mode="vod",
                        final_state="CANCELLED",
                        grade="FAILED",
                        superseded_live=False,
                        kept_both=False,
                        summary="已取消",
                    )
                body_msg = (
                    f"任务已按用户请求停止，已保留断点续传缓存（{_format_size(bytes_saved)}），"
                    "重新开始将自动续传；点击「打开下载缓存目录」可检查文件。"
                    if bytes_saved > 0
                    else "任务已按用户请求停止。"
                )
                self.db.add_notice(
                    "info",
                    f"已取消回放录制：{title}",
                    body_msg,
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode="vod",
                    final_state="CANCELLED",
                    grade="FAILED",
                    summary="已取消",
                )

            # 5. Live bounds (best-effort)
            bounds_start_ts: float | None = None
            bounds_end_ts: float | None = None
            if mode == "live":
                bounds_start_ts, bounds_end_ts = self._resolve_bounds(eid, hls_res)

            # 6. Single-pass delivery & grading
            include_cam_suffix = len(self.db.list_jobs(eid=eid)) > 1 or camera != "main"
            suffix = _HEAL_SUFFIX if prior_live is not None else ""
            candidate_path = build_series_output_path(
                out_dir,
                series_folder,
                episode.get("start_ts"),
                title,
                camera=camera,
                include_camera_suffix=include_cam_suffix,
                container=container,
                suffix=suffix,
            )
            tools = self._resolve_tools(settings)
            delivery = self._deliver_fn(
                staging_path,
                candidate_path,
                container=container,
                tools=tools,
                delete_staging=True,
            )
            if delivery.ok and mode == "vod":
                _safe_unlink_file(resume_path)
            verdict = grade_recording(
                hls_res,
                delivery,
                bounds_start_ts=bounds_start_ts,
                bounds_end_ts=bounds_end_ts,
            )

            # 7. State machine & Live->VOD self-healing
            auto_vod_heal = bool(settings.get("auto_vod_heal", True))
            keep_live = bool(settings.get("keep_live_after_vod_heal", False))

            if cancelled_now and mode == "live":
                art_id: str | None = None
                saved_path: Path | None = None
                if delivery.ok and delivery.file_path is not None:
                    art_id = self._record_delivery_artifact(
                        job,
                        "live",
                        delivery,
                        hls_res,
                        verdict.grade,
                        late_start_s=verdict.late_start_s,
                        early_end_s=verdict.early_end_s,
                        note="已手动取消",
                    )
                    saved_path = delivery.file_path
                self.db.transition_job(job_id, ("RUNNING",), "CANCELLED", last_error="CANCELLED")
                self.db.add_notice(
                    "info",
                    f"已取消录制：{title}",
                    "任务已按用户请求停止，已保存已录制片段；点击「打开所在文件夹」可查看文件。"
                    if saved_path is not None
                    else "任务已按用户请求停止。",
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode="live",
                    final_state="CANCELLED",
                    grade=verdict.grade,
                    file_path=saved_path,
                    artifact_id=art_id,
                    summary="已取消",
                )

            if mode == "live":
                if verdict.grade == "COMPLETE":
                    art_id = self._record_delivery_artifact(
                        job,
                        "live",
                        delivery,
                        hls_res,
                        "COMPLETE",
                        late_start_s=verdict.late_start_s,
                        early_end_s=verdict.early_end_s,
                    )
                    self.db.transition_job(job_id, ("RUNNING",), "DONE", last_error="")
                    dur = delivery.metrics.duration_s or 0.0
                    self.db.add_notice(
                        "info",
                        f"录制完成：{title}",
                        f"成片已保存：{delivery.file_path}（时长 {dur:.1f}s）",
                        job_id=job_id,
                    )
                    return JobRunOutcome(
                        job_id=job_id,
                        eid=eid,
                        camera=camera,
                        mode="live",
                        final_state="DONE",
                        grade="COMPLETE",
                        file_path=delivery.file_path,
                        artifact_id=art_id,
                        summary=verdict.summary,
                    )

                if verdict.grade == "USABLE":
                    art_id = self._record_delivery_artifact(
                        job,
                        "live",
                        delivery,
                        hls_res,
                        "USABLE",
                        late_start_s=verdict.late_start_s,
                        early_end_s=verdict.early_end_s,
                        note=verdict.summary,
                    )
                    if auto_vod_heal and job.get("auto_replay") and not cancelled_now:
                        delay = HEAL_RETRY_DELAYS_S[0]
                        self.db.transition_job(
                            job_id,
                            ("RUNNING",),
                            "HEALING_WAIT",
                            mode="vod",
                            retries=0,
                            next_retry_at=self._clock() + delay,
                            last_error=verdict.summary,
                        )
                        self.db.add_notice(
                            "info",
                            f"直播已保存，已排队等待回放补全：{title}",
                            f"成片已可观看：{delivery.file_path}（{verdict.summary}）。将在回放上架后自动补全。",
                            job_id=job_id,
                        )
                        return JobRunOutcome(
                            job_id=job_id,
                            eid=eid,
                            camera=camera,
                            mode="live",
                            final_state="HEALING_WAIT",
                            grade="USABLE",
                            file_path=delivery.file_path,
                            artifact_id=art_id,
                            summary=verdict.summary,
                        )
                    self.db.transition_job(job_id, ("RUNNING",), "DONE", last_error="")
                    self.db.add_notice(
                        "info",
                        f"录制完成（可用）：{title}",
                        f"成片已保存：{delivery.file_path}（{verdict.summary}）",
                        job_id=job_id,
                    )
                    return JobRunOutcome(
                        job_id=job_id,
                        eid=eid,
                        camera=camera,
                        mode="live",
                        final_state="DONE",
                        grade="USABLE",
                        file_path=delivery.file_path,
                        artifact_id=art_id,
                        summary=verdict.summary,
                    )

                # Live FAILED
                if cancelled_now:
                    self.db.transition_job(job_id, ("RUNNING",), "CANCELLED", last_error="CANCELLED")
                    self.db.add_notice(
                        "info",
                        f"已取消录制：{title}",
                        "任务已按用户请求停止。",
                        job_id=job_id,
                    )
                    return JobRunOutcome(
                        job_id=job_id,
                        eid=eid,
                        camera=camera,
                        mode="live",
                        final_state="CANCELLED",
                        grade="FAILED",
                        summary="已取消",
                    )
                if job.get("auto_replay") and auto_vod_heal:
                    delay = HEAL_RETRY_DELAYS_S[0]
                    self.db.transition_job(
                        job_id,
                        ("RUNNING",),
                        "HEALING_WAIT",
                        mode="vod",
                        retries=0,
                        next_retry_at=self._clock() + delay,
                        last_error=verdict.summary,
                    )
                    self.db.add_notice(
                        "warn",
                        f"直播录制失败，已转入回放补录：{title}",
                        verdict.summary,
                        job_id=job_id,
                    )
                    return JobRunOutcome(
                        job_id=job_id,
                        eid=eid,
                        camera=camera,
                        mode="live",
                        final_state="HEALING_WAIT",
                        grade="FAILED",
                        summary=verdict.summary,
                        error=delivery.error or verdict.summary,
                    )
                self.db.transition_job(
                    job_id,
                    ("RUNNING",),
                    "FAILED",
                    last_error=delivery.error or verdict.summary,
                )
                self.db.add_notice(
                    "warn",
                    f"录制失败：{title}",
                    verdict.summary,
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode="live",
                    final_state="FAILED",
                    grade="FAILED",
                    summary=verdict.summary,
                    error=delivery.error or verdict.summary,
                )

            # mode == "vod" and prior_live is None
            if prior_live is None:
                if verdict.grade in ("COMPLETE", "USABLE"):
                    art_id = self._record_delivery_artifact(
                        job,
                        "vod",
                        delivery,
                        hls_res,
                        verdict.grade,
                        late_start_s=verdict.late_start_s,
                        early_end_s=verdict.early_end_s,
                        note=verdict.summary if verdict.grade == "USABLE" else "",
                    )
                    self.db.transition_job(job_id, ("RUNNING",), "DONE", last_error="")
                    self.db.add_notice(
                        "info",
                        f"回放录制完成：{title}",
                        f"成片已保存：{delivery.file_path}",
                        job_id=job_id,
                    )
                    return JobRunOutcome(
                        job_id=job_id,
                        eid=eid,
                        camera=camera,
                        mode="vod",
                        final_state="DONE",
                        grade=verdict.grade,
                        file_path=delivery.file_path,
                        artifact_id=art_id,
                        summary=verdict.summary,
                    )
                if cancelled_now:
                    self.db.transition_job(job_id, ("RUNNING",), "CANCELLED", last_error="CANCELLED")
                    self.db.add_notice(
                        "info",
                        f"已取消回放录制：{title}",
                        "任务已按用户请求停止。",
                        job_id=job_id,
                    )
                    return JobRunOutcome(
                        job_id=job_id,
                        eid=eid,
                        camera=camera,
                        mode="vod",
                        final_state="CANCELLED",
                        grade="FAILED",
                        summary="已取消",
                    )
                return self._schedule_heal_retry(
                    job,
                    prior_live=None,
                    reason=delivery.error or verdict.summary,
                    title=title,
                )

            # mode == "vod" and prior_live exists (Live -> VOD self-healing)
            if verdict.grade == "FAILED" or not delivery.ok or delivery.file_path is None:
                return self._schedule_heal_retry(
                    job,
                    prior_live=prior_live,
                    reason=delivery.error or verdict.summary,
                    title=title,
                )

            old_live_path = Path(prior_live["file_path"])
            live_metrics = _artifact_to_metrics(prior_live)
            needs_probe = (
                live_metrics.height is None
                or live_metrics.fps is None
                or live_metrics.bitrate_bps is None
                or live_metrics.duration_s is None
            )
            if needs_probe and old_live_path.is_file() and tools.ffprobe:
                probed = self._probe_fn(old_live_path, ffprobe=tools.ffprobe)
                if probed.valid:
                    live_metrics = replace(
                        live_metrics,
                        width=live_metrics.width if live_metrics.width is not None else probed.width,
                        height=live_metrics.height if live_metrics.height is not None else probed.height,
                        fps=live_metrics.fps if live_metrics.fps is not None else probed.fps,
                        duration_s=live_metrics.duration_s if live_metrics.duration_s is not None else probed.duration_s,
                        bitrate_bps=live_metrics.bitrate_bps if live_metrics.bitrate_bps is not None else probed.bitrate_bps,
                        video_codec=live_metrics.video_codec or probed.video_codec,
                    )

            quality = check_vod_quality_regression(live_metrics, delivery.metrics)

            # Branch A: VOD quality degraded -> keep both, NEVER recycle live file!
            if quality.degraded:
                art_id = self._record_delivery_artifact(
                    job,
                    "vod",
                    delivery,
                    hls_res,
                    verdict.grade,
                    late_start_s=verdict.late_start_s,
                        early_end_s=verdict.early_end_s,
                    note=quality.summary,
                )
                self.db.transition_job(job_id, ("RUNNING",), "DONE", last_error="")
                self.db.add_notice(
                    "warn",
                    f"回放画质明显低于直播，已同时保留两份：{title}",
                    f"{quality.summary}。直播版：{old_live_path}；回放版：{delivery.file_path}",
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode="vod",
                    final_state="DONE",
                    grade=verdict.grade,
                    file_path=delivery.file_path,
                    artifact_id=art_id,
                    superseded_live=False,
                    quality_degraded=True,
                    kept_both=True,
                    summary=quality.summary,
                )

            # Branch A2: Continuity/completeness guard -> never replace better live file with worse/truncated VOD!
            prior_missing_dur = float(prior_live.get("missing_duration_s") or 0.0)
            prior_missing_segs = int(prior_live.get("segments_missing") or 0)
            vod_missing_segs = int(getattr(hls_res, "segments_missing", 0) or 0)
            vod_ended_cleanly = bool(getattr(hls_res, "ended_cleanly", False))
            raw_live_dur = live_metrics.duration_s
            live_dur = (
                float(raw_live_dur)
                if isinstance(raw_live_dur, (int, float))
                and not isinstance(raw_live_dur, bool)
                and raw_live_dur > 0
                else 0.0
            )
            pos_delivery_dur = (
                float(delivery.metrics.duration_s)
                if isinstance(delivery.metrics.duration_s, (int, float))
                and not isinstance(delivery.metrics.duration_s, bool)
                and delivery.metrics.duration_s > 0
                else 0.0
            )
            raw_hls_dur = getattr(hls_res, "duration_s", 0.0)
            pos_hls_dur = (
                float(raw_hls_dur)
                if isinstance(raw_hls_dur, (int, float))
                and not isinstance(raw_hls_dur, bool)
                and raw_hls_dur > 0
                else 0.0
            )
            if pos_delivery_dur > 0.0 and pos_hls_dur > 0.0:
                vod_dur = min(pos_delivery_dur, pos_hls_dur)
            else:
                vod_dur = pos_delivery_dur or pos_hls_dur

            live_coverage = live_dur + prior_missing_dur
            vod_coverage = vod_dur + verdict.missing_duration_s
            coverage_ok = True
            if live_dur > 0.0:
                if vod_dur <= 0.0:
                    coverage_ok = False
                elif vod_coverage < live_coverage - max(15.0, live_coverage * 0.02):
                    coverage_ok = False
            elif verdict.grade != "COMPLETE":
                coverage_ok = False

            vod_not_worse = coverage_ok and (
                verdict.grade == "COMPLETE"
                or (
                    vod_ended_cleanly
                    and "EARLY_END" not in verdict.reasons
                    and "CANCELLED" not in verdict.reasons
                    and verdict.missing_duration_s <= prior_missing_dur
                    and vod_missing_segs <= prior_missing_segs
                )
            )
            if not vod_not_worse:
                note_msg = "回放不完整或缺失多于直播版，已自动保留直播版不予覆盖"
                art_id = self._record_delivery_artifact(
                    job,
                    "vod",
                    delivery,
                    hls_res,
                    verdict.grade,
                    late_start_s=verdict.late_start_s,
                    early_end_s=verdict.early_end_s,
                    note=note_msg,
                )
                self.db.transition_job(job_id, ("RUNNING",), "DONE", last_error="")
                self.db.add_notice(
                    "warn",
                    f"回放不完整，已自动保留直播版：{title}",
                    f"{note_msg}。直播版：{old_live_path}；回放版：{delivery.file_path}",
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode="vod",
                    final_state="DONE",
                    grade=verdict.grade,
                    file_path=delivery.file_path,
                    artifact_id=art_id,
                    superseded_live=False,
                    quality_degraded=False,
                    kept_both=True,
                    summary=note_msg,
                )

            # Branch B: User opted to keep live after VOD heal
            if keep_live:
                art_id = self._record_delivery_artifact(
                    job,
                    "vod",
                    delivery,
                    hls_res,
                    verdict.grade,
                    late_start_s=verdict.late_start_s,
                        early_end_s=verdict.early_end_s,
                    note="已按设置同时保留直播版与回放完整版",
                )
                self.db.transition_job(job_id, ("RUNNING",), "DONE", last_error="")
                self.db.add_notice(
                    "info",
                    f"回放补全完成（已保留直播版）：{title}",
                    f"直播版：{old_live_path}；回放版：{delivery.file_path}",
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode="vod",
                    final_state="DONE",
                    grade=verdict.grade,
                    file_path=delivery.file_path,
                    artifact_id=art_id,
                    superseded_live=False,
                    quality_degraded=False,
                    kept_both=True,
                    summary="回放补全完成，已按设置保留两份",
                )

            # Branch C (default): Recycle old live file and promote VOD to canonical filename
            recycled_ok = True
            recycle_err = ""
            if old_live_path.exists():
                try:
                    self._recycle_fn(old_live_path)
                except OSError as exc:
                    if isinstance(exc, FileNotFoundError) or not old_live_path.exists():
                        recycled_ok = True
                    else:
                        recycled_ok = False
                        recycle_err = redact_error(exc)

            if recycled_ok:
                canonical_target = old_live_path.with_suffix(delivery.file_path.suffix)
                final_path = self._promote_vod_file(delivery.file_path, canonical_target, out_dir)
                final_delivery = (
                    replace(delivery, file_path=final_path)
                    if final_path != delivery.file_path
                    else delivery
                )
                art_id = self._record_delivery_artifact(
                    job,
                    "vod",
                    final_delivery,
                    hls_res,
                    verdict.grade,
                    late_start_s=verdict.late_start_s,
                        early_end_s=verdict.early_end_s,
                    note="已由回放无损补全，旧直播版已移入回收站",
                )
                self.db.mark_superseded(prior_live["artifact_id"], art_id)
                self.db.transition_job(job_id, ("RUNNING",), "DONE", last_error="")
                self.db.add_notice(
                    "info",
                    f"已由回放无损补全：{title}",
                    f"已由回放无损补全，旧直播版已移入回收站。成片：{final_path}",
                    job_id=job_id,
                )
                return JobRunOutcome(
                    job_id=job_id,
                    eid=eid,
                    camera=camera,
                    mode="vod",
                    final_state="DONE",
                    grade=verdict.grade,
                    file_path=final_path,
                    artifact_id=art_id,
                    superseded_live=True,
                    quality_degraded=False,
                    kept_both=False,
                    summary="已由回放无损补全，旧直播版已移入回收站",
                )

            # Recycle failed (e.g. PermissionError because player holds the file)
            art_id = self._record_delivery_artifact(
                job,
                "vod",
                delivery,
                hls_res,
                verdict.grade,
                late_start_s=verdict.late_start_s,
                        early_end_s=verdict.early_end_s,
                note=f"旧直播版占用未能回收（{recycle_err}），回放完整版已另存",
            )
            self.db.mark_superseded(prior_live["artifact_id"], art_id)
            self.db.transition_job(job_id, ("RUNNING",), "DONE", last_error="")
            self.db.add_notice(
                "warn",
                f"旧直播版正被占用，回放完整版已另存：{title}",
                f"旧直播版正被占用，回放完整版已另存，关闭播放器后可手动清理旧版。新文件：{delivery.file_path}",
                job_id=job_id,
            )
            return JobRunOutcome(
                job_id=job_id,
                eid=eid,
                camera=camera,
                mode="vod",
                final_state="DONE",
                grade=verdict.grade,
                file_path=delivery.file_path,
                artifact_id=art_id,
                superseded_live=True,
                quality_degraded=False,
                kept_both=True,
                summary="旧直播版正被占用，回放完整版已另存",
            )
        except Exception as exc:
            err_text = redact_error(exc)
            if cancel_event is not None and cancel_event.is_set():
                self.db.transition_job(job_id, ("RUNNING",), "CANCELLED", last_error="CANCELLED")
                final_state = "CANCELLED"
                err_out = "CANCELLED"
                summary = "已取消"
            else:
                self.db.transition_job(job_id, ("RUNNING",), "FAILED", last_error=err_text)
                self.db.add_notice(
                    "error",
                    f"任务执行异常：{eid or job_id}",
                    err_text,
                    job_id=job_id,
                )
                final_state = "FAILED"
                err_out = err_text
                summary = "任务执行异常"
            if staging_path is not None and staging_path.exists() and not staging_path.is_symlink():
                try:
                    if staging_path.stat().st_size == 0:
                        staging_path.unlink(missing_ok=True)
                        _safe_unlink_file(resume_path)
                except OSError:
                    pass
            return JobRunOutcome(
                job_id=job_id,
                eid=eid,
                camera=camera,
                mode=mode,
                final_state=final_state,
                grade="FAILED",
                summary=summary,
                error=err_out,
            )
        finally:
            with self._lock:
                self._starting.discard(job_id)
                self._cancel_events.pop(job_id, None)
                if registered:
                    self._active.pop(job_id, None)
            if claimed:
                self._emit_update({"event": "finished", "job_id": job_id})

    # ── Graceful shutdown ─────────────────────────────────────────────────

    def request_stop(self) -> None:
        """Signal shutdown and cancel active recordings without blocking."""
        self._shutting_down.set()
        with self._lock:
            for ev in list(self._cancel_events.values()):
                ev.set()
            for entry in self._active.values():
                entry.cancel_event.set()

    def shutdown(self, wait: bool = True, timeout_s: float = 10.0) -> None:
        self.request_stop()
        with self._lock:
            threads = list(self._threads.values())

        if wait and threads:
            deadline = time.monotonic() + max(0.0, float(timeout_s))
            for thread in threads:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                thread.join(timeout=remaining)

        try:
            self.source.close()
        except Exception as exc:
            self.log.warning("source.close() failed during shutdown: %s", redact_error(exc))
