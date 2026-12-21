"""run_watch.py: read-only JSONL observation and terminal summary for one run."""
import hashlib
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WATCH = ROOT / "scripts" / "run_watch.py"
RUN_18304 = ROOT / "media" / "runs" / "6beca4b531ef4e51997e4d59f6c1c220"


def run_watch(*args):
    cp = subprocess.run([sys.executable, "-B", str(WATCH), *args], cwd=ROOT,
                        capture_output=True, text=True, timeout=30,
                        env=dict(os.environ, PYTHONUTF8="1"))
    if cp.returncode:
        raise AssertionError(cp.stderr or cp.stdout)
    return [json.loads(line) for line in cp.stdout.splitlines() if line.strip()]


class RunWatchTests(unittest.TestCase):
    @unittest.skipUnless(RUN_18304.is_dir(), "18304 run artifacts not present")
    def test_replay_18304_matches_known_facts(self):
        rows = run_watch("6beca4b531ef4e51997e4d59f6c1c220")
        alerts = [row for row in rows if row["event"] == "alert"]
        self.assertEqual(sum(1 for row in alerts if row["code"] == "HTTP_403"), 6)
        self.assertEqual(sum(1 for row in alerts if row["code"] == "GAP"), 21)
        self.assertEqual(sum(1 for row in rows if row["event"] == "restart"), 10)
        self.assertEqual(sum(1 for row in rows if row["event"] == "attempt_start"), 11)
        terminal = [row for row in rows if row["event"] == "terminal"]
        self.assertEqual(len(terminal), 1)
        self.assertEqual(terminal[0]["status"], "PARTIAL")
        summary = rows[-1]
        self.assertEqual(summary["event"], "summary")
        self.assertEqual((summary["attempts"], summary["restarts"]), (11, 10))
        self.assertEqual((summary["http_403"], summary["gap"]), (6, 21))
        self.assertEqual(summary["status"], "PARTIAL")
        self.assertEqual(summary["seconds"], 1989.141)

    def test_replay_synthetic_is_read_only_and_summarizes(self):
        scratch = ROOT / ".scratch"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        media = Path(tmp.name) / "media"
        run_dir = media / "runs" / ("a" * 32)
        for attempt, reason, alerts in ((0, "WORKER_EXCEPTION", ["HTTP_403", "GAP", "GAP"]),
                                        (1, "END", [])):
            folder = run_dir / f"a{attempt:03d}"
            folder.mkdir(parents=True)
            (folder / "events.jsonl").write_text(
                json.dumps({"event": "SOURCE", "ts": 100.0 + attempt * 100, "height": 720, "variant": "v"}) + "\n")
            (folder / "stderr.log").write_text("".join(f"{100.5 + attempt * 100 + i:.3f} {code}\n"
                                                       for i, code in enumerate(alerts)))
            body = {"attempt": attempt, "started_at": "2026-12-16T10:00:00Z",
                    "ended_at": "2026-12-16T10:00:10Z", "exit_code": 5 if attempt == 0 else 0,
                    "reason": reason, "seconds": 10.0, "bytes": 123, "stage": "stream"}
            (folder / "attempt.json").write_text(json.dumps(body))
        (run_dir / "supervisor.json").write_text(json.dumps({"restarts": 1, "seconds": 21.0}))
        (run_dir / "verify.json").write_text(json.dumps({
            "run_id": run_dir.name, "status": "PARTIAL", "reasons": ["RESTARTED", "WORKER_EXCEPTION"],
            "verified_at": "2026-12-16T10:00:21Z"}))
        before = {str(p.relative_to(run_dir)): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in run_dir.rglob("*") if p.is_file()}
        rows = run_watch(str(run_dir))
        after = {str(p.relative_to(run_dir)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in run_dir.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(sum(1 for row in rows if row["event"] == "restart"), 1)
        self.assertEqual(sum(1 for row in rows if row["event"] == "alert" and row["code"] == "GAP"), 2)
        summary = rows[-1]
        self.assertEqual((summary["status"], summary["attempts"], summary["restarts"]), ("PARTIAL", 2, 1))
        self.assertEqual((summary["http_403"], summary["gap"], summary["seconds"]), (1, 2, 21.0))
        self.assertTrue(any("pre-P1" in note for note in summary["notes"]))

    def test_follow_terminal_run_emits_summary_without_writing(self):
        scratch = ROOT / ".scratch"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        media = Path(tmp.name) / "media"
        run_dir = media / "runs" / ("b" * 32)
        folder = run_dir / "a000"
        folder.mkdir(parents=True)
        (folder / "capture.ts").write_bytes(b"x" * 10)
        (folder / "stderr.log").write_text("100.500 HTTP_403\n")
        (folder / "attempt.json").write_text(json.dumps({
            "attempt": 0, "started_at": "2026-12-16T10:00:00Z", "ended_at": "2026-12-16T10:00:05Z",
            "exit_code": 0, "reason": "END", "seconds": 5.0, "bytes": 10, "stage": "stream"}))
        (run_dir / "supervisor.json").write_text(json.dumps({"restarts": 0, "seconds": 5.0}))
        (run_dir / "verify.json").write_text(json.dumps({
            "run_id": run_dir.name, "status": "VERIFIED", "reasons": [],
            "verified_at": "2026-12-16T10:00:06Z"}))
        rows = run_watch(str(run_dir), "--follow", "--interval", "0.1", "--max-seconds", "3")
        kinds = [row["event"] for row in rows]
        self.assertIn("first_write", kinds)
        self.assertIn("alert", kinds)
        self.assertIn("terminal", kinds)
        self.assertEqual(rows[-1]["event"], "summary")
        self.assertEqual(rows[-1]["status"], "VERIFIED")
        self.assertEqual(rows[-1]["http_403"], 1)

    def test_follow_detects_stall_and_recovery_in_real_time(self):
        scratch = ROOT / ".scratch"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        run_dir = Path(tmp.name) / "media" / "runs" / ("c" * 32)
        folder = run_dir / "a000"
        folder.mkdir(parents=True)
        capture = folder / "capture.ts"
        capture.write_bytes(b"x")
        proc = subprocess.Popen(
            [sys.executable, "-B", str(WATCH), str(run_dir), "--follow", "--interval", "0.05",
             "--stall-seconds", "0.25", "--max-seconds", "15"],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", env=dict(os.environ, PYTHONUTF8="1"))
        lines = queue.Queue()

        def pump():
            for line in proc.stdout:
                lines.put(line.strip())

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        seen = []

        def next_event(kind, timeout=10.0):
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"timeout waiting for {kind}; saw {[r['event'] for r in seen]}")
                line = lines.get(timeout=remaining)
                if not line:
                    continue
                row = json.loads(line)
                seen.append(row)
                if row["event"] == kind:
                    return row

        try:
            self.assertEqual(next_event("first_write")["bytes"], 1)
            stall = next_event("stall")
            self.assertGreaterEqual(stall["idle_s"], 0.2)
            capture.write_bytes(b"x" * 25)
            self.assertEqual(next_event("recovered")["bytes"], 25)
            (folder / "attempt.json").write_text(json.dumps({
                "attempt": 0, "started_at": "2026-12-16T10:00:00Z", "ended_at": "2026-12-16T10:00:05Z",
                "exit_code": 0, "reason": "END", "seconds": 5.0, "bytes": 25, "stage": "stream"}))
            (run_dir / "supervisor.json").write_text(json.dumps({"restarts": 0, "seconds": 5.0}))
            (run_dir / "verify.json").write_text(json.dumps({
                "run_id": run_dir.name, "status": "PARTIAL", "reasons": ["TEST_TERMINAL"],
                "verified_at": "2026-12-16T10:00:06Z"}))
            summary = next_event("summary")
            kinds = [row["event"] for row in seen]
            self.assertLess(kinds.index("first_write"), kinds.index("stall"))
            self.assertLess(kinds.index("stall"), kinds.index("recovered"))
            self.assertEqual(summary["status"], "PARTIAL")
        finally:
            proc.wait(timeout=10)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            reader.join(timeout=5)
            stderr = proc.stderr.read()
            proc.stdout.close()
            proc.stderr.close()
        self.assertEqual(proc.returncode, 0, stderr)


if __name__ == "__main__":
    unittest.main()
