"""Artifact verification and idempotent commit.

Exit-code contract for callers:
  0 = complete, 2 = partial with localized gaps, 1 = fatal / no artifact.
"""
from __future__ import annotations

import json
import math
import sqlite3
import uuid

from .evidence import technical
from .naming import _FileLock
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .util import StorageError, read_json, sha256_file, utc_stamp, write_json_atomic

EXIT_COMPLETE = 0
EXIT_FATAL = 1
EXIT_PARTIAL = 2


@dataclass
class PlaylistInfo:
    segments: int = 0
    total_duration: float = 0.0
    min_duration: float = 0.0
    target_duration: float = 0.0
    endlist: bool = False
    discontinuity_count: int = 0
    has_map: bool = False
    has_key: bool = False


def parse_playlist_text(text: str) -> PlaylistInfo:
    info = PlaylistInfo()
    durs: list[float] = []
    pending = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            try:
                pending = float(line.split(":", 1)[1].split(",", 1)[0])
            except ValueError:
                pending = 0.0
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            info.target_duration = float(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-DISCONTINUITY"):
            info.discontinuity_count += 1
        elif line.startswith("#EXT-X-MAP"):
            info.has_map = True
        elif line.startswith("#EXT-X-KEY"):
            if "METHOD=NONE" not in line:
                info.has_key = True
        elif line == "#EXT-X-ENDLIST":
            info.endlist = True
        elif not line.startswith("#"):
            info.segments += 1
            if pending is not None:
                durs.append(pending)
                pending = None
    info.total_duration = sum(durs)
    info.min_duration = min(durs) if durs else 0.0
    return info


def parse_playlist(path: str | Path) -> PlaylistInfo:
    return parse_playlist_text(Path(path).read_text(encoding="utf-8", errors="replace"))


def ffprobe_duration(path: str | Path, timeout: float = 120.0) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        return float(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None
    except Exception:
        return None


def dts_non_monotonic(path: str | Path, timeout: float = 180.0) -> int | None:
    """Compatibility diagnostic: no samples and a failing probe are not zero errors."""
    try:
        result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                 "-show_entries", "packet=dts_time", "-of", "csv=p=0", str(path)],
                                capture_output=True, text=True, timeout=timeout)
        if result.returncode or result.stderr.strip():
            return None
        stamps = [float(line.split(",")[0]) for line in result.stdout.splitlines() if line.strip(", ")]
        if not stamps or not all(math.isfinite(t) for t in stamps):
            return None
        # Deliberate offset pairing: the two sides differ in length by one by
        # construction, so strict=True would always raise.
        return sum(a > b for a, b in zip(stamps, stamps[1:]))  # noqa: B905
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def find_segment_count(meta_path, product_path=None):
    """Selected metadata describes a plan only; never use it as an actual count."""
    if meta_path:
        try:
            data = read_json(meta_path)
            if isinstance(data, list) and len(data) == 1 and type(data[0].get("SegmentsCount")) is int:
                return data[0]["SegmentsCount"]
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    return None


def scan_backend_log(path):
    if not path or not Path(path).is_file():
        return []
    alerts = []
    with Path(path).open("r", encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if re.search(r"skipped|failed|error|sequence gap|unable to|下载失败|校验不通过", line, re.I):
                alerts.append("BACKEND_WARNING")
    return alerts


def verify_artifact(task_id, product_path, playlist_path, mode="vod", meta_path=None,
                    backend_log=None, tolerance_factor=0.5, live_expected_segments=None, discontinuities=None):
    """Untrusted/manual inspection cannot issue an authoritative archive receipt."""
    product = Path(product_path)
    base = dict(task_id=task_id, mode=mode, product=str(product), coverage="UNKNOWN",
                status="FATAL", exit_code=EXIT_FATAL, verified_at=utc_stamp())
    if not product.is_file() or not product.stat().st_size:
        return dict(base, reasons=["NO_PRODUCT"])
    if mode == "vod" and not (playlist_path and Path(playlist_path).is_file()):
        return dict(base, reasons=["PLAYLIST_MISSING"])
    pl = parse_playlist(playlist_path) if playlist_path and Path(playlist_path).is_file() else PlaylistInfo()
    if pl.has_key:
        return dict(base, reasons=["UNSUPPORTED_ENCRYPTION"])
    metrics = technical(product)
    reasons = []
    if metrics.get("failure"):
        reasons.append(metrics["failure"])
    if mode == "vod":
        if not pl.endlist or not pl.segments or pl.min_duration <= 0:
            reasons.append("UNBOUNDED_PLAYLIST")
        if (metrics["actual_duration_s"] is not None and
                abs(metrics["actual_duration_s"] - pl.total_duration) > tolerance_factor * pl.min_duration):
            reasons.append("DURATION_DIFF")
    dis = discontinuities or {}
    if dis.get("restarts") or dis.get("timed_out") or dis.get("stopped"):
        reasons.append("SUPERVISOR_DISCONTINUITY")
    if scan_backend_log(backend_log):
        reasons.append("BACKEND_LOG_ALERTS")
    base.update(metrics, expected_segments=pl.segments, expected_duration_s=pl.total_duration,
                planned_segments=find_segment_count(meta_path), actual_segments=None,
                product_bytes=product.stat().st_size, product_sha256=sha256_file(product),
                status="PARTIAL" if reasons else "UNKNOWN", exit_code=EXIT_PARTIAL,
                reasons=reasons or ["UNBOUND_MANUAL_INPUT"], discontinuities=dis)
    return base


def commit_result(report, manifest_path, index_path):
    """Legacy/manual diagnostics only. Repair missing and torn exports, including same-key retries."""
    manifest, index = Path(manifest_path), Path(index_path)
    key = f"{report['task_id']}:{report.get('product_sha256', 'none')}"
    record = dict(report, artifact_key=key, committed_at=utc_stamp())
    with _FileLock(manifest.with_suffix(".lock")):
        manifest.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(manifest.parent / "inspections.sqlite")
        try:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS reports(key TEXT PRIMARY KEY, data TEXT)")
                old = db.execute("SELECT data FROM reports WHERE key=?", (key,)).fetchone()
                same = old is not None and json.loads(old[0]).get("status") == report["status"]
                db.execute("INSERT OR REPLACE INTO reports VALUES (?,?)", (key, json.dumps(record)))
            rows = [r[0] for r in db.execute("SELECT data FROM reports ORDER BY rowid")]
            stage = index.with_suffix("." + uuid.uuid4().hex + ".tmp")
            try:
                with stage.open("x", encoding="utf-8") as f:
                    f.writelines(line + "\n" for line in rows)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(stage, index)
            finally:
                stage.unlink(missing_ok=True)
            write_json_atomic(manifest, record)
        finally:
            db.close()
    return dict(committed=True, already_complete=same, artifact_key=key, manifest=str(manifest),
                index_appended=old is None, index_count=len(rows))


def _process_alive(pid: int) -> bool:
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def quarantine_residuals(work_dir: str | Path,
                         patterns: tuple[str, ...] = ("*.tmp*", "*.part"),
                         active_window_s: float = 60.0, force: bool = False) -> list[dict]:
    """Move crash residues under quarantine/, recursively, preserving relative paths.

    Rules:
    - never leaves work_dir;
    - skips files newer than `active_window_s` unless force=True;
    - skips everything when work/.active names a live PID;
    - moved files keep their relative path under quarantine/.
    """
    work = Path(work_dir)
    if not work.exists():
        return []
    root = work.resolve()
    active_pid = None
    marker = work / ".active"
    if marker.exists():
        try:
            active_pid = int(marker.read_text(encoding="utf-8").strip())
        except Exception:
            active_pid = None
    if active_pid and _process_alive(active_pid):
        return [{"from": str(marker), "to": "", "status": "SKIPPED_ACTIVE", "reason": "active_pid_alive"}]

    qdir = work / "quarantine"
    moved: list[dict] = []
    now = time.time()
    for pattern in patterns:
        for path in sorted(work.rglob(pattern)):
            if not path.is_file():
                continue
            try:
                rel = path.resolve().relative_to(root)
            except ValueError:
                continue
            if "quarantine" in rel.parts:
                continue
            if not force and (now - path.stat().st_mtime) < active_window_s:
                moved.append({"from": str(path), "to": "", "status": "SKIPPED_ACTIVE",
                              "reason": "recent_mtime"})
                continue
            target = qdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            n = 2
            base_target = target
            while target.exists():
                target = base_target.with_name(f"{base_target.name}.{n}")
                n += 1
            try:
                path.replace(target)
                moved.append({"from": str(path), "to": str(target), "status": "MOVED",
                              "reason": "ORPHAN_PART"})
            except OSError as e:
                moved.append({"from": str(path), "to": "", "status": "MOVE_FAILED",
                              "reason": f"errno={e.errno}"})
    return moved


def verify_and_commit(task_id: str, product_path: str | Path, playlist_path: str | Path | None,
                      work_dir: str | Path, quarantine: bool = False, **kwargs) -> dict:
    work = Path(work_dir)
    report: dict = {"task_id": task_id, "status": "FATAL", "exit_code": EXIT_FATAL,
                    "reasons": ["COMMIT_NOT_STARTED"], "product": str(product_path)}
    try:
        report = verify_artifact(task_id, product_path, playlist_path, **kwargs)
        if quarantine:
            report["quarantine"] = quarantine_residuals(work)
        write_json_atomic(work / "verify.json", report)
        commit = commit_result(report, work / "manifest.json", work / "index.jsonl")
        report["commit"] = commit
        write_json_atomic(work / "verify.json", report)
    except StorageError as e:
        report["status"] = "FATAL"
        report["exit_code"] = EXIT_FATAL
        report.setdefault("reasons", []).append(e.kind)
        report["storage_error"] = {"kind": e.kind, "path": e.path, "detail": e.detail}
    return report
