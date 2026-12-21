#!/usr/bin/env python3
"""Read-only cross-attempt coverage audit for one run.

Reads a000...aN coverage.json / attempt.json / verify.json (events.jsonl is a
fallback when coverage.json is absent). Reports per-attempt written/observed
sequence counts, union, duplicates, missing span, and compare with verify.json
candidate committed/expected totals. Never merges media and never writes state.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ATTEMPT_RE = re.compile(r"a(\d{3})")


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def resolve_target(target, media_root):
    path = Path(target)
    if path.is_dir():
        run_dir = path.resolve()
        parent = run_dir.parent
        media = parent.parent if parent.name == "runs" else Path(media_root).resolve()
        return run_dir, media
    rid = str(target)
    if not re.fullmatch(r"[0-9a-f]{32}", rid):
        raise SystemExit("cross_attempt_audit: pass a 32-hex run_id or a run directory")
    media = Path(media_root).resolve()
    run_dir = media / "runs" / rid
    if not run_dir.is_dir():
        raise SystemExit(f"cross_attempt_audit: run directory not found: {run_dir}")
    return run_dir, media


def attempt_dirs(run_dir: Path):
    try:
        return sorted((p for p in run_dir.iterdir() if p.is_dir() and ATTEMPT_RE.fullmatch(p.name)),
                      key=lambda p: p.name)
    except OSError:
        return []


def coverage_for(folder: Path):
    """Return (written seqs, observed seqs, source, gaps_recorded)."""
    coverage = read_json(folder / "coverage.json")
    if isinstance(coverage, dict) and isinstance(coverage.get("intervals"), list):
        intervals = coverage["intervals"]
        written = [int(i["seq"]) for i in intervals
                   if isinstance(i, dict) and i.get("written") is True and isinstance(i.get("seq"), int)]
        observed = [int(i["seq"]) for i in intervals if isinstance(i, dict) and isinstance(i.get("seq"), int)]
        gaps = coverage.get("gaps")
        return written, observed, "coverage", len(gaps) if isinstance(gaps, list) else None
    events_path = folder / "events.jsonl"
    if events_path.is_file():
        written, observed = [], []
        try:
            lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or not isinstance(row.get("seq"), int):
                continue
            if row.get("event") == "BUFFERED":
                written.append(row["seq"])
            elif row.get("event") == "OBSERVED":
                observed.append(row["seq"])
        return written, observed, "events", None
    return [], [], "none", None


def audit(run_dir: Path):
    run_dir = Path(run_dir)
    verify = read_json(run_dir / "verify.json") or {}
    candidates = {}
    for candidate in verify.get("candidates") or []:
        if not isinstance(candidate, dict) or not isinstance(candidate.get("attempt"), int):
            continue
        ev = candidate.get("evidence") or {}
        candidates[candidate["attempt"]] = {
            "committed": ev.get("committed"), "expected": ev.get("expected"),
            "first": ev.get("first"), "last": ev.get("last"),
            "gaps": len(ev.get("gaps") or []),
        }
    attempts = []
    seq_owners = {}
    occurrences = 0
    within_dups = {}
    for folder in attempt_dirs(run_dir):
        n = int(ATTEMPT_RE.fullmatch(folder.name).group(1))
        body = read_json(folder / "attempt.json") or {}
        written, observed, source, gaps_recorded = coverage_for(folder)
        counts = Counter(written)
        dup_within = sorted(seq for seq, count in counts.items() if count > 1)
        if dup_within:
            within_dups[n] = dup_within
        for seq in sorted(set(written)):
            seq_owners.setdefault(seq, []).append(n)
        occurrences += len(written)
        candidate = candidates.get(n) or {}
        attempts.append({
            "attempt": n, "dir": folder.name, "source": source,
            "reason": body.get("reason"), "exit_code": body.get("exit_code"),
            "seconds": body.get("seconds"),
            "observed_intervals": len(observed), "written": len(written),
            "unique_written": len(set(written)),
            "first_written": min(written) if written else None,
            "last_written": max(written) if written else None,
            "gaps_recorded": gaps_recorded,
            "verify_committed": candidate.get("committed"),
            "verify_expected": candidate.get("expected"),
            "verify_matches": (candidate.get("committed") == len(written)) if candidate else None,
        })
    union = sorted(seq_owners)
    duplicates = {seq: owners for seq, owners in seq_owners.items() if len(owners) > 1}
    first = union[0] if union else None
    last = union[-1] if union else None
    span = (last - first + 1) if union else 0
    missing_in_span = span - len(union) if union else 0
    committed_sum = sum(item["written"] for item in attempts)
    observed_sum = sum(item["observed_intervals"] for item in attempts)
    verify_committed = sum(c.get("committed") or 0 for c in candidates.values())
    verify_expected = sum(c.get("expected") or 0 for c in candidates.values())
    verify_has_candidates = bool(candidates)
    expected_sum = sum(item["verify_expected"] or 0 for item in attempts) if verify_has_candidates else None
    result = {
        "run_id": run_dir.name,
        "run_dir": str(run_dir),
        "attempts_total": len(attempts),
        "attempts": attempts,
        "totals": {
            "written_occurrences": committed_sum,
            "unique_written": len(union),
            "observed_intervals": observed_sum,
            "duplicates_across_attempts": len(duplicates) * 0 + sum(1 for s in seq_owners.values() if len(s) > 1),
            "duplicate_occurrences": occurrences - len(union),
            "duplicate_seqs_sample": dict(list(sorted(duplicates.items()))[:20]),
            "within_attempt_duplicates": within_dups,
            "first_written": first, "last_written": last,
            "written_span": span, "missing_in_span": missing_in_span,
        },
        "verify": {
            "has_candidates": verify_has_candidates,
            "candidate_attempts": sorted(candidates),
            "committed_sum": verify_committed if verify_has_candidates else None,
            "expected_sum": verify_expected if verify_has_candidates else None,
            "audit_committed_sum": committed_sum,
            "audit_expected_sum": expected_sum,
            "committed_sum_matches": (committed_sum == verify_committed) if verify_has_candidates else None,
            "unique_written_matches": (len(union) == verify_committed) if verify_has_candidates else None,
            "expected_sum_matches": (expected_sum == verify_expected) if verify_has_candidates else None,
        },
    }
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only cross-attempt coverage audit")
    ap.add_argument("target", help="run_id or run directory")
    ap.add_argument("--media-root", default=str(ROOT / "media"))
    args = ap.parse_args(argv)
    run_dir, _ = resolve_target(args.target, args.media_root)
    print(json.dumps(audit(run_dir), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
