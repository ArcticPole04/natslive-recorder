"""Offline regression guards for plausible but incomplete P1 archives."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tests._tiers import slow_integration

from recorder import cli
from recorder.evidence import verdict
from recorder.ledger import Ledger

if __package__:
    from . import test_recording as fixture
else:
    import test_recording as fixture

ROOT = Path(__file__).resolve().parents[1]
LIVE = {"episode": "18302", "mode": "live", "camera": "main", "quality": "best"}


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _live_run(
    media: Path, *, missing_tail: bool = False, middle_second: int = 2
) -> dict:
    """Replay worker receipts against real TS bytes through verdict and publication."""
    ledger = Ledger(media)
    with ledger.lease(LIVE, 1) as (rid, work):
        folder = work / "a000"
        folder.mkdir()
        product = folder / "capture.ts"
        events = [
            {
                "event": "SOURCE",
                "height": None,
                "variant": "local",
                "target_duration_s": 2,
            }
        ]
        with product.open("xb") as output:
            for i, second in enumerate((0, middle_second, 4)):
                seq = 2008 + i
                events.append(
                    {
                        "event": "OBSERVED",
                        "seq": seq,
                        "epoch": 0,
                        "duration": 2.0,
                        "uri_id": f"s{i}",
                        "pdt": f"2026-12-09T08:00:{second:02d}Z",
                    }
                )
                if missing_tail and i == 2:
                    continue
                data = (fixture.FIXTURE / f"s{i}.ts").read_bytes()
                output.write(data)
                events.append(
                    {
                        "event": "BUFFERED",
                        "seq": seq,
                        "size": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                )
        events.append({"event": "ENDLIST", "last": 2010})
        (folder / "events.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
        )
        item = {
            "attempt": 0,
            "output": str(product),
            "bytes": product.stat().st_size,
            "sha256": _digest(product),
            "exit_code": 0,
            "reason": "END",
            "camera": "main",
        }
        ledger.note(rid, item)
        result = {"attempts": [item], "restarts": 0, "reason": "END"}
        report = verdict(rid, LIVE, result, work, (fixture.START, fixture.FINISH))
        return ledger.finish(rid, report)


def _crash_after_link(media: Path) -> None:
    """Child only: leave the durable intent and both names of the new inode."""
    link = os.link

    def publish_then_exit(src: Path, dst: Path) -> None:
        link(src, dst)
        os._exit(73)

    with patch("recorder.ledger.os.link", new=publish_then_exit):
        _live_run(media)


def _flip_one_bit(path: Path) -> str:
    with path.open("r+b") as stream:
        middle = path.stat().st_size // 2
        stream.seek(middle)
        changed = stream.read(1)[0] ^ 1
        stream.seek(middle)
        stream.write(bytes([changed]))
    return _digest(path)


class IncidentGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.media = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def _assert_state(self, rid: str, status: str, code: int) -> None:
        ledger = Ledger(self.media)
        work, final = ledger.paths(rid)
        with ledger.connection() as db:
            state, body = db.execute(
                "SELECT state, report FROM runs WHERE run_id=?", (rid,)
            ).fetchone()
        self.assertEqual(state, status)
        reports = [json.loads(body)]
        for name in ("verify.json", "manifest.json", "index.jsonl"):
            reports.append(json.loads((work / name).read_text(encoding="utf-8")))
        for report in reports:
            self.assertEqual(
                (report["run_id"], report["status"], report["exit_code"]),
                (rid, status, code),
            )
        if status == "PARTIAL":
            self.assertFalse(final.exists())
            self.assertTrue(all(r["coverage"] == "PARTIAL" for r in reports))

    def test_decodable_missing_tail_fails_strict_gate_and_locates_loss(self) -> None:
        # 18302: the old 2 * TARGETDURATION tolerance hid a two-second loss.
        report = _live_run(self.media, missing_tail=True)
        self.assertEqual(report["decode"], "PASS")
        gate = report["a1_gates"][0]
        self.assertIs(gate["a1_legacy_ok"], True)
        self.assertIs(gate["a1_strict_ok"], False)
        self.assertIn("DURATION_MISMATCH", report["reasons"])
        self.assertIn("COVERAGE_GAP", report["reasons"])
        proof = report["evidence"]
        self.assertEqual((proof["committed"], proof["expected"]), (2, 3))
        path = Path(report["product"]).with_name("coverage.json")
        coverage = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(coverage["gaps"], proof["gaps"])
        self.assertEqual(
            [(g["kind"], g["seq"]) for g in coverage["gaps"]], [("NOT_WRITTEN", 2010)]
        )
        self._assert_state(report["run_id"], "PARTIAL", 2)

    def test_opposite_clock_jumps_cannot_cancel_into_complete_coverage(self) -> None:
        # A one-second hole and overlap leave both endpoints and total time intact.
        report = _live_run(self.media, middle_second=3)
        proof = report["evidence"]
        self.assertTrue(proof["boundary"])
        self.assertEqual((proof["committed"], proof["expected"]), (3, 3))
        self.assertEqual(report["decode"], "PASS")
        self.assertIs(report["a1_gates"][0]["a1_strict_ok"], True)
        self.assertEqual(
            [
                (g["kind"], g["seq"], g["actual_utc_s"] - g["expected_utc_s"])
                for g in proof["gaps"]
            ],
            [("TIMELINE_JUMP", 2009, 1), ("TIMELINE_JUMP", 2010, -1)],
        )
        self.assertEqual(report["reasons"], ["COVERAGE_GAP"])
        self._assert_state(report["run_id"], "PARTIAL", 2)

    def _vod(self, *, empty_first: bool = False) -> dict:
        """Use a stable loopback plan across runs; replace only the native downloader."""
        if not hasattr(self, "server"):
            self.enterContext(
                patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"})
            )
            self.server = self.enterContext(
                ThreadingHTTPServer(("127.0.0.1", 0), fixture.Fixture)
            )
            self.server.base = f"http://127.0.0.1:{self.server.server_port}"
            self.server.manifest = (fixture.FIXTURE / "ok.m3u8").read_text(
                encoding="utf-8"
            )
            thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 5)
            self.addCleanup(self.server.shutdown)

        def command(
            cfg: object, url: Path, folder: Path, name: str, tmp: Path
        ) -> list[str]:
            mode = "empty" if empty_first and folder.name == "a000" else "normal"
            return [sys.executable, "-B", str(fixture.MOCK), mode, str(fixture.FIXTURE)]

        cfg = {
            "paths": {"media_root": str(self.media)},
            "supervisor": {
                "streamlink_pythonpath": str(fixture.SL),
                "restart_max": int(empty_first),
                "restart_base_s": 0,
                "max_runtime_s": 30,
            },
        }
        with patch("recorder.backend.build_nm3u8dl_cmd", new=command):
            source = fixture.Source(self.server.base)
            return cli.record(cfg, "vod", "18302", client=source)["verify"]

    @slow_integration("multi-attempt VOD subprocess + ffmpeg decode")
    def test_clean_retry_does_not_erase_empty_first_attempt(self) -> None:
        report = self._vod(empty_first=True)
        self.assertEqual(
            [a["reason"] for a in report["attempts"]], ["NO_PRODUCT", "END"]
        )
        self.assertEqual([c["attempt"] for c in report["candidates"]], [1])
        candidate = report["candidates"][0]
        self.assertEqual(candidate["decode"], "PASS")
        self.assertTrue(candidate["evidence"]["boundary"])
        self.assertEqual(
            _digest(Path(candidate["product"])), _digest(fixture.FIXTURE / "ok.ts")
        )
        self.assertIn("RESTARTED", report["reasons"])
        self.assertNotIn("product", report)
        self._assert_state(report["run_id"], "PARTIAL", 2)
        fresh = self._vod()
        self.assertEqual(fresh["status"], "VERIFIED")
        self.assertNotEqual(fresh["run_id"], report["run_id"])

    @slow_integration("4 VOD subprocess + ffmpeg decode cycles")
    def test_same_length_bit_rot_forces_new_vod_and_retires_old_run(self) -> None:
        original = self._vod()
        self.assertEqual(original["status"], "VERIFIED")
        reused = self._vod()
        self.assertEqual(reused["status"], "ALREADY_COMPLETE")
        self.assertEqual(reused["reused_run"], original["run_id"])
        archive = Path(original["product"])
        expected = _digest(fixture.FIXTURE / "ok.ts")
        self.assertEqual(_digest(archive), expected)
        damaged = _flip_one_bit(archive)
        self.assertNotEqual(damaged, expected)
        self.assertEqual(archive.stat().st_size, original["product_bytes"])
        replacement = self._vod()
        self.assertEqual(replacement["status"], "VERIFIED")
        self.assertEqual(replacement["plan_sha256"], original["plan_sha256"])
        self.assertNotEqual(replacement["product"], original["product"])
        self.assertEqual(_digest(archive), damaged)
        self.assertEqual(_digest(Path(original["raw_product"])), expected)
        self.assertEqual(_digest(Path(replacement["product"])), expected)
        self._assert_state(original["run_id"], "LOST", 1)
        self._assert_state(replacement["run_id"], "VERIFIED", 0)
        self.assertEqual(self._vod()["reused_run"], replacement["run_id"])

    @slow_integration("spawns crash-after-link child subprocesses")
    def test_hard_exit_after_link_rechecks_bytes_before_recovery(self) -> None:
        base = self.media
        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt):
                self.media = base / ("damaged" if corrupt else "intact")
                child = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "test_incident_guards",
                        "--crash-after-link",
                        str(self.media),
                    ],
                    cwd=ROOT / "tests",
                    env={**os.environ, "PYTHONPATH": str(ROOT)},
                    timeout=45,
                    check=False,  # Require the specific hard exit at publication.
                )
                self.assertEqual(child.returncode, 73)
                ledger = Ledger(self.media)
                with ledger.connection() as db:
                    ((rid, state),) = db.execute("SELECT run_id, state FROM runs")
                self.assertEqual(state, "PUBLISHING")
                work, final = ledger.paths(rid)
                stage = work / "publish.part"
                self.assertTrue(stage.samefile(final))
                raw = work / "a000" / "capture.ts"
                good = _digest(fixture.FIXTURE / "ok.ts")
                self.assertEqual(_digest(final), good)
                expected = _flip_one_bit(final) if corrupt else good
                status, code = ("LOST", 1) if corrupt else ("VERIFIED", 0)
                for full in (False, True):
                    result = Ledger(self.media).reconcile(full=full)
                    self.assertEqual(result["faults"], [])
                    self.assertEqual(result["states"], {status: 1})
                    self._assert_state(rid, status, code)
                    self.assertFalse(stage.exists())
                    self.assertEqual(_digest(raw), good)
                    self.assertEqual(_digest(final), expected)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--crash-after-link":
        _crash_after_link(Path(sys.argv[2]))
    else:
        unittest.main()
