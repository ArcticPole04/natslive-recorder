"""Single-pass lossless FFmpeg delivery, fast media probe, grading, and VOD quality guard."""
from __future__ import annotations

import ctypes
import errno
import json
import math
import os
import shutil
import subprocess
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, Sequence
from urllib.parse import urlsplit

from .naming import unique_name
from .util import redact_error

_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_REAL_SUBPROCESS_RUN = subprocess.run
_WIN_JOB_LOCK = threading.Lock()
_WIN_JOB_HANDLE: int | None = None
_WIN_JOB_INIT_DONE = False
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


class _WinJobBasicLimitInfo(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _WinIoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _WinJobExtendedLimitInfo(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _WinJobBasicLimitInfo),
        ("IoInfo", _WinIoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _get_windows_kill_on_close_job() -> int | None:
    """Create and cache a Windows Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""
    global _WIN_JOB_HANDLE, _WIN_JOB_INIT_DONE
    if os.name != "nt":
        return None
    if _WIN_JOB_INIT_DONE:
        return _WIN_JOB_HANDLE
    with _WIN_JOB_LOCK:
        if _WIN_JOB_INIT_DONE:
            return _WIN_JOB_HANDLE
        _WIN_JOB_INIT_DONE = True
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            kernel32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            kernel32.SetInformationJobObject.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int

            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return None
            info = _WinJobExtendedLimitInfo()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(job)
                return None
            _WIN_JOB_HANDLE = int(job)
            return _WIN_JOB_HANDLE
        except Exception:
            return None


def _assign_process_to_kill_on_close_job(proc: subprocess.Popen[Any]) -> bool:
    """Best-effort bind a Windows child process to the kill-on-close Job Object."""
    if os.name != "nt":
        return False
    job = _get_windows_kill_on_close_job()
    if not job:
        return False
    proc_handle = getattr(proc, "_handle", None)
    if proc_handle is None:
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        return bool(kernel32.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(int(proc_handle))))
    except Exception:
        return False


def _run_subprocess(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    """Run FFmpeg/FFprobe bound to a kill-on-close Windows Job Object to prevent orphan children."""
    if subprocess.run is not _REAL_SUBPROCESS_RUN or os.name != "nt":
        return subprocess.run(cmd, **kwargs)
    timeout = kwargs.pop("timeout", None)
    kwargs.pop("check", None)
    if kwargs.pop("capture_output", False):
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    proc = subprocess.Popen(cmd, **kwargs)
    _assign_process_to_kill_on_close_job(proc)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
_MAX_REASONABLE_FPS = 240.0
_COPY_CHUNK_BYTES = 1024 * 1024
_MAX_PERSISTED_GAPS = 64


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


def format_media_timestamp(seconds: float | None) -> str:
    """Format a media timeline offset in seconds as HH:MM:SS."""
    if not _is_finite_number(seconds):
        return ""
    total = max(0, int(round(float(seconds))))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def describe_gap_reason(reason: str, detail: str = "") -> str:
    """Translate internal HLS gap reason & error token into concise Chinese."""
    code = str(reason or "").strip().upper()
    det = str(detail or "").strip()
    det_up = det.upper()
    det_low = det.lower()
    if code == "WINDOW_SKIPPED":
        return "直播滑动窗口滑出，错过该段"
    if code == "DECLARED_GAP":
        return "源播放列表声明该段空缺"
    if code == "FETCH_FAILED":
        if "HTTP_404" in det_up or "HTTP_410" in det_up:
            return "源站分片已失效（404/410）"
        if "HTTP_401" in det_up or "HTTP_403" in det_up:
            return "分片访问鉴权失效"
        if "HTTP_429" in det_up:
            return "源站请求限流"
        if any(f"HTTP_50{d}" in det_up for d in "0234"):
            return "源站服务临时错误"
        if "timeout" in det_low or "timed out" in det_low:
            return "下载超时（已重试）"
        return "分片下载失败（已重试）"
    return "分片不可用"


def _gap_field(gap: object, name: str, default: object = None) -> object:
    if isinstance(gap, dict):
        return gap.get(name, default)
    return getattr(gap, name, default)


def _sanitize_gap_segment_uri(raw: object) -> str:
    """Extract only a secret-free segment filename; never return host/query/token strings."""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""
    try:
        path = urlsplit(text).path
    except ValueError:
        return ""
    cleaned = path.strip("/")
    if not cleaned:
        return ""
    name = cleaned.rsplit("/", 1)[-1].strip()
    if (
        not name
        or "://" in name
        or "?" in name
        or "#" in name
        or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in name)
    ):
        return ""
    return name[:120]


def _strict_nonneg_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    return default


def _strict_opt_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _strict_nonneg_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        fv = float(value)
        if math.isfinite(fv) and fv >= 0.0:
            return fv
    return default


def _strict_pos_float_opt(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        fv = float(value)
        if math.isfinite(fv) and fv > 0.0:
            return fv
    return None


def _normalize_gap_dict(gap: object) -> dict[str, object]:
    seq = _strict_opt_int(_gap_field(gap, "seq", None))
    dur = _strict_nonneg_float(_gap_field(gap, "duration_s", 0.0), 0.0)
    pl_raw = _strict_opt_int(_gap_field(gap, "playlist_index", None))
    pl_idx = pl_raw if pl_raw is not None and pl_raw >= 1 else None
    off_raw = _gap_field(gap, "media_offset_s", None)
    off = (
        round(float(off_raw), 3)
        if isinstance(off_raw, (int, float))
        and not isinstance(off_raw, bool)
        and math.isfinite(float(off_raw))
        and float(off_raw) >= 0.0
        else None
    )
    uri = _sanitize_gap_segment_uri(_gap_field(gap, "segment_uri", ""))
    raw_reason = _gap_field(gap, "reason", "FETCH_FAILED")
    reason = str(raw_reason).strip().upper() if isinstance(raw_reason, str) and raw_reason.strip() else "FETCH_FAILED"
    raw_detail = _gap_field(gap, "detail", "")
    detail = redact_error(raw_detail, limit=160) if isinstance(raw_detail, str) and raw_detail.strip() else ""
    return {
        "seq": seq,
        "duration_s": round(dur, 3),
        "reason": reason,
        "playlist_index": pl_idx,
        "media_offset_s": off,
        "segment_uri": uri,
        "detail": detail,
    }


def merge_contiguous_gaps(gaps: Sequence[object]) -> list[dict[str, object]]:
    """Merge contiguous missing HLS segments (by seq & reason) into readable ranges."""
    normalized = [_normalize_gap_dict(g) for g in (gaps or ())]
    if not normalized:
        return []
    normalized.sort(
        key=lambda g: (
            0 if g["seq"] is not None else 1,
            int(g["seq"]) if g["seq"] is not None else 0,
            float(g["media_offset_s"]) if g["media_offset_s"] is not None else 0.0,
        )
    )
    merged: list[dict[str, object]] = []
    for item in normalized:
        seq = item["seq"]
        dur = float(item["duration_s"])
        pl_idx = item["playlist_index"]
        off = item["media_offset_s"]
        uri = str(item["segment_uri"] or "")
        reason = str(item["reason"] or "")
        detail = str(item["detail"] or "")
        if (
            merged
            and seq is not None
            and merged[-1]["end_seq"] is not None
            and seq == int(merged[-1]["end_seq"]) + 1
            and merged[-1]["reason"] == reason
        ):
            cur = merged[-1]
            cur["end_seq"] = seq
            cur["count"] = int(cur["count"]) + 1
            cur["duration_s"] = round(float(cur["duration_s"]) + dur, 3)
            if pl_idx is not None:
                cur["end_index"] = pl_idx
            if uri:
                uris = list(cur["segment_uris"])
                if not uris:
                    uris = [uri]
                elif len(uris) == 1:
                    uris.append(uri)
                else:
                    uris[-1] = uri
                cur["segment_uris"] = uris
            if not cur["detail"] and detail:
                cur["detail"] = detail
        else:
            merged.append(
                {
                    "start_seq": seq,
                    "end_seq": seq,
                    "count": 1,
                    "start_index": pl_idx,
                    "end_index": pl_idx,
                    "media_offset_s": off,
                    "duration_s": round(dur, 3),
                    "reason": reason,
                    "detail": detail,
                    "segment_uris": [uri] if uri else [],
                }
            )
    return merged


def _position_label(offset_s: float | None, total_duration_s: float | None) -> str:
    if not _is_finite_number(offset_s) or not _is_finite_number(total_duration_s):
        return ""
    tot = float(total_duration_s)
    if tot <= 0:
        return ""
    ratio = max(0.0, min(1.0, float(offset_s) / tot))
    if ratio <= 0.12:
        return "开头附近"
    if ratio >= 0.88:
        return "结尾附近"
    return "中段"


def build_continuity_payload(
    hls_result: HlsResultLike | object,
    delivery: DeliveryResult,
    *,
    late_start_s: float = 0.0,
    early_end_s: float = 0.0,
    max_gaps: int = _MAX_PERSISTED_GAPS,
) -> dict[str, object]:
    """Build a bounded, secret-free continuity audit payload for DB persistence."""
    raw_gaps = list(getattr(hls_result, "gaps", ()) or ())
    normalized_gaps = [_normalize_gap_dict(g) for g in raw_gaps]
    limit = max(1, int(max_gaps))
    kept_gaps = normalized_gaps[:limit]
    truncated = max(0, len(normalized_gaps) - len(kept_gaps))

    missing_dur = 0.0
    for g in normalized_gaps:
        missing_dur += float(g["duration_s"])

    metrics_dur = delivery.metrics.duration_s if delivery and delivery.metrics else None
    hls_dur = getattr(hls_result, "duration_s", None)
    eff_dur = (
        float(metrics_dur)
        if _is_finite_number(metrics_dur) and float(metrics_dur) > 0
        else (float(hls_dur) if _is_finite_number(hls_dur) and float(hls_dur) > 0 else None)
    )
    pl_start = getattr(hls_result, "playlist_start_seq", None)
    pl_total = getattr(hls_result, "playlist_total_segments", None)
    seg_written = int(getattr(hls_result, "segments_written", 0) or 0)
    seg_missing = int(getattr(hls_result, "segments_missing", 0) or 0)

    return {
        "v": 1,
        "mode": str(getattr(hls_result, "mode", "") or ""),
        "stop_reason": str(getattr(hls_result, "stop_reason", "") or ""),
        "ended_cleanly": bool(getattr(hls_result, "ended_cleanly", False)),
        "cancelled": bool(getattr(hls_result, "cancelled", False)),
        "playlist_start_seq": int(pl_start) if isinstance(pl_start, int) and not isinstance(pl_start, bool) else None,
        "playlist_total_segments": (
            int(pl_total)
            if isinstance(pl_total, int) and not isinstance(pl_total, bool) and pl_total > 0
            else (seg_written + seg_missing if (seg_written + seg_missing) > 0 else None)
        ),
        "segments_written": seg_written,
        "segments_missing": seg_missing,
        "missing_duration_s": round(missing_dur, 3),
        "duration_s": round(eff_dur, 3) if eff_dur is not None else None,
        "late_start_s": round(float(late_start_s), 2) if _is_finite_number(late_start_s) and float(late_start_s) > 0 else 0.0,
        "early_end_s": round(float(early_end_s), 2) if _is_finite_number(early_end_s) and float(early_end_s) > 0 else 0.0,
        "reconnects": int(getattr(hls_result, "reconnects", 0) or 0),
        "fallback_to_ts": bool(getattr(delivery, "fallback_to_ts", False)),
        "gaps": kept_gaps,
        "gaps_truncated": truncated,
    }


def describe_continuity(source: dict[str, object]) -> dict[str, object]:
    """Build plain-Chinese summary and manifest-traceable TS segment gap rows."""
    payload: dict[str, object] = {}
    raw_json = source.get("continuity_json") if isinstance(source, dict) else None
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            decoded = json.loads(raw_json)
            if isinstance(decoded, dict):
                payload = decoded
        except ValueError:
            payload = {}
    elif isinstance(source, dict) and "gaps" in source:
        payload = dict(source)

    grade = str(source.get("grade") or "").upper() if isinstance(source, dict) else ""
    note = str(source.get("note") or "").strip() if isinstance(source, dict) else ""
    raw_mode = payload.get("mode") if isinstance(payload.get("mode"), str) else source.get("mode")
    mode = str(raw_mode or "").strip().lower()
    seg_total_int = _strict_nonneg_int(payload.get("playlist_total_segments"), 0)
    if seg_total_int == 0:
        seg_total_int = _strict_nonneg_int(source.get("segments_total"), 0)
    seg_missing = _strict_nonneg_int(
        payload.get("segments_missing"),
        _strict_nonneg_int(source.get("segments_missing"), 0),
    )
    missing_dur = _strict_nonneg_float(
        payload.get("missing_duration_s"),
        _strict_nonneg_float(source.get("missing_duration_s"), 0.0),
    )
    total_dur = _strict_pos_float_opt(payload.get("duration_s"))
    if total_dur is None:
        total_dur = _strict_pos_float_opt(source.get("duration_s"))
    expected_total_dur = (total_dur + missing_dur) if total_dur is not None else None

    pl_start_int = _strict_opt_int(payload.get("playlist_start_seq"))
    raw_gaps_val = payload.get("gaps")
    raw_gaps = [g for g in raw_gaps_val if isinstance(g, dict)] if isinstance(raw_gaps_val, list) else []
    gaps_truncated = _strict_nonneg_int(payload.get("gaps_truncated"), 0)
    merged_gaps = merge_contiguous_gaps(raw_gaps)

    gap_rows: list[dict[str, str]] = []
    tech_lines: list[str] = []
    if seg_total_int > 0 or pl_start_int is not None:
        header_parts: list[str] = []
        if seg_total_int > 0:
            header_parts.append(f"原列表共 {seg_total_int} 段")
        if pl_start_int is not None:
            header_parts.append(f"起始序列号 #{pl_start_int}")
        if seg_missing > 0:
            header_parts.append(f"缺失 {seg_missing} 段（约 {missing_dur:.1f} 秒）")
        tech_lines.append("清单基线：" + " · ".join(header_parts))

    for mg in merged_gaps:
        off = mg["media_offset_s"]
        t_start = format_media_timestamp(off) if off is not None else "位置未知"
        dur_s = float(mg["duration_s"])
        t_end = (
            format_media_timestamp(float(off) + dur_s)
            if off is not None and dur_s > 0
            else ""
        )
        time_label = f"{t_start} ~ {t_end}" if t_end and t_end != t_start else t_start
        pos_label = _position_label(off, expected_total_dur)

        s_seq = mg["start_seq"]
        e_seq = mg["end_seq"]
        s_idx = mg["start_index"]
        e_idx = mg["end_index"]
        count = int(mg["count"])
        if s_seq is not None and e_seq is not None:
            seq_part = f"#{s_seq}" if s_seq == e_seq else f"#{s_seq}~#{e_seq}"
        else:
            seq_part = "序号未知"
        if s_idx is not None and e_idx is not None:
            idx_span = f"第 {s_idx}" if s_idx == e_idx else f"第 {s_idx}~{e_idx}"
            idx_part = f"{idx_span} / {seg_total_int} 段" if seg_total_int > 0 else f"{idx_span} 段"
            seq_label = f"{seq_part}（{idx_part}）"
        else:
            seq_label = f"{seq_part}（共 {count} 段）"

        uris = list(mg["segment_uris"])
        if len(uris) >= 2:
            uri_label = f"{uris[0]} ~ {uris[-1]}"
        elif len(uris) == 1:
            uri_label = uris[0]
        else:
            uri_label = "未记录分片文件名"

        dur_label = f"约 {dur_s:.1f} 秒" if dur_s > 0 else f"{count} 段"
        reason_label = describe_gap_reason(str(mg["reason"]), str(mg["detail"]))
        gap_rows.append(
            {
                "time_label": time_label,
                "position_label": pos_label,
                "seq_label": seq_label,
                "segment_uri": uri_label,
                "duration_label": dur_label,
                "reason_label": reason_label,
            }
        )
        pos_tag = f"（{pos_label}）" if pos_label else ""
        tech_lines.append(
            f"- 时间 {time_label}{pos_tag} | 分片 {seq_label} | TS：{uri_label} | {dur_label} | 原因：{reason_label}"
        )

    if gaps_truncated > 0:
        tech_lines.append(f"（另有 {gaps_truncated} 条缺失记录已省略）")

    summary_parts: list[str] = []
    if seg_missing > 0:
        if gap_rows:
            first_row = gap_rows[0]
            first_time = first_row["time_label"].split(" ~ ", 1)[0]
            first_pos = f"（{first_row['position_label']}）" if first_row["position_label"] else ""
            if len(gap_rows) == 1:
                summary_parts.append(
                    f"视频在 {first_time} 附近{first_pos}缺少约 {missing_dur:.1f} 秒画面"
                    f"（共缺失 {seg_missing} 段，其余内容可正常播放）"
                )
            else:
                summary_parts.append(
                    f"视频有 {len(gap_rows)} 处画面缺失（共 {seg_missing} 段、约 {missing_dur:.1f} 秒，"
                    f"首处位于 {first_time} 附近{first_pos}）"
                )
        elif missing_dur > 0:
            summary_parts.append(f"视频存在画面缺失（共缺失 {seg_missing} 段、约 {missing_dur:.1f} 秒）")
        else:
            summary_parts.append(f"视频存在画面缺失（共缺失 {seg_missing} 段）")

    if payload:
        if payload.get("cancelled") is True:
            summary_parts.append("录制已手动停止，仅保留停止前已录内容")
        elif payload.get("ended_cleanly") is False and mode != "vod":
            summary_parts.append("直播流提前中断，结尾可能未录全")
        late_s = _strict_nonneg_float(payload.get("late_start_s"), 0.0)
        if late_s > 5.0:
            summary_parts.append(f"开播约 {late_s:.0f} 秒后接入，开头可能缺少少量画面")
        early_s = _strict_nonneg_float(payload.get("early_end_s"), 0.0)
        if early_s > 5.0:
            summary_parts.append(f"较官方结束时间提前约 {early_s:.0f} 秒结束")
        if payload.get("fallback_to_ts") is True:
            summary_parts.append("已无损保存为 TS 原片，可直接播放")
        reconnects = _strict_nonneg_int(payload.get("reconnects"), 0)
        if reconnects > 0:
            summary_parts.append(f"录制期间自动重连 {reconnects} 次")

    if not summary_parts:
        if note:
            # Soften legacy notes persisted before v2
            cleaned_note = note.replace("未收到完整结束标记", "流信号提前中断，结尾可能未录全")
            cleaned_note = cleaned_note.replace("MP4 降级保留 TS", "已无损保存为 TS 原片")
            summary_parts.append(cleaned_note)
        elif grade == "COMPLETE":
            summary_parts.append("成片完整无缺，可直接观看或归档。")
        elif grade == "USABLE":
            summary_parts.append("成片整体可播，但录制过程存在轻微瑕疵。")

    user_summary = "；".join(summary_parts)
    if user_summary and not user_summary.endswith("。"):
        user_summary += "。"

    return {
        "user_summary": user_summary,
        "gap_rows": gap_rows,
        "technical_text": "\n".join(tech_lines),
        "has_technical": bool(gap_rows or tech_lines),
    }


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
            for bin_dir in (tools_dir, *sorted(tools_dir.glob("ffmpeg*/bin"))):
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
        proc = _run_subprocess(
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
        proc = _run_subprocess(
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
                    pipe_proc = _run_subprocess(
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
        merged = merge_contiguous_gaps(gaps)
        first_off = merged[0]["media_offset_s"] if merged else None
        loc_prefix = (
            f"在 {format_media_timestamp(first_off)} 附近"
            if first_off is not None
            else ""
        )
        if missing_duration_s > 0:
            details.append(f"{loc_prefix}缺失 {segments_missing} 段（约 {missing_duration_s:.1f} 秒）")
        else:
            details.append(f"{loc_prefix}缺失 {segments_missing} 段")
    if cancelled:
        reasons.append("CANCELLED")
        details.append("录制已手动停止")
    if not ended_cleanly:
        reasons.append("NO_ENDLIST")
        details.append("流信号提前中断，结尾可能未录全")
    if reconnects > 0:
        reasons.append("RECONNECTED")
        details.append(f"重连 {reconnects} 次")
    if delivery.fallback_to_ts:
        reasons.append("MP4_FALLBACK_TS")
        details.append("已无损保存为 TS 原片")
    if late_start_s > late_start_tolerance_s:
        reasons.append("LATE_START")
        details.append(f"开播后迟入 {late_start_s:.1f} 秒")
    if early_end_s > early_end_tolerance_s:
        reasons.append("EARLY_END")
        details.append(f"提前结束 {early_end_s:.1f} 秒")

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
        summary="回放画质低于直播：" + "，".join(details),
    )
