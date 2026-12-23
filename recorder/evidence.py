"""Evidence for a single isolated capture. Neither an exit code nor a playlist is a receipt."""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import tempfile
from datetime import datetime

from .util import sha256_file, utc_stamp, write_json_atomic


def technical(path, timeout=1800):
    """Decode every A/V stream and require actual, monotone DTS samples on every track."""
    out = {"decode": "UNKNOWN", "tracks": [], "actual_duration_s": None}
    try:
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                "format=duration:stream=index,codec_type,codec_name,width,height",
                                "-of", "json", str(path)], capture_output=True, timeout=timeout)
        if probe.returncode or probe.stderr.strip():
            return dict(out, failure="PROBE_FAILED")
        info = json.loads(probe.stdout)
        tracks = [s for s in info["streams"] if s["codec_type"] in ("audio", "video")]
        if {s["codec_type"] for s in tracks} != {"audio", "video"}:
            return dict(out, failure="AV_TRACK_MISSING")
        duration = float(info["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError
        out.update(tracks=tracks, actual_duration_s=duration)
        indexes = {s["index"] for s in tracks}
        last = {}
        with tempfile.TemporaryFile() as packets:
            result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "packet=stream_index,dts_time",
                                     "-of", "csv=p=0", str(path)], stdout=packets, stderr=subprocess.PIPE,
                                    timeout=timeout)
            if result.returncode or result.stderr.strip():
                return dict(out, failure="DTS_UNREADABLE")
            packets.seek(0)
            for line in packets:
                fields = line.strip().split(b",")
                if not fields[0].isdigit() or int(fields[0]) not in indexes:
                    continue
                index, stamp = int(fields[0]), float(fields[1])
                if not math.isfinite(stamp) or stamp < last.get(index, -math.inf):
                    return dict(out, failure="DTS_NON_MONOTONIC")
                last[index] = stamp
        if set(last) != indexes:
            return dict(out, failure="DTS_NO_SAMPLES")
        result = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path),
                                 "-map", "0:v", "-map", "0:a", "-f", "null", "-"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
        if result.returncode or result.stderr.strip():
            return dict(out, decode="FAIL", failure="DECODE_FAILED")
        return dict(out, decode="PASS")
    except (OSError, KeyError, IndexError, TypeError, ValueError, subprocess.TimeoutExpired):
        return dict(out, failure="PROBE_INCONCLUSIVE")


def _digest_range(file, n):
    h = hashlib.sha256()
    if n <= 0:
        return None
    while n:
        data = file.read(min(n, 1 << 20))
        if not data:
            return None
        h.update(data)
        n -= len(data)
    return h.hexdigest()


_ISO_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)"
)


def _clean_bound(value):
    if not isinstance(value, str) or not _ISO_TIMESTAMP_RE.fullmatch(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    return value if parsed.tzinfo is not None else None


def _seconds(iso):
    cleaned = _clean_bound(iso)
    if cleaned is None:
        return None
    return datetime.fromisoformat(cleaned.replace("Z", "+00:00").replace("z", "+00:00")).timestamp()


def live_evidence(directory, bounds):
    path = directory / "events.jsonl"
    if isinstance(bounds, (tuple, list)) and len(bounds) == 2:
        raw_start, raw_end = bounds
    else:
        raw_start = raw_end = None
    bounds = (_clean_bound(raw_start), _clean_bound(raw_end))
    data = {"gaps": [], "issues": [], "committed": 0, "expected": 0, "boundary": False,
            "bounds": {"started_at": bounds[0], "ended_at": bounds[1]}}
    if not path.is_file():
        return data
    observed, buffered, end = {}, [], None
    sources = 0
    with path.open(encoding="utf-8") as events:
        for line in events:
            row = json.loads(line)
            tag = row["event"]
            if not isinstance(tag, str):
                raise ValueError("INVALID_EVENT")
            if tag == "SOURCE":
                sources += 1
                if not isinstance(row.get("variant"), str) or not row["variant"]:
                    raise ValueError("INVALID_SOURCE")
                data.update(variant=row["variant"], height=row["height"])
                target = row.get("target_duration_s")
                if isinstance(target, (int, float)) and not isinstance(target, bool) and math.isfinite(target) and target > 0:
                    data["target_duration_s"] = float(target)
                    data["target_duration_source"] = "playlist"
            elif tag == "OBSERVED":
                duration = row["duration"]
                if (type(row["seq"]) is not int or row["seq"] < 0
                        or type(row["epoch"]) is not int or row["epoch"] < 0
                        or type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0):
                    raise ValueError("INVALID_OBSERVATION")
                if row["seq"] in observed:
                    data["issues"].append("DUPLICATE_OBSERVATION")
                    continue
                if not isinstance(row.get("uri_id"), str) or not row["uri_id"]:
                    data["issues"].append("MISSING_SEGMENT_IDENTITY")
                observed[row["seq"]] = row
            elif tag == "BUFFERED":
                if (type(row["seq"]) is not int or row["seq"] < 0
                        or type(row["size"]) is not int or row["size"] <= 0
                        or not isinstance(row.get("sha256"), str)):
                    raise ValueError("INVALID_RECEIPT")
                buffered.append(row)
            elif tag == "DECLARED_GAP":
                data["gaps"].append({"kind": "DECLARED_GAP"})
            elif tag == "ENDLIST":
                if type(row["last"]) is not int or row["last"] < 0:
                    raise ValueError("INVALID_ENDLIST")
                if end is not None and row["last"] != end:
                    data["issues"].append("CONFLICTING_ENDLIST")
                end = row["last"]
            else:
                data["issues"].append(tag)
    if sources != 1:
        data["issues"].append("UNBOUND_SOURCE")
    if not observed:
        return data
    seq = sorted(observed)
    data["first"], data["last"] = seq[0], seq[-1]
    data["expected"] = seq[-1] - seq[0] + 1
    data["endlist"] = end == seq[-1]
    data["expected_duration_s"] = sum(row["duration"] for row in observed.values())
    if not math.isfinite(data["expected_duration_s"]):
        raise ValueError("INVALID_TIMELINE")
    data["min_duration_s"] = min(row["duration"] for row in observed.values())
    data["max_extinf_s"] = max(row["duration"] for row in observed.values())
    if "target_duration_s" not in data:
        # Older event journals did not record the playlist TARGETDURATION. Never
        # substitute max(EXTINF): the legacy gate is reported as unproven instead.
        data["target_duration_s"] = None
        data["target_duration_source"] = "missing"
    data["tolerance_s"] = data["min_duration_s"] * 0.5
    committed = []
    with (directory / "capture.ts").open("rb") as f:
        for row in buffered:
            if _digest_range(f, row["size"]) != row["sha256"]:
                data["issues"].append("FILE_BYTES_DISAGREE")
                break
            committed.append(row["seq"])
        if f.read(1):
            data["issues"].append("UNACCOUNTED_BYTES")
    data["committed"] = len(committed)
    if committed != sorted(set(committed)) or not set(committed).issubset(observed):
        data["issues"].append("SEQUENCE_ORDER")
    written = set(committed)
    previous, clock, anchor = None, None, None
    intervals = []
    for n in seq:
        row = observed[n]
        if previous is not None and n != previous + 1:
            data["gaps"].append({"kind": "UNOBSERVED_RANGE", "first": previous + 1, "last": n - 1,
                                 "after_utc_s": clock, "before_utc_s": _seconds(row.get("pdt"))})
            clock = None
        if previous is not None and row["epoch"] != observed[previous]["epoch"]:
            data["issues"].append("DISCONTINUITY")
            clock = None
        pdt = _seconds(row.get("pdt"))
        if pdt is not None:
            if clock is not None and abs(pdt - clock) > 0.25:
                data["gaps"].append({"kind": "TIMELINE_JUMP", "seq": n,
                                     "expected_utc_s": clock, "actual_utc_s": pdt})
            clock = pdt
        if previous is None:
            anchor = clock
        start = clock
        if clock is not None:
            clock += row["duration"]
        intervals.append({"epoch": row["epoch"], "seq": n, "start_utc_s": start, "end_utc_s": clock,
                          "duration": row["duration"], "written": n in written})
        if n not in written:
            data["gaps"].append({"kind": "NOT_WRITTEN", **intervals[-1]})
        previous = n
    data.update(first_utc_s=anchor, end_utc_s=clock)
    target = data.get("target_duration_s")
    max_extinf = data["max_extinf_s"]
    reasonable_target = (isinstance(target, (int, float)) and not isinstance(target, bool)
                         and math.isfinite(target) and target > 0
                         and target <= max(15.0, 3.0 * max_extinf) and target <= 30.0)
    if reasonable_target:
        boundary_tol = min(1.25, max(0.25, max_extinf - 0.05))
    else:
        boundary_tol = 0.25
    data["boundary_tolerance_s"] = boundary_tol
    start, finish = map(_seconds, bounds)
    if start is not None and finish is not None and start < finish and anchor is not None and clock is not None:
        start_deficit = max(0.0, anchor - start)
        end_deficit = max(0.0, finish - clock)
        total_deficit = start_deficit + end_deficit
        data["boundary"] = (
            data["endlist"]
            and start_deficit < boundary_tol
            and end_deficit < boundary_tol
            and total_deficit < boundary_tol
        )
        late = start_deficit >= boundary_tol
        early = end_deficit >= boundary_tol
        if not late and not early and total_deficit >= boundary_tol:
            if end_deficit >= start_deficit:
                early = True
            else:
                late = True
        if late:
            data["gaps"].append({"kind": "LATE_START", "from_utc_s": start, "to_utc_s": anchor})
        if early:
            data["gaps"].append({"kind": "EARLY_END", "from_utc_s": clock, "to_utc_s": finish})
    write_json_atomic(directory / "coverage.json", {"intervals": intervals, "gaps": data["gaps"]})
    return data


def vod_evidence(directory, plan):
    rows = plan["rows"]
    data = {"gaps": [], "issues": [], "boundary": False, "committed": 0, "expected": len(rows),
            "expected_duration_s": sum(row["duration"] for row in rows),
            "tolerance_s": min(row["duration"] for row in rows) * 0.5, "height": plan["height"]}
    tmp = directory / "tmp" / "capture"
    meta = tmp / "meta_selected.json"
    if not meta.is_file():
        data["issues"].append("NO_BACKEND_MANIFEST")
        return data
    selected = json.loads(meta.read_text(encoding="utf-8-sig"))
    if not isinstance(selected, list) or len(selected) != 1:
        data["issues"].append("TRACK_SELECTION_AMBIGUOUS")
        return data
    track = selected[0]
    playlist = track.get("Playlist") if isinstance(track, dict) else None
    parts = playlist.get("MediaParts") if isinstance(playlist, dict) else None
    if (not isinstance(parts, list) or len(parts) != 1 or playlist.get("IsLive")
            or type(track.get("SegmentsCount")) is not int or track["SegmentsCount"] != len(rows)):
        data["issues"].append("BACKEND_PLAN_MISMATCH")
        return data
    segments = parts[0].get("MediaSegments") if isinstance(parts[0], dict) else None
    if not isinstance(segments, list) or len(segments) != len(rows):
        data["issues"].append("SEGMENT_COUNT_MISMATCH")
        return data
    for i, (actual, goal) in enumerate(zip(segments, rows, strict=True)):
        if (not isinstance(actual, dict) or type(actual.get("Index")) is not int
                or actual["Index"] < 0 or actual["Index"] != segments[0]["Index"] + i or actual.get("IsEncrypted")
                or type(actual.get("Duration")) not in (float, int) or not 0 < actual["Duration"] < math.inf
                or actual["Duration"] > 1e308
                or not math.isclose(actual["Duration"], goal["duration"], abs_tol=0.00001)
                or not isinstance(actual.get("Url"), str) or not actual["Url"]
                or hashlib.sha256(actual["Url"].encode()).hexdigest() != goal["exact"]):
            data["issues"].append("BACKEND_SEQUENCE_MISMATCH")
            return data
    # 0.6.0 writes one numbered directory for the selected muxed TS rendition.
    tracks = [p for p in tmp.iterdir() if p.is_dir()]
    if len(tracks) != 1:
        data["issues"].append("RECEIPTS_NOT_AVAILABLE")
        return data
    files = {}
    for p in tracks[0].iterdir():
        if not p.is_file() or p.is_symlink() or not re.fullmatch(r"[0-9]+\.ts", p.name) or int(p.stem) in files:
            data["issues"].append("UNEXPECTED_SEGMENT_FILE")
            return data
        files[int(p.stem)] = p
    if sorted(files) != list(range(len(rows))):
        data["issues"].append("DISK_SEQUENCE_MISMATCH")
        return data
    with (directory / "capture.ts").open("rb") as f:
        for i, goal in enumerate(rows):
            segment = files[i]
            if _digest_range(f, segment.stat().st_size) != sha256_file(segment):
                data["gaps"].append({"kind": "MERGE_BYTES_MISMATCH", "seq": goal["seq"]})
                return data
            data["committed"] += 1
        if f.read(1):
            data["issues"].append("UNACCOUNTED_BYTES")
            return data
    data["boundary"] = True
    return data


REASON_TEXT = {
    "RESTARTED": "至少一个 attempt 失败后 supervisor 已重启",
    "RUNTIME_LIMIT": "到达总预算（max_runtime）后被终止",
    "BACKEND_EXIT": "后端进程非 0 退出（未正常 END）",
    "WORKER_EXCEPTION": "engine_worker 内部异常（见 attempts[].error）",
    "COVERAGE_GAP": "产物存在未写入或未观测区间（见 candidates[].evidence.gaps）",
    "BACKEND_INCOMPLETE": "attempt 未以 END 正常结束",
    "BACKEND_ALERT": "后端日志命中告警（见 alert_details）",
    "DURATION_MISMATCH": "媒体时长与预期差超出容差",
    "NO_PRODUCT": "没有可用产物",
    "ARCHIVE_NOT_READY": "回放暂未上架或暂不可用",
    "STREAM_TARGET_NOT_FOUND": "取址成功但没有匹配机位的流",
    "UNBOUND_EPISODE": "返回的节目与请求 ID 不一致",
    "AMBIGUOUS_STREAM_TARGET": "同一机位存在多个候选流，无法唯一确定",
    "SOURCE_TARGET_MISMATCH": "解析出的目标与请求的节目或机位不一致",
    "HTTP_403": "分片请求返回 HTTP 403",
    "GAP": "后端报告分片序号缺口",
    "ERROR": "后端日志命中 ERROR 关键字",
    "DISK_FULL": "磁盘空间不足",
    "WRITE_DENIED": "写入被拒绝",
}


def _reason_text(code):
    if code in REASON_TEXT:
        return REASON_TEXT[code]
    if code.startswith("FAILED_"):
        return f"代码路径抛出 {code[7:]}（见 attempts[].error）"
    return code


def verdict(rid, request, result, work, bounds=(None, None), bounds_error=None):
    """Retain all attempts. No fallback to a previous file when the last attempt fails."""
    attempts = result["attempts"]
    reasons = []
    if result["restarts"]:
        reasons.append("RESTARTED")
    if result["reason"] != "END":
        reasons.append(result["reason"])
    candidates = []
    for item in attempts:
        if not item.get("sha256"):
            continue
        folder = work / ("a%03d" % item["attempt"])
        file = folder / "capture.ts"
        if str(file) != item["output"] or not file.is_file() or file.is_symlink() or sha256_file(file) != item["sha256"]:
            reasons.append("PRODUCT_CHANGED")
            continue
        metrics = technical(file)
        try:
            if request["mode"] == "live":
                evidence = live_evidence(folder, bounds)
            else:
                evidence = item["evidence"]
        except (OSError, KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError):
            evidence = {"boundary": False, "gaps": [], "issues": ["INCOMPLETE_EVIDENCE"]}
        issues = list(evidence["issues"])
        if (request["mode"] == "live" and metrics.get("actual_duration_s")
                and evidence.get("expected_duration_s") and evidence.get("tolerance_s") is not None):
            diff = abs(float(metrics["actual_duration_s"]) - float(evidence["expected_duration_s"]))
            strict_tol = float(evidence["tolerance_s"])
            target = evidence.get("target_duration_s")
            source = evidence.get("target_duration_source")
            if source == "playlist" and isinstance(target, (int, float)) and target > 0:
                legacy_tol = 2.0 * float(target)
                legacy_ok = diff <= legacy_tol
                legacy_state = "PASS" if legacy_ok else "FAIL"
            else:
                legacy_tol = None
                legacy_ok = None
                legacy_state = "UNPROVEN_NO_TARGETDURATION"
            evidence["a1_gates"] = {
                "diff_s": round(diff, 3),
                "legacy_tolerance_s": legacy_tol,
                "a1_legacy_ok": legacy_ok,
                "legacy_state": legacy_state,
                "target_duration_source": source or "missing",
                "strict_tolerance_s": strict_tol,
                "a1_strict_ok": diff <= strict_tol,
            }
        if metrics.get("failure"):
            issues.append(metrics["failure"])
        if evidence["gaps"]:
            issues.append("COVERAGE_GAP")
        if item["exit_code"] != 0 or item["reason"] != "END":
            issues.append("BACKEND_INCOMPLETE")
        if item.get("alerts"):
            issues.append("BACKEND_ALERT")
        if item.get("camera") != request["camera"]:
            issues.append("UNCONFIRMED_CAMERA")
        height = evidence.get("height")
        if request["quality"] != "best":
            height = int(request["quality"][:-1])
        if height and any(track.get("height") != height for track in metrics["tracks"] if track["codec_type"] == "video"):
            issues.append("QUALITY_MISMATCH")
        if metrics["actual_duration_s"] and evidence.get("expected_duration_s"):
            if abs(metrics["actual_duration_s"] - evidence["expected_duration_s"]) > evidence["tolerance_s"]:
                issues.append("DURATION_MISMATCH")
        reasons.extend(issues)
        candidates.append(dict(metrics, attempt=item["attempt"], evidence=evidence, product=str(file),
                               product_bytes=item["bytes"], product_sha256=item["sha256"],
                               plan_sha256=item.get("plan_sha256")))
    details = candidates[0] if len(attempts) == len(candidates) == 1 else {}
    proof = details.get("evidence", {})
    complete = (not reasons and len(attempts) == len(candidates) == 1 and proof.get("boundary")
                and proof.get("committed") == proof.get("expected") and proof.get("expected", 0) > 0
                and details.get("decode") == "PASS")
    if not candidates:
        reasons.append("NO_PRODUCT")
    if not complete and not reasons:
        reasons.append("COVERAGE_NOT_PROVEN")
    status = ("VERIFIED" if complete else "FATAL" if not candidates else
              "UNKNOWN" if set(reasons) <= {"COVERAGE_NOT_PROVEN", "UNCONFIRMED_CAMERA"} else "PARTIAL")
    reason_codes = list(dict.fromkeys(reasons))
    primary_item = next((a for a in attempts if a.get("reason") not in ("END", "ALREADY_COMPLETE")), None)
    primary = None
    if primary_item is not None:
        primary = {key: primary_item.get(key) for key in ("attempt", "reason", "exit_code", "alerts", "stage")}
        if primary_item.get("error"):
            primary["error"] = primary_item["error"]
    if status == "VERIFIED":
        failure_stage = None
    elif primary_item is not None:
        failure_stage = primary_item.get("stage") or "unknown"
    else:
        failure_stage = "verify"
    detail_codes = list(reason_codes)
    for item in attempts:
        for alert in item.get("alerts") or []:
            if alert not in detail_codes:
                detail_codes.append(alert)
    reason_details = [{"code": code, "text": _reason_text(code)} for code in detail_codes]
    a1_gates = [dict((c.get("evidence") or {})["a1_gates"], attempt=c["attempt"]) for c in candidates
                if (c.get("evidence") or {}).get("a1_gates")]
    return dict(details, run_id=rid, task_id=request["episode"], mode=request["mode"], status=status,
                coverage="COMPLETE" if complete else ("PARTIAL" if status == "PARTIAL" else "UNKNOWN"),
                reasons=reason_codes, attempts=attempts, candidates=candidates, a1_gates=a1_gates,
                failure_stage=failure_stage, primary=primary, reason_details=reason_details,
                bounds_error=bounds_error,
                exit_code={"VERIFIED": 0, "FATAL": 1}.get(status, 2), verified_at=utc_stamp())
