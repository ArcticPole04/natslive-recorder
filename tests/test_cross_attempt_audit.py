"""cross_attempt_audit.py: read-only cross-attempt coverage reconciliation."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "scripts" / "cross_attempt_audit.py"
RUN_18304 = ROOT / "media" / "runs" / "6beca4b531ef4e51997e4d59f6c1c220"


def run_audit(*args):
    cp = subprocess.run([sys.executable, "-B", str(AUDIT), *args], cwd=ROOT, capture_output=True,
                        text=True, timeout=30, env=dict(os.environ, PYTHONUTF8="1"))
    if cp.returncode:
        raise AssertionError(cp.stderr or cp.stdout)
    return json.loads(cp.stdout)


class CrossAttemptAuditTests(unittest.TestCase):
    def test_synthetic_union_duplicates_missing_and_verify_mismatch(self):
        scratch = ROOT / ".scratch"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        run_dir = Path(tmp.name) / "media" / "runs" / ("d" * 32)
        a0, a1, a2 = run_dir / "a000", run_dir / "a001", run_dir / "a002"
        for d in (a0, a1, a2):
            d.mkdir(parents=True)
        (a0 / "coverage.json").write_text(json.dumps({
            "intervals": [
                {"seq": 0, "epoch": 0, "written": True}, {"seq": 1, "epoch": 0, "written": False},
                {"seq": 2, "epoch": 0, "written": True}],
            "gaps": [{"kind": "NOT_WRITTEN", "seq": 1}]}))
        (a0 / "attempt.json").write_text(json.dumps({"attempt": 0, "reason": "WORKER_EXCEPTION",
                                                     "exit_code": 5, "seconds": 10.0}))
        (a1 / "coverage.json").write_text(json.dumps({
            "intervals": [
                {"seq": 2, "epoch": 0, "written": True}, {"seq": 3, "epoch": 0, "written": True},
                {"seq": 4, "epoch": 0, "written": True}], "gaps": []}))
        (a1 / "attempt.json").write_text(json.dumps({"attempt": 1, "reason": "END",
                                                     "exit_code": 0, "seconds": 6.0}))
        (run_dir / "verify.json").write_text(json.dumps({
            "candidates": [
                {"attempt": 0, "evidence": {"committed": 2, "expected": 3, "gaps": [{"seq": 1}]}},
                {"attempt": 1, "evidence": {"committed": 3, "expected": 4, "gaps": []}}]}))
        before = {str(p.relative_to(run_dir)): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in run_dir.rglob("*") if p.is_file()}
        result = run_audit(str(run_dir))
        after = {str(p.relative_to(run_dir)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in run_dir.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(result["attempts_total"], 3)
        by_attempt = {a["attempt"]: a for a in result["attempts"]}
        self.assertEqual((by_attempt[0]["written"], by_attempt[0]["observed_intervals"]), (2, 3))
        self.assertEqual(by_attempt[2]["source"], "none")
        totals = result["totals"]
        self.assertEqual(totals["written_occurrences"], 5)
        self.assertEqual(totals["unique_written"], 4)
        self.assertEqual(totals["duplicate_occurrences"], 1)
        self.assertEqual(totals["duplicate_seqs_sample"], {"2": [0, 1]})
        self.assertEqual((totals["first_written"], totals["last_written"], totals["written_span"]), (0, 4, 5))
        self.assertEqual(totals["missing_in_span"], 1)
        verify = result["verify"]
        self.assertEqual((verify["committed_sum"], verify["expected_sum"]), (5, 7))
        self.assertTrue(verify["committed_sum_matches"])
        self.assertTrue(verify["expected_sum_matches"])
        self.assertFalse(verify["unique_written_matches"])

    @unittest.skipUnless(RUN_18304.is_dir(), "18304 run artifacts not present")
    def test_18304_reproduces_232_of_600_with_no_duplicates(self):
        result = run_audit("6beca4b531ef4e51997e4d59f6c1c220")
        totals = result["totals"]
        self.assertEqual(result["attempts_total"], 11)
        self.assertEqual(totals["written_occurrences"], 232)
        self.assertEqual(totals["unique_written"], 232)
        self.assertEqual(totals["duplicate_occurrences"], 0)
        self.assertEqual(totals["within_attempt_duplicates"], {})
        self.assertEqual((totals["first_written"], totals["last_written"], totals["written_span"]), (310, 1214, 905))
        self.assertEqual(totals["missing_in_span"], 673)
        verify = result["verify"]
        self.assertEqual((verify["committed_sum"], verify["expected_sum"]), (232, 600))
        self.assertTrue(verify["committed_sum_matches"])
        self.assertTrue(verify["unique_written_matches"])
        self.assertTrue(verify["expected_sum_matches"])
        self.assertEqual(verify["candidate_attempts"], [0, 1, 3, 5, 7, 8, 9, 10])


if __name__ == "__main__":
    unittest.main()
