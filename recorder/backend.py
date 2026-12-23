"""Bounded subprocess adapters; only controlled codes and numbers reach diagnostics."""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from .child_job import ChildJob
from .evidence import vod_evidence
from .util import redact_error, write_json_atomic, sha256_file

WORKER = str(Path(__file__).with_name("engine_worker.py").resolve())
WIN_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ALERTS = (
    ("GAP", r"sequence gap|skipped segment|missing segment|缺段|分片数量不匹配"),
    ("DISK_FULL", r"no space left|disk full|磁盘空间不足"),
    ("WRITE_DENIED", r"UnauthorizedAccessException|permission denied|access.+denied"),
    ("HTTP_403", r"\b403 (?:client error|forbidden)"),
    ("ERROR", r"\b(?:error|failed|failure|exception|unable to)\b|下载失败|校验不通过"),
)


class EngineError(RuntimeError):
    pass


def environment(cfg):
    env = dict(os.environ)
    if cfg.streamlink_pythonpath:
        env["PYTHONPATH"] = cfg.streamlink_pythonpath
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    return env


def serialize(data):
    return json.dumps(data, allow_nan=False).encode("utf-8")


def prepare_vod(cfg, url, quality, assertion, timeout):
    req = dict(mode="vod", quality=quality, url=url, assertion=assertion)
    result = subprocess.run([sys.executable, "-B", WORKER], env=environment(cfg), input=serialize(req),
                            capture_output=True, timeout=timeout, creationflags=WIN_FLAGS)
    try:
        plan = json.loads(result.stdout)
    except ValueError:
        raise EngineError("PLAN_WORKER_UNAVAILABLE") from None
    if result.returncode:
        code = plan.get("error", "PLAN_FAILED")
        if not re.fullmatch("[A-Z_]{2,60}", code):
            code = "PLAN_FAILED"
        raise EngineError(code)
    identity = [[row["seq"], row["duration"], row["uri_id"]] for row in plan["rows"]]
    plan["plan_sha256"] = hashlib.sha256(serialize([plan["height"], identity])).hexdigest()
    plan["manifest_sha256"] = hashlib.sha256(plan["playlist"].encode("utf-8")).hexdigest()
    return plan


def build_nm3u8dl_cmd(cfg, url, save_dir, save_name, tmp_dir):
    cmd = [cfg.n_m3u8dl_exe, str(url), "--save-dir", str(save_dir), "--save-name", save_name,
           "--tmp-dir", str(tmp_dir), "--no-log", "--auto-select", "--download-retry-count",
           str(cfg.n_m3u8dl_retry_count), "--check-segments-count", "--write-meta-json",
           "--binary-merge", "--del-after-done", "false"]
    threads = getattr(cfg, "n_m3u8dl_thread_count", None)
    if threads is not None:
        cmd.extend(["--thread-count", str(int(threads))])
    return cmd


def clean_transient(folder):
    """Only this adapter's exact, ephemeral link-bearing files. Never delete media."""
    temp = folder / "tmp" / "capture"
    for file in (folder / "frozen.m3u8", temp / "raw.m3u8", temp / "meta.json", temp / "meta_selected.json"):
        if file.is_file() and file.resolve() == file.absolute():
            file.unlink()


def save_receipts(folder, plan):
    try:
        return vod_evidence(folder, plan)
    except (ValueError, TypeError, IndexError, KeyError, OSError):
        return {"issues": ["UNREADABLE_RECEIPTS"], "gaps": [], "boundary": False}


_SEQ_RE = re.compile(r"(?:position|segment|seg|seq(?:uence)?)\s*[=:#]?\s*(\d{1,10})", re.I)


def _iso_utc(ts):
    return (datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.")
            + f"{int((ts % 1) * 1000):03d}Z")


def _alert_details(events):
    """Aggregate alert events without retaining raw backend lines or URLs."""
    merged = {}
    for event in events:
        code = event["code"]
        detail = merged.setdefault(code, {"code": code, "count": 0, "first": None,
                                          "last": None, "seqs": []})
        detail["count"] += 1
        ts = event["ts"]
        if detail["first"] is None or ts < detail["first"]:
            detail["first"] = ts
        if detail["last"] is None or ts > detail["last"]:
            detail["last"] = ts
        seq = event.get("seq")
        if isinstance(seq, int) and seq not in detail["seqs"] and len(detail["seqs"]) < 20:
            detail["seqs"].append(seq)
    return [{"code": d["code"], "count": d["count"], "first_ts": _iso_utc(d["first"]),
             "last_ts": _iso_utc(d["last"]), "seqs": d["seqs"]} for d in merged.values()]


def _drain(pipe, path, alerts, alert_events, worker_errors, lock, on_alert=None):
    try:
        with pipe, path.open("x", encoding="utf-8") as log:
            for raw in iter(lambda: pipe.readline(16 * 1024), b""):
                text = raw.decode("utf-8", errors="replace")
                if text.startswith("{") and '"error"' in text:
                    try:
                        obj = json.loads(text)
                    except ValueError:
                        obj = None
                    if isinstance(obj, dict) and obj.get("error") == "WORKER_EXCEPTION":
                        with lock:
                            worker_errors.append(obj)
                for name, pattern in ALERTS:
                    if re.search(pattern, text, re.I):
                        ts = time.time()
                        match = _SEQ_RE.search(text)
                        seq = int(match.group(1)) if match else None
                        with lock:
                            alerts.append(name)
                            alert_events.append({"code": name, "ts": ts, "seq": seq})
                        log.write(f"{ts:.3f} {name}\n")
                        log.flush()
                        if on_alert is not None:
                            try:
                                on_alert(name)
                            except Exception:
                                pass
                        break
    except OSError:
        with lock:
            alerts.append("DIAGNOSTIC_WRITE_FAILED")
        # No raw stream data is copied to a log.
        pipe.close()


def _progress(folder, mode):
    files = [folder / "capture.ts"]
    if mode == "vod":
        files.extend((folder / "tmp").glob("capture/*/*"))
    total = 0
    for path in files:
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def _stop(process):
    if process.poll() is None:
        try:
            process.terminate()
            process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


def capture(owner, folder, desc, item, deadline, plan=None, *, open_until=None):
    """Exclusive, new per-attempt output and tmp directories; no product discovery by glob."""
    cfg = owner.cfg
    file = folder / "capture.ts"
    mode = desc.mode
    request = None
    item["output"] = str(file)
    if mode == "live":
        from .supervisor import effective_streamlink_timeouts
        seg_timeout, stream_timeout = effective_streamlink_timeouts(cfg)
        cmd = [sys.executable, "-B", WORKER]
        request = serialize(dict(mode=mode, url=desc.url, quality=owner.quality, options={
            "stream-segment-attempts": cfg.streamlink_segment_attempts,
            "stream-segment-threads": cfg.streamlink_segment_threads,
            "hls-playlist-reload-attempts": cfg.streamlink_playlist_reload_attempts,
            "stream-segment-timeout": seg_timeout,
            "stream-timeout": stream_timeout,
        }))
    else:
        manifest = folder / "frozen.m3u8"
        with manifest.open("x", encoding="utf-8", newline="\n") as f:
            f.write(plan["playlist"])
        if sha256_file(manifest) != plan["manifest_sha256"]:
            raise EngineError("MANIFEST_CHANGED")
        item["plan_sha256"] = plan["plan_sha256"]
        write_json_atomic(folder / "plan.json", {k: v for k, v in plan.items() if k != "playlist"})
        cmd = build_nm3u8dl_cmd(cfg, manifest, folder, "capture", folder / "tmp")
        if os.name == "nt":
            # Start only a passive relay. Release it after Job assignment and SQLite note.
            request = serialize(cmd)
            cmd = [sys.executable, "-B", str(Path(__file__).with_name("child_job.py").resolve())]
    if file.exists():
        raise EngineError("OUTPUT_EXISTS")
    if open_until is None:
        open_until = min(deadline, time.monotonic() + cfg.startup_timeout_s)
    if time.monotonic() >= open_until:
        raise subprocess.TimeoutExpired("startup", 0)
    proc = subprocess.Popen(cmd, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.PIPE if request else subprocess.DEVNULL,
                            creationflags=WIN_FLAGS, env=environment(cfg))
    owner._proc = proc
    owner.child_pid = proc.pid
    item.update(pid=proc.pid, reason="RUNNING", stage="stream")
    alerts, readers, alert_events, worker_errors = [], [], [], []
    alert_lock = threading.Lock()
    last = time.monotonic()
    size = 0
    job = None
    returncode = None
    try:
        job = ChildJob()
        job.attach(proc)
        owner.note(item)
        alert_cb = (
            # The default argument is deliberate early binding: `att` must be
            # captured now, not when the alert fires. Nothing after this point
            # mutates `attempt`, so reading it later would give the same value,
            # but the binding keeps that guarantee local.
            (lambda code, att=item.get("attempt", 0): owner.emit_alert(code, att))  # noqa: B008
            if hasattr(owner, "emit_alert")
            else None
        )
        for name in ("stdout", "stderr"):
            thread = threading.Thread(
                target=_drain,
                args=(
                    getattr(proc, name),
                    folder / (name + ".log"),
                    alerts,
                    alert_events,
                    worker_errors,
                    alert_lock,
                    alert_cb,
                ),
                daemon=True,
            )
            thread.start()
            readers.append(thread)
        if request:
            try:
                proc.stdin.write(request)
                proc.stdin.close()
            except BrokenPipeError:
                pass
        while True:
            now = time.monotonic()
            if owner.stop_event.is_set():
                item["reason"] = "STOPPED"
                break
            if now >= deadline:
                item["reason"] = "RUNTIME_LIMIT"
                break
            returncode = proc.poll()
            if returncode is not None:
                item["reason"] = "END" if returncode == 0 else "BACKEND_EXIT"
                size = max(size, _progress(folder, mode))
                break
            actual = _progress(folder, mode)
            if actual > size:
                last, size = now, actual
            if (size and now - last >= cfg.stall_timeout_s) or (not size and now >= open_until):
                item["reason"] = "STALLED" if size else "STARTUP_TIMEOUT"
                break
            with alert_lock:
                storage_failure = any(a in alerts for a in ("DISK_FULL", "WRITE_DENIED", "DIAGNOSTIC_WRITE_FAILED"))
            if storage_failure:
                item["reason"] = "STORAGE_FAILURE"
                break
            owner.stop_event.wait(min(cfg.poll_interval_s, max(0, deadline-now)))
    finally:
        try:
            _stop(proc)
        finally:
            if job:
                close = getattr(job, "close", None)
                if callable(close):
                    close()
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            if not readers:
                proc.stdout.close()
                proc.stderr.close()
        for thread in readers:
            thread.join(timeout=3)
        returncode = proc.returncode
        with alert_lock:
            if any(t.is_alive() for t in readers):
                alerts.append("LOG_NOT_DRAINED")
            item.update(exit_code=returncode, alerts=sorted(set(alerts)), progress_bytes=size,
                        alert_details=_alert_details(alert_events))
            if worker_errors:
                worker = worker_errors[-1]
                item["error"] = {"type": redact_error(str(worker.get("error_type") or "WorkerError"), 80),
                                 "message": redact_error(str(worker.get("error_message") or ""), 300),
                                 "location": redact_error(str(worker.get("error_location") or ""), 120)}
        owner._proc = None
        owner.child_pid = None
    if file.is_file() and not file.is_symlink() and file.stat().st_size:
        item.update(sha256=sha256_file(file), bytes=file.stat().st_size)
        if mode == "vod":
            item["evidence"] = save_receipts(folder, plan)
            write_json_atomic(folder / 'receipts.json', item['evidence'])
    elif item["reason"] == "END":
        item["reason"] = "NO_PRODUCT"
    if mode == "live" and returncode == 4:
        item["reason"] = "UNSUPPORTED_SOURCE"
    elif mode == "live" and returncode == 5:
        item["reason"] = "WORKER_EXCEPTION"
    if "DISK_FULL" in alerts or "WRITE_DENIED" in alerts:
        item["reason"] = "STORAGE_FAILURE"
