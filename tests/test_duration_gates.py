"""WP2: A1 duration gates (legacy 2*TD vs strict 0.5*min EXTINF) are recorded separately."""
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from recorder.evidence import verdict
from recorder.util import sha256_file


class A1DurationGateTests(unittest.TestCase):
    def run_verdict(self, actual_duration):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        folder = work / "a000"
        folder.mkdir()
        product = folder / "capture.ts"
        product.write_bytes(b"fixture-bytes")
        item = {"attempt": 0, "started_at": "2026-12-15T12:00:00Z", "ended_at": "2026-12-15T12:00:06Z",
                "exit_code": 0, "reason": "END", "output": str(product), "camera": "main",
                "bytes": 13, "sha256": sha256_file(product)}
        result = {"attempts": [item], "restarts": 0, "reason": "END"}
        request = {"episode": "18300", "mode": "live", "camera": "main", "quality": "best"}
        evidence = {"expected_duration_s": 6.0, "min_duration_s": 2.0, "target_duration_s": 2.0,
                    "target_duration_source": "playlist",
                    "tolerance_s": 1.0, "gaps": [], "issues": [], "boundary": True,
                    "committed": 3, "expected": 3}
        metrics = {"actual_duration_s": actual_duration, "decode": "PASS", "tracks": []}
        with patch("recorder.evidence.technical", return_value=metrics), \
                patch("recorder.evidence.live_evidence", return_value=evidence):
            return verdict(uuid.uuid4().hex, request, result, work,
                           ("2026-12-15T12:00:00Z", "2026-12-15T12:00:06Z"))

    def test_both_gates_pass_within_strict_tolerance(self):
        report = self.run_verdict(6.5)
        self.assertEqual(report["status"], "VERIFIED")
        gate = report["a1_gates"][0]
        self.assertTrue(gate["a1_legacy_ok"])
        self.assertTrue(gate["a1_strict_ok"])
        self.assertEqual(gate["attempt"], 0)
        self.assertEqual(gate["strict_tolerance_s"], 1.0)
        self.assertEqual(gate["legacy_tolerance_s"], 4.0)
        self.assertEqual(report["evidence"]["a1_gates"]["diff_s"], 0.5)

    def test_legacy_passes_but_strict_fails_is_not_verified(self):
        report = self.run_verdict(8.0)
        self.assertEqual(report["status"], "PARTIAL")
        self.assertIn("DURATION_MISMATCH", report["reasons"])
        gate = report["a1_gates"][0]
        self.assertTrue(gate["a1_legacy_ok"])
        self.assertFalse(gate["a1_strict_ok"])
        self.assertEqual(gate["diff_s"], 2.0)

    def test_both_gates_fail(self):
        report = self.run_verdict(11.0)
        self.assertEqual(report["status"], "PARTIAL")
        gate = report["a1_gates"][0]
        self.assertFalse(gate["a1_legacy_ok"])
        self.assertFalse(gate["a1_strict_ok"])
        self.assertEqual(gate["diff_s"], 5.0)

    def test_missing_target_duration_is_unproven_not_substituted(self):
        report = self.run_verdict_with_evidence(6.5, {
            "expected_duration_s": 6.0, "min_duration_s": 2.0, "target_duration_s": None,
            "target_duration_source": "missing", "max_extinf_s": 2.0, "tolerance_s": 1.0,
            "gaps": [], "issues": [], "boundary": True, "committed": 3, "expected": 3})
        gate = report["a1_gates"][0]
        self.assertIsNone(gate["a1_legacy_ok"])
        self.assertIsNone(gate["legacy_tolerance_s"])
        self.assertEqual(gate["legacy_state"], "UNPROVEN_NO_TARGETDURATION")
        self.assertEqual(gate["target_duration_source"], "missing")
        self.assertTrue(gate["a1_strict_ok"])

    def test_legacy_gate_uses_playlist_target_duration(self):
        report = self.run_verdict_with_evidence(9.5, {
            "expected_duration_s": 8.0, "min_duration_s": 2.0, "target_duration_s": 5.0,
            "target_duration_source": "playlist", "max_extinf_s": 2.0, "tolerance_s": 1.0,
            "gaps": [], "issues": [], "boundary": True, "committed": 4, "expected": 4})
        gate = report["a1_gates"][0]
        self.assertEqual(gate["legacy_tolerance_s"], 10.0)
        self.assertTrue(gate["a1_legacy_ok"])
        self.assertEqual(gate["target_duration_source"], "playlist")

    def run_verdict_with_evidence(self, actual_duration, evidence):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        folder = work / "a000"
        folder.mkdir()
        product = folder / "capture.ts"
        product.write_bytes(b"fixture-bytes")
        item = {"attempt": 0, "started_at": "2026-12-15T12:00:00Z", "ended_at": "2026-12-15T12:00:06Z",
                "exit_code": 0, "reason": "END", "output": str(product), "camera": "main",
                "bytes": 13, "sha256": sha256_file(product)}
        result = {"attempts": [item], "restarts": 0, "reason": "END"}
        request = {"episode": "18300", "mode": "live", "camera": "main", "quality": "best"}
        metrics = {"actual_duration_s": actual_duration, "decode": "PASS", "tracks": []}
        with patch("recorder.evidence.technical", return_value=metrics), \
                patch("recorder.evidence.live_evidence", return_value=evidence):
            return verdict(uuid.uuid4().hex, request, result, work,
                           ("2026-12-15T12:00:00Z", "2026-12-15T12:00:06Z"))

    def test_live_evidence_reads_playlist_target_duration_and_flags_old_samples(self):
        from recorder.evidence import live_evidence
        import hashlib
        import json
        for provided in (True, False):
            with self.subTest(provided=provided):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                folder = Path(tmp.name)
                payload = b"segment-bytes"
                (folder / "capture.ts").write_bytes(payload)
                source = {"event": "SOURCE", "ts": 1.0, "height": 1080, "variant": "v"}
                if provided:
                    source["target_duration_s"] = 6.0
                events = [source,
                          {"event": "OBSERVED", "ts": 1.0, "seq": 0, "epoch": 0, "duration": 4.0,
                           "uri_id": "u", "pdt": None},
                          {"event": "BUFFERED", "ts": 2.0, "seq": 0, "size": len(payload),
                           "sha256": hashlib.sha256(payload).hexdigest()},
                          {"event": "ENDLIST", "ts": 2.0, "last": 0}]
                (folder / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events))
                evidence = live_evidence(folder, (None, None))
                self.assertEqual(evidence["max_extinf_s"], 4.0)
                if provided:
                    self.assertEqual(evidence["target_duration_s"], 6.0)
                    self.assertEqual(evidence["target_duration_source"], "playlist")
                else:
                    self.assertIsNone(evidence["target_duration_s"])
                    self.assertEqual(evidence["target_duration_source"], "missing")


if __name__ == "__main__":
    unittest.main()
