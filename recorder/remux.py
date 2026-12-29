"""Single-pass lossless FFmpeg delivery, fast media probe, grading, and VOD quality guard."""
from __future__ import annotations

import errno
import json
import math
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, Sequence

from .naming import unique_name

_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_MAX_REASONABLE_FPS = 240.0
_COPY_CHUNK_BYTES = 1024 * 1024


class _GapLike(Protocol):
    duration_s: float


class HlsResultLike(Protocol):
    bytes_written: int
    segments_written: int
    segments_missing: int
    gaps: Sequence[_GapLike]
    ended_cleanly: bool
    cancelled: bool
    reconnects: int
    first_pdt_ts: float | None
    last_pdt_end_ts: float | None


@dataclass(frozen=True)
class FfmpegTools:
    ffmpeg: Path | None = None
    ffprobe: Path | None = None
    source: str = "missing"

    @property
    def available(self) -> bool:
        return bool(self.ffmpeg and self.ffprobe)


@dataclass(frozen=True)
class MediaMetrics:
    has_video: bool = False
    has_audio: bool = False
    video_codec: str = ""
    audio_codec: str = ""
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    duration_s: float | None = None
    bytes_size: int = 0
    bitrate_bps: int | None = None
    error: str = ""
    video_stream_index: int | None = None
    audio_stream_index: int | None = None

    @property
    def valid(self) -> bool:
        return bool(
            not self.error
            and self.has_video
            and self.has_audio
            and self.duration_s is not None
            and self.duration_s > 0
        )


@dataclass(frozen=True)
class DeliveryResult:
    ok: bool
    file_path: Path | None = None
    container: str = ""
    fallback_to_ts: bool = False
    metrics: MediaMetrics = field(default_factory=MediaMetrics)
    note: str = ""
    error: str = ""


@dataclass(frozen=True)
class GradeVerdict:
    grade: str
    reasons: tuple[str, ...]
    summary: str
    late_start_s: float = 0.0
    early_end_s: float = 0.0
    missing_duration_s: float = 0.0


@dataclass(frozen=True)
class QualityComparison:
    degraded: bool
    reasons: tuple[str, ...]
    summary: str


def _find_exe_in_dir(directory: Path, stem: str) -> Path | None:
    if not directory.is_dir():
        return None
    names = (f"{stem}.exe", stem) if os.name == "nt" else (stem, f"{stem}.exe")
    for name in names:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def find_ffmpeg_tools(
    configured_ffmpeg: str | Path = "",
    repo_root: str | Path | None = None,
) -> FfmpegTools:
    """Locate ffmpeg/ffprobe binaries in priority order: configured -> tools -> PATH."""
    ffmpeg_bin: Path | None = None
    ffprobe_bin: Path | None = None
    source = "missing"

    def _record(cand_ffmpeg: Path | None, cand_ffprobe: Path | None, cand_source: str) -> None:
        nonlocal ffmpeg_bin, ffprobe_bin, source
        if ffmpeg_bin is None and cand_ffmpeg is not None:
            ffmpeg_bin = cand_ffmpeg
            if source == "missing":
                source = cand_source
        if ffprobe_bin is None and cand_ffprobe is not None:
            ffprobe_bin = cand_ffprobe
            if source == "missing":
                source = cand_source

    cfg_raw = str(configured_ffmpeg).strip() if configured_ffmpeg is not None else ""
    if cfg_raw:
        cfg_path = Path(cfg_raw)
        if cfg_path.is_dir():
            _record(
                _find_exe_in_dir(cfg_path, "ffmpeg"),
                _find_exe_in_dir(cfg_path, "ffprobe"),
                "configured",
            )
        elif cfg_path.is_file():
            _record(
                cfg_path,
                _find_exe_in_dir(cfg_path.parent, "ffprobe"),
                "configured",
            )

    if (ffmpeg_bin is None or ffprobe_bin is None) and repo_root is not None:
        tools_dir = Path(repo_root) / "tools"
        if tools_dir.is_dir():
            for bin_dir in sorted(tools_dir.glob("ffmpeg*/bin")):
                _record(
                    _find_exe_in_dir(bin_dir, "ffmpeg"),
                    _find_exe_in_dir(bin_dir, "ffprobe"),
                    "tools",
                )
                if ffmpeg_bin is not None and ffprobe_bin is not None:
                    break

    if ffmpeg_bin is None or ffprobe_bin is None:
        which_ffmpeg = shutil.which("ffmpeg") if ffmpeg_bin is None else None
        which_ffprobe = shutil.which("ffprobe") if ffprobe_bin is None else None
        _record(
            Path(which_ffmpeg) if which_ffmpeg else None,
            Path(which_ffprobe) if which_ffprobe else None,
            "path",
        )

    return FfmpegTools(ffmpeg=ffmpeg_bin, ffprobe=ffprobe_bin, source=source)


def _safe_pos_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def _safe_pos_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return int(round(parsed))


def _safe_nonneg_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0 or not parsed.is_integer():
        return None
    return int(parsed)


def _is_finite_number(value: object) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _parse_fps(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if "/" in text:
            num_s, den_s = text.split("/", 1)
            num = float(num_s)
            den = float(den_s)
            if not math.isfinite(num) or not math.isfinite(den) or den <= 0:
                return None
            fps = num / den
        else:
            fps = float(text)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    if not math.isfinite(fps) or fps <= 0 or fps > _MAX_REASONABLE_FPS:
        return None
    return fps


def probe_media(
    path: str | Path,
    *,
    ffprobe: str | Path = "ffprobe",
    timeout_s: float = 30.0,
) -> MediaMetrics:
    """Inspect container and primary audio/video stream metadata without decoding."""
    media_path = Path(path)
    file_size = 0
    try:
        file_size = int(media_path.stat().st_size)
    except OSError as exc:
        return MediaMetrics(bytes_size=0, error=f"STAT_ERROR:{exc}")

    cmd = [
        str(ffprobe),
        "-v",
        "error",
        "-show_entries",
        "format=duration,size,bit_rate:stream=index,codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,bit_rate:stream_disposition=attached_pic",
        "-of",
        "json",
        str(media_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except subprocess.TimeoutExpired:
        return MediaMetrics(bytes_size=file_size, error="FFPROBE_TIMEOUT")
    except OSError as exc:
        return MediaMetrics(bytes_size=file_size, error=f"FFPROBE_ERROR:{exc}")

    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit={proc.returncode}"
        return MediaMetrics(bytes_size=file_size, error=f"FFPROBE_FAILED:{reason}")

    try:
        payload = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        return MediaMetrics(bytes_size=file_size, error=f"FFPROBE_JSON_ERROR:{exc}")

    if not isinstance(payload, dict):
        return MediaMetrics(bytes_size=file_size, error="FFPROBE_JSON_INVALID")

    fmt = payload.get("format") if isinstance(payload.get("format"), dict) else {}
    streams = payload.get("streams") if isinstance(payload.get("streams"), list) else []

    video_stream: dict | None = None
    audio_stream: dict | None = None
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        codec_type = str(stream.get("codec_type") or "").lower()
        if codec_type == "video" and video_stream is None:
            disposition = stream.get("disposition")
            attached_pic = disposition.get("attached_pic") if isinstance(disposition, dict) else 0
            if not isinstance(attached_pic, bool) and attached_pic == 1:
                continue
            video_stream = stream
        elif codec_type == "audio" and audio_stream is None:
            audio_stream = stream

    duration_s = _safe_pos_float(fmt.get("duration"))
    bytes_size = file_size or (_safe_pos_int(fmt.get("size")) or 0)

    has_video = video_stream is not None
    has_audio = audio_stream is not None
    video_stream_index = _safe_nonneg_int(video_stream.get("index")) if video_stream else None
    audio_stream_index = _safe_nonneg_int(audio_stream.get("index")) if audio_stream else None
    video_codec = str(video_stream.get("codec_name") or "").strip().lower() if video_stream else ""
    audio_codec = str(audio_stream.get("codec_name") or "").strip().lower() if audio_stream else ""
    width = _safe_pos_int(video_stream.get("width")) if video_stream else None
    height = _safe_pos_int(video_stream.get("height")) if video_stream else None

    fps: float | None = None
    if video_stream:
        fps = _parse_fps(video_stream.get("avg_frame_rate"))
        if fps is None:
            fps = _parse_fps(video_stream.get("r_frame_rate"))

    bitrate_bps = _safe_pos_int(video_stream.get("bit_rate")) if video_stream else None
    if bitrate_bps is None:
        bitrate_bps = _safe_pos_int(fmt.get("bit_rate"))
    if bitrate_bps is None and bytes_size > 0 and duration_s is not None and duration_s > 0:
        bitrate_bps = int(bytes_size * 8 / duration_s)

    return MediaMetrics(
        has_video=has_video,
        has_audio=has_audio,
        video_codec=video_codec,
        audio_codec=audio_codec,
        width=width,
        height=height,
        fps=fps,
        duration_s=duration_s,
        bytes_size=bytes_size,
        bitrate_bps=bitrate_bps,
        error="",
        video_stream_index=video_stream_index,
        audio_stream_index=audio_stream_index,
    )


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _is_same_path(src: Path, dst: Path) -> bool:
    try:
        return src.resolve() == dst.resolve()
    except OSError:
        return os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(dst))


def _copy_atomic(src: Path, dst: Path) -> None:
    tmp = dst.with_name(f".{dst.stem}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with src.open("rb") as f_in, tmp.open("wb") as f_out:
            while True:
                chunk = f_in.read(_COPY_CHUNK_BYTES)
                if not chunk:
                    break
                f_out.write(chunk)
            f_out.flush()
            os.fsync(f_out.fileno())
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_move(src: Path, dst: Path, *, delete_staging: bool = True) -> None:
    if _is_same_path(src, dst):
        return
    if not delete_staging:
        _copy_atomic(src, dst)
        return
    try:
        os.replace(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        _copy_atomic(src, dst)
        _safe_unlink(src)


def _pick_fallback_ts_path(target_path: Path) -> Path:
    base = target_path.with_suffix(".ts")
    if not os.path.lexists(base):
        return base
    base_name_cf = base.name.casefold()
    existing_stems: set[str] = set()
    try:
        for child in target_path.parent.iterdir():
            if child.suffix.lower() == ".ts" or child.name.casefold() == base_name_cf:
                existing_stems.add(child.stem)
    except OSError:
        existing_stems.add(base.stem)
    chosen_stem = unique_name(base.stem, existing_stems)
    return target_path.parent / f"{chosen_stem}.ts"


def deliver_recording(
    staging_path: str | Path,
    target_path: str | Path,
    *,
    container: str = "mp4",
    tools: FfmpegTools | None = None,
    delete_staging: bool = True,
    timeout_s: float = 600.0,
) -> DeliveryResult:
    """Deliver a staged MPEG-TS recording to its final path via lossless remux or zero-copy move."""
    ext = (container or "").strip().lower().lstrip(".")
    if ext not in ("mp4", "ts"):
        raise ValueError(f"unsupported container: {container}")

    staging = Path(staging_path)
    try:
        is_valid_staging = (not staging.is_symlink()) and staging.is_file() and staging.stat().st_size > 0
    except OSError:
        is_valid_staging = False
    if not is_valid_staging:
        return DeliveryResult(ok=False, error="EMPTY_STAGING")

    resolved_tools = tools if tools is not None else find_ffmpeg_tools()
    if not resolved_tools.ffprobe:
        return DeliveryResult(ok=False, error="FFPROBE_NOT_FOUND")

    staging_metrics = probe_media(staging, ffprobe=resolved_tools.ffprobe)
    if not staging_metrics.valid:
        return DeliveryResult(
            ok=False,
            metrics=staging_metrics,
            error=staging_metrics.error or "INVALID_MEDIA",
        )

    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    # Path A: Zero-copy TS delivery
    if ext == "ts":
        final_ts = target.with_suffix(".ts")
        if not _is_same_path(staging, final_ts):
            try:
                _atomic_move(staging, final_ts, delete_staging=delete_staging)
            except OSError as exc:
                return DeliveryResult(
                    ok=False,
                    metrics=staging_metrics,
                    error=f"DELIVERY_IO_ERROR: {type(exc).__name__}",
                )
        return DeliveryResult(
            ok=True,
            file_path=final_ts,
            container="ts",
            fallback_to_ts=False,
            metrics=staging_metrics,
        )

    same_path = _is_same_path(staging, target)

    # Path B: Single-pass MP4 remux with lossless TS fallback
    if not resolved_tools.ffmpeg:
        fallback_ts = _pick_fallback_ts_path(target)
        try:
            _atomic_move(staging, fallback_ts, delete_staging=delete_staging)
        except OSError as exc:
            return DeliveryResult(
                ok=False,
                metrics=staging_metrics,
                error=f"DELIVERY_IO_ERROR: {type(exc).__name__}",
            )
        return DeliveryResult(
            ok=True,
            file_path=fallback_ts,
            container="ts",
            fallback_to_ts=True,
            metrics=staging_metrics,
            note="缺少 FFmpeg，已无损保留 TS 原片",
        )

    v_map = (
        f"0:{staging_metrics.video_stream_index}"
        if staging_metrics.video_stream_index is not None
        else "0:v:0"
    )
    a_map = (
        f"0:{staging_metrics.audio_stream_index}"
        if staging_metrics.audio_stream_index is not None
        else "0:a:0"
    )
    part_path = target.with_name(f".{target.stem}.{uuid.uuid4().hex[:8]}.part.mp4")
    base_cmd = [
        str(resolved_tools.ffmpeg),
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-y",
        "-fflags",
        "+genpts",
        "-i",
        str(staging),
        "-map",
        v_map,
        "-map",
        a_map,
        "-c",
        "copy",
    ]
    if staging_metrics.audio_codec.lower() == "aac":
        base_cmd.extend(["-bsf:a", "aac_adtstoasc"])
    cmd = [*base_cmd, "-movflags", "+faststart", str(part_path)]

    remux_ok = False
    mp4_metrics = MediaMetrics()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            creationflags=_SUBPROCESS_FLAGS,
        )
        if proc.returncode == 0 and part_path.is_file() and part_path.stat().st_size > 0:
            mp4_metrics = probe_media(part_path, ffprobe=resolved_tools.ffprobe)
            if mp4_metrics.valid:
                remux_ok = True
        elif (
            proc.returncode != 0
            and not part_path.exists()
            and "permission denied" in (proc.stderr or "").lower()
        ):
            # Fallback when OS security policy (e.g. Controlled Folder Access) blocks
            # ffmpeg.exe from creating output files directly while Python can write.
            pipe_cmd = [
                *base_cmd,
                "-movflags",
                "frag_keyframe+empty_moov+default_base_moof",
                "-f",
                "mp4",
                "pipe:1",
            ]
            try:
                with part_path.open("wb") as fh:
                    pipe_proc = subprocess.run(
                        pipe_cmd,
                        stdout=fh,
                        stderr=subprocess.PIPE,
                        timeout=timeout_s,
                        check=False,
                        creationflags=_SUBPROCESS_FLAGS,
                    )
                    fh.flush()
                    os.fsync(fh.fileno())
                if pipe_proc.returncode == 0 and part_path.is_file() and part_path.stat().st_size > 0:
                    mp4_metrics = probe_media(part_path, ffprobe=resolved_tools.ffprobe)
                    if mp4_metrics.valid:
                        remux_ok = True
            except (subprocess.TimeoutExpired, OSError):
                remux_ok = False
    except (subprocess.TimeoutExpired, OSError):
        remux_ok = False

    fallback_note = "MP4 封装遇源流异常，已无损保留 TS 原片"
    if remux_ok:
        try:
            os.replace(part_path, target)
        except OSError as exc:
            _safe_unlink(part_path)
            fallback_note = f"MP4 原子提交失败（{type(exc).__name__}），已无损保留 TS 原片"
        else:
            if delete_staging and not same_path:
                _safe_unlink(staging)
            return DeliveryResult(
                ok=True,
                file_path=target,
                container="mp4",
                fallback_to_ts=False,
                metrics=mp4_metrics,
            )

    _safe_unlink(part_path)
    fallback_ts = _pick_fallback_ts_path(target)
    try:
        _atomic_move(staging, fallback_ts, delete_staging=delete_staging)
    except OSError as exc:
        _safe_unlink(part_path)
        return DeliveryResult(
            ok=False,
            metrics=staging_metrics,
            error=f"DELIVERY_IO_ERROR: {type(exc).__name__}",
        )
    _safe_unlink(part_path)
    return DeliveryResult(
        ok=True,
        file_path=fallback_ts,
        container="ts",
        fallback_to_ts=True,
        metrics=staging_metrics,
        note=fallback_note,
    )


def grade_recording(
    hls_result: HlsResultLike | object,
    delivery: DeliveryResult,
    *,
    bounds_start_ts: float | None = None,
    bounds_end_ts: float | None = None,
    late_start_tolerance_s: float = 5.0,
    early_end_tolerance_s: float = 5.0,
) -> GradeVerdict:
    """Assign COMPLETE / USABLE / FAILED continuity grade from HLS stats and delivery result."""
    raw_bytes = getattr(hls_result, "bytes_written", 0)
    bytes_valid = _is_finite_number(raw_bytes) and float(raw_bytes) > 0
    if not delivery.ok or not bytes_valid:
        return GradeVerdict(
            grade="FAILED",
            reasons=(delivery.error or "DELIVERY_FAILED",),
            summary="录制失败，未生成有效成片",
        )

    gaps = tuple(getattr(hls_result, "gaps", ()) or ())
    missing_duration_s = 0.0
    for gap in gaps:
        raw_gap = getattr(gap, "duration_s", 0.0)
        if _is_finite_number(raw_gap):
            gap_s = float(raw_gap)
            if gap_s > 0:
                missing_duration_s += gap_s
    segments_missing = int(getattr(hls_result, "segments_missing", 0) or 0)
    cancelled = bool(getattr(hls_result, "cancelled", False))
    ended_cleanly = bool(getattr(hls_result, "ended_cleanly", False))
    reconnects = int(getattr(hls_result, "reconnects", 0) or 0)

    first_pdt_ts = getattr(hls_result, "first_pdt_ts", None)
    last_pdt_end_ts = getattr(hls_result, "last_pdt_end_ts", None)

    late_start_s = 0.0
    if _is_finite_number(bounds_start_ts) and _is_finite_number(first_pdt_ts):
        late_start_s = max(0.0, float(first_pdt_ts) - float(bounds_start_ts))

    early_end_s = 0.0
    if _is_finite_number(bounds_end_ts) and _is_finite_number(last_pdt_end_ts):
        early_end_s = max(0.0, float(bounds_end_ts) - float(last_pdt_end_ts))

    reasons: list[str] = []
    details: list[str] = []

    if segments_missing > 0:
        reasons.append("MISSING_SEGMENTS")
        if missing_duration_s > 0:
            details.append(f"缺失 {segments_missing} 段（约 {missing_duration_s:.1f}s）")
        else:
            details.append(f"缺失 {segments_missing} 段")
    if cancelled:
        reasons.append("CANCELLED")
        details.append("录制已手动停止")
    if not ended_cleanly:
        reasons.append("NO_ENDLIST")
        details.append("未收到完整结束标记")
    if reconnects > 0:
        reasons.append("RECONNECTED")
        details.append(f"重连 {reconnects} 次")
    if delivery.fallback_to_ts:
        reasons.append("MP4_FALLBACK_TS")
        details.append("MP4 降级保留 TS")
    if late_start_s > late_start_tolerance_s:
        reasons.append("LATE_START")
        details.append(f"迟入 {late_start_s:.1f}s")
    if early_end_s > early_end_tolerance_s:
        reasons.append("EARLY_END")
        details.append(f"提前结束 {early_end_s:.1f}s")

    if not reasons:
        return GradeVerdict(
            grade="COMPLETE",
            reasons=(),
            summary="完整",
            late_start_s=late_start_s,
            early_end_s=early_end_s,
            missing_duration_s=missing_duration_s,
        )

    return GradeVerdict(
        grade="USABLE",
        reasons=tuple(reasons),
        summary="，".join(details),
        late_start_s=late_start_s,
        early_end_s=early_end_s,
        missing_duration_s=missing_duration_s,
    )


def check_vod_quality_regression(
    live: MediaMetrics,
    vod: MediaMetrics,
    *,
    min_live_duration_s: float = 60.0,
    bitrate_ratio_threshold: float = 0.70,
    fps_ratio_threshold: float = 0.65,
) -> QualityComparison:
    """Reject VOD replacement candidates that objectively degrade resolution, FPS, or bitrate."""
    if _is_finite_number(live.duration_s) and 0 < float(live.duration_s) < min_live_duration_s:
        return QualityComparison(degraded=False, reasons=(), summary="")

    reasons: list[str] = []
    details: list[str] = []

    if (
        _is_finite_number(live.height)
        and _is_finite_number(vod.height)
        and float(live.height) > 0
        and float(vod.height) > 0
        and float(vod.height) < float(live.height)
    ):
        reasons.append("RESOLUTION_DROP")
        details.append(f"分辨率下降 {live.height}p → {vod.height}p")

    if (
        _is_finite_number(live.fps)
        and _is_finite_number(vod.fps)
        and float(live.fps) >= 50.0
        and float(vod.fps) > 0
        and float(vod.fps) <= float(live.fps) * fps_ratio_threshold
    ):
        reasons.append("FPS_DROP")
        details.append(f"帧率下降 {float(live.fps):.1f}fps → {float(vod.fps):.1f}fps")

    if (
        _is_finite_number(live.bitrate_bps)
        and _is_finite_number(vod.bitrate_bps)
        and float(live.bitrate_bps) > 0
        and float(vod.bitrate_bps) > 0
        and float(vod.bitrate_bps) <= float(live.bitrate_bps) * bitrate_ratio_threshold
    ):
        reasons.append("BITRATE_DROP")
        live_mbps = float(live.bitrate_bps) / 1_000_000.0
        vod_mbps = float(vod.bitrate_bps) / 1_000_000.0
        details.append(f"码率下降 {live_mbps:.2f} Mbps → {vod_mbps:.2f} Mbps")

    if not reasons:
        return QualityComparison(degraded=False, reasons=(), summary="")

    return QualityComparison(
        degraded=True,
        reasons=tuple(reasons),
        summary="VOD 画质回退：" + "，".join(details),
    )
