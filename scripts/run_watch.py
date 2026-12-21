#!/usr/bin/env python3
"""Read-only observer for one run: JSONL events plus a terminal summary.

Default (snapshot replay): rebuilds the observable event sequence from persisted
artifacts only (attempt.json, events.jsonl, stderr/stdout alert lines, verify.json
and the read-only ledger row).  ``--follow`` polls a live run and additionally
detects first write, stage changes, stalls and recovery from capture.ts growth.

Never writes the ledger, the run directory or any artifact.  Old
supervisor_<task>.jsonl files are not used.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MEDIA_ROOT = ROOT / "media"
ATTEMPT_RE = re.compile(r"a(\d{3})")
ALERT_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s+([A-Z][A-Z0-9_]*)\s*$")
TERMINAL_STATES = {"VERIFIED", "PARTIAL", "FATAL", "UNKNOWN", "ALREADY_COMPLETE", "LOST", "INTERRUPTED"}


def iso(ts):
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_stamp(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def attempt_dirs(run_dir):
    try:
        return sorted((p for p in Path(run_dir).iterdir()
                       if p.is_dir() and ATTEMPT_RE.fullmatch(p.name)), key=lambda p: p.name)
    except OSError:
        return []


def alert_lines(path, offset=0):
    """Return (lines, new_offset). Only complete lines are consumed."""
    try:
        size = path.stat().st_size
    except OSError:
        return [], offset
    if size < offset:
        offset = 0
    if size == offset:
        return [], offset
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            data = handle.read()
    except OSError:
        return [], offset
    cut = data.rfind(b"\n")
    if cut < 0:
        return [], offset
    chunk = data[:cut + 1]
    parsed = []
    for line in chunk.decode("utf-8", errors="replace").splitlines():
        match = ALERT_RE.match(line)
        if match:
            parsed.append((float(match.group(1)), match.group(2)))
    return parsed, offset + cut + 1


def scan_alert_files(run_dir):
    """Full scan of persisted alert lines: totals plus per-attempt counts."""
    totals, per_attempt = {}, {}
    for folder in attempt_dirs(run_dir):
        counts = {}
        for name in ("stderr.log", "stdout.log"):
            rows, _ = alert_lines(folder / name, 0)
            for _, code in rows:
                counts[code] = counts.get(code, 0) + 1
        if counts:
            per_attempt[int(ATTEMPT_RE.fullmatch(folder.name).group(1))] = counts
            for code, n in counts.items():
                totals[code] = totals.get(code, 0) + n
    return totals, per_attempt


def read_ledger(media_root, run_id):
    """Read-only view of the run row and latest attempt details, if present."""
    db_path = Path(media_root) / ".natslive" / "recorder.sqlite"
    if not db_path.is_file():
        return None
    try:
        con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute("SELECT state, report, request, started FROM runs WHERE run_id=?",
                              (run_id,)).fetchone()
            rows = con.execute("SELECT ordinal, details FROM attempts WHERE run_id=? ORDER BY ordinal",
                               (run_id,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    report = None
    if row["report"]:
        try:
            report = json.loads(row["report"])
        except ValueError:
            report = None
    attempts = {}
    for item in rows:
        try:
            attempts[int(item["ordinal"])] = json.loads(item["details"])
        except ValueError:
            continue
    return {"state": row["state"], "report": report, "request": row["request"],
            "started": row["started"], "attempts": attempts}


def terminal_report(run_dir, ledger):
    verify = read_json(Path(run_dir) / "verify.json")
    state = ledger["state"] if ledger else None
    if verify is None and ledger:
        verify = ledger.get("report")
    if state is None and verify:
        state = verify.get("status")
    if state in TERMINAL_STATES and verify is not None:
        return True, state, verify
    return False, state, verify


def attempt_records(run_dir, ledger):
    records = {}
    for folder in attempt_dirs(run_dir):
        n = int(ATTEMPT_RE.fullmatch(folder.name).group(1))
        body = read_json(folder / "attempt.json") or (ledger or {}).get("attempts", {}).get(n) or {}
        records[n] = body
    return records


def build_summary(run_dir, ledger, totals, replay, notes):
    run_dir = Path(run_dir)
    terminal, state, report = terminal_report(run_dir, ledger)
    supervisor = read_json(run_dir / "supervisor.json") or {}
    records = attempt_records(run_dir, ledger)
    attempt_count = max(len(records), len(attempt_dirs(run_dir)))
    restarts = supervisor.get("restarts")
    if not isinstance(restarts, int):
        restarts = max(0, attempt_count - 1) if attempt_count else 0
    seconds = supervisor.get("seconds")
    if not isinstance(seconds, (int, float)):
        seconds = round(sum(float(a.get("seconds") or 0.0) for a in records.values()), 3)
    summary = {
        "event": "summary",
        "run_id": run_dir.name,
        "run_dir": str(run_dir),
        "replay": replay,
        "terminal": terminal,
        "status": (report or {}).get("status") or state,
        "state": state,
        "reasons": list((report or {}).get("reasons") or []),
        "attempts": attempt_count,
        "restarts": restarts,
        "seconds": seconds,
        "http_403": totals.get("HTTP_403", 0),
        "gap": totals.get("GAP", 0),
        "alerts": dict(sorted(totals.items())),
        "attempt_details": [
            {"attempt": n, "seconds": a.get("seconds"), "exit_code": a.get("exit_code"),
             "reason": a.get("reason"), "bytes": a.get("bytes")}
            for n, a in sorted(records.items())
        ],
        "notes": notes,
    }
    return summary


def replay(run_dir, media_root, alert_threshold, replay_notes=None):
    """Rebuild events ordered by persisted timestamps. Never invents stall history."""
    run_dir = Path(run_dir)
    run_id = run_dir.name
    ledger = read_ledger(media_root, run_id)
    records = attempt_records(run_dir, ledger)
    rows = []
    previous = None
    for folder in attempt_dirs(run_dir):
        n = int(ATTEMPT_RE.fullmatch(folder.name).group(1))
        body = records.get(n) or {}
        event_rows = []
        event_path = folder / "events.jsonl"
        if event_path.is_file():
            for line in event_path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    event_rows.append(json.loads(line))
                except ValueError:
                    continue
        started = parse_stamp(body.get("started_at"))
        ended = parse_stamp(body.get("ended_at"))
        if started is None and event_rows:
            started = event_rows[0].get("ts")
        if ended is None and body.get("ended_at"):
            ended = parse_stamp(body.get("ended_at"))
        if started is None:
            continue
        if n > 0:
            rows.append((started, 10, {
                "event": "restart", "attempt": n, "previous_attempt": previous,
                "previous_reason": (records.get(previous) or {}).get("reason"),
                "previous_exit_code": (records.get(previous) or {}).get("exit_code")}))
        rows.append((started, 20, {
            "event": "attempt_start", "attempt": n, "stage": body.get("stage"),
            "started_at": body.get("started_at") or iso(started)}))
        first_buffered = next((e.get("ts") for e in event_rows
                               if e.get("event") == "BUFFERED" and isinstance(e.get("ts"), (int, float))), None)
        if first_buffered is not None:
            rows.append((first_buffered, 25, {"event": "first_write", "attempt": n,
                                               "basis": "buffered_event"}))
        counts = {}
        for name in ("stderr.log", "stdout.log"):
            lines, _ = alert_lines(folder / name, 0)
            for ts, code in lines:
                counts[code] = counts.get(code, 0) + 1
                if counts[code] >= alert_threshold:
                    rows.append((ts, 30, {"event": "alert", "attempt": n, "code": code,
                                           "count": counts[code], "threshold": alert_threshold}))
        if ended is not None:
            rows.append((ended, 40, {
                "event": "attempt_end", "attempt": n, "reason": body.get("reason"),
                "exit_code": body.get("exit_code"), "seconds": body.get("seconds"),
                "bytes": body.get("bytes")}))
        previous = n
    rows.sort(key=lambda item: (item[0], item[1]))
    notes = list(replay_notes or [])
    first_events = None
    for folder in attempt_dirs(run_dir):
        probe = folder / "events.jsonl"
        if probe.is_file():
            first_events = probe
            break
    if first_events is not None:
        try:
            sample = [json.loads(x) for x in first_events.read_text(encoding="utf-8").splitlines()[:2]]
        except ValueError:
            sample = []
        if sample and all("run_id" not in row for row in sample) and not any("run_id" in n for n in notes):
            notes.append("events.jsonl rows carry no run_id; identity is derived from the run directory")
        source = next((row for row in sample if row.get("event") == "SOURCE"), None)
        if source is not None and "target_duration_s" not in source and not any("TARGETDURATION" in n for n in notes):
            notes.append("events.jsonl SOURCE lacks target_duration_s (pre-P1 journal)")
    if not any("stall" in n for n in notes):
        notes.append("replay shows persisted timestamps only; stall/recovery need live --follow polling of capture.ts")
    for ts, _, payload in rows:
        yield dict({"ts": iso(ts), "run_id": run_id}, **payload)
    terminal, state, report = terminal_report(run_dir, ledger)
    if terminal:
        stamp = parse_stamp((report or {}).get("verified_at"))
        if stamp is None and rows:
            stamp = rows[-1][0]
        yield {"ts": iso(stamp) if stamp else None, "run_id": run_id, "event": "terminal",
               "status": report.get("status"), "reasons": list(report.get("reasons") or [])}
    totals, _ = scan_alert_files(run_dir)
    yield build_summary(run_dir, ledger, totals, True, notes)


def follow(run_dir, media_root, alert_threshold, stall_seconds, interval, max_seconds=None):
    """Poll a live run. Emits only state changes/transitions, never a progress line per poll."""
    run_dir = Path(run_dir)
    run_id = run_dir.name
    state = {"attempts": {}, "offsets": {}, "previous": None, "terminal": False}
    started_at = time.monotonic()

    def emit(payload):
        print(json.dumps(payload, ensure_ascii=False), flush=True)

    while True:
        ledger = read_ledger(media_root, run_id)
        db_attempts = (ledger or {}).get("attempts", {})
        for folder in attempt_dirs(run_dir):
            n = int(ATTEMPT_RE.fullmatch(folder.name).group(1))
            item = state["attempts"].get(n)
            body = read_json(folder / "attempt.json") or {}
            if item is None:
                if n > 0:
                    prev = state["attempts"].get(n - 1, {})
                    emit({"ts": iso(time.time()), "run_id": run_id, "event": "restart",
                          "attempt": n, "previous_attempt": n - 1,
                          "previous_reason": (prev.get("reason")
                                              or (db_attempts.get(n - 1) or {}).get("reason")),
                          "previous_exit_code": prev.get("exit_code")})
                item = {"attempt": n, "size": 0, "last_growth": None, "first_write": False,
                        "stalled": False, "stage": None, "ended": False}
                state["attempts"][n] = item
                emit({"ts": iso(time.time()), "run_id": run_id, "event": "attempt_start",
                      "attempt": n, "stage": (db_attempts.get(n) or {}).get("stage") or body.get("stage")})
            stage = (db_attempts.get(n) or {}).get("stage") or body.get("stage")
            if stage and stage != item["stage"]:
                previous_stage = item["stage"]
                item["stage"] = stage
                emit({"ts": iso(time.time()), "run_id": run_id, "event": "stage",
                      "attempt": n, "stage": stage, "previous": previous_stage})
            for name in ("stderr.log", "stdout.log"):
                key = (n, name)
                lines, new_offset = alert_lines(folder / name, state["offsets"].get(key, 0))
                state["offsets"][key] = new_offset
                for ts, code in lines:
                    counts = item.setdefault("alert_counts", {})
                    counts[code] = counts.get(code, 0) + 1
                    if counts[code] >= alert_threshold:
                        emit({"ts": iso(ts), "run_id": run_id, "event": "alert", "attempt": n,
                              "code": code, "count": counts[code], "threshold": alert_threshold})
            capture = folder / "capture.ts"
            try:
                size = capture.stat().st_size
            except OSError:
                size = 0
            now = time.monotonic()
            if size > item["size"]:
                if not item["first_write"]:
                    item["first_write"] = True
                    emit({"ts": iso(time.time()), "run_id": run_id, "event": "first_write",
                          "attempt": n, "bytes": size})
                elif item["stalled"]:
                    item["stalled"] = False
                    emit({"ts": iso(time.time()), "run_id": run_id, "event": "recovered",
                          "attempt": n, "bytes": size})
                item["last_growth"] = now
                item["size"] = size
            elif (item["first_write"] and not item["stalled"]
                  and item["last_growth"] is not None and now - item["last_growth"] >= stall_seconds):
                item["stalled"] = True
                emit({"ts": iso(time.time()), "run_id": run_id, "event": "stall", "attempt": n,
                      "bytes": item["size"], "idle_s": round(now - item["last_growth"], 1)})
            if not item["ended"] and body:
                item["ended"] = True
                item.update({"reason": body.get("reason"), "exit_code": body.get("exit_code")})
                emit({"ts": iso(time.time()), "run_id": run_id, "event": "attempt_end",
                      "attempt": n, "reason": body.get("reason"), "exit_code": body.get("exit_code"),
                      "seconds": body.get("seconds"), "bytes": body.get("bytes")})
        terminal, status, report = terminal_report(run_dir, ledger)
        if terminal:
            emit({"ts": iso(time.time()), "run_id": run_id, "event": "terminal",
                  "status": report.get("status"), "reasons": list(report.get("reasons") or [])})
            totals, _ = scan_alert_files(run_dir)
            notes = ["live follow reads only persisted artifacts and read-only SQLite"]
            emit(build_summary(run_dir, ledger, totals, False, notes))
            return 0
        if max_seconds is not None and time.monotonic() - started_at >= max_seconds:
            totals, _ = scan_alert_files(run_dir)
            emit(build_summary(run_dir, ledger, totals, False, ["follow window elapsed before terminal state"]))
            return 0
        time.sleep(interval)


def resolve_target(target, media_root):
    path = Path(target)
    if path.is_dir():
        run_dir = path.resolve()
        parent = run_dir.parent
        media = parent.parent if parent.name == "runs" else Path(media_root).resolve()
        return run_dir, media
    rid = str(target)
    if not re.fullmatch(r"[0-9a-f]{32}", rid):
        raise SystemExit("run_watch: pass a 32-hex run_id or an existing run directory")
    media = Path(media_root).resolve()
    run_dir = media / "runs" / rid
    if not run_dir.is_dir():
        raise SystemExit(f"run_watch: run directory not found: {run_dir}")
    return run_dir, media


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only watcher for one Natslive run")
    parser.add_argument("target", help="run_id or run directory (media/runs/<run_id>)")
    parser.add_argument("--media-root", default=str(DEFAULT_MEDIA_ROOT))
    parser.add_argument("--follow", action="store_true", help="poll a live run instead of replaying a snapshot")
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--stall-seconds", type=float, default=60.0)
    parser.add_argument("--alert-threshold", type=int, default=1)
    parser.add_argument("--max-seconds", type=float, default=None)
    args = parser.parse_args(argv)
    run_dir, media = resolve_target(args.target, args.media_root)
    if args.follow:
        return follow(run_dir, media, max(1, args.alert_threshold), args.stall_seconds,
                      max(0.1, args.interval), args.max_seconds)
    for event in replay(run_dir, media, max(1, args.alert_threshold)):
        print(json.dumps(event, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
