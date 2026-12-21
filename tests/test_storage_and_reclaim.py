"""Batch 4 offline tests for 4A (F-04, F-07, H-08①, F-13/U-08, W-02, W-12, W-13)."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from recorder import cli
from recorder.credential import CredentialError, CredentialErrorKind, setup_auth_state, validate_auth_pair
from recorder.doctor import nearest_existing_dir, run_doctor
from recorder.ledger import Ledger, LedgerReader
from recorder.retry import RetryPolicy
from recorder.source import SourceClient, SourceConfig
from recorder.storage import inspect_storage, reclaim_runs


def _load_probe_module():
    root = Path(__file__).resolve().parents[1]
    path = root / "scripts" / "live_window_probe.py"
    spec = importlib.util.spec_from_file_location("batch4_live_window_probe", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class F04ProbeLedgerDetailTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.mod = _load_probe_module()
        self.mod.EVID = str(self.root / "evid.jsonl")
        self.mod.STATE = str(self.root / "state.json")

    def test_ledger_status_detail_distinguishes_empty_ok_unreadable(self):
        missing = self.root / "missing.sqlite"
        kind, data, err = self.mod.ledger_status_detail(str(missing))
        self.assertEqual((kind, data, err), ("empty", {}, ""))

        # Valid empty runs table -> ok
        valid_empty = self.root / "media"
        Ledger(valid_empty)
        db_ok = valid_empty / ".natslive" / "recorder.sqlite"
        kind2, data2, err2 = self.mod.ledger_status_detail(str(db_ok))
        self.assertEqual((kind2, data2, err2), ("ok", {}, ""))

        # Corrupt DB -> unreadable
        corrupt = self.root / "corrupt.sqlite"
        corrupt.write_bytes(b"not sqlite")
        kind3, data3, err3 = self.mod.ledger_status_detail(str(corrupt))
        self.assertEqual(kind3, "unreadable")
        self.assertEqual(data3, {})
        self.assertTrue(err3)

    def test_probe_reports_ledger_unreadable_instead_of_false_new_window(self):
        corrupt = self.root / "corrupt.sqlite"
        corrupt.write_bytes(b"not sqlite")
        self.mod.gql = lambda op, idt, q: {
            "data": {
                "onAirEpisodes": {"edges": [{"node": {"id": "RXBpc29kZS0xODMwMQ==", "title": "ep", "startedAt": "2026-12-21T10:00:00+09:00", "liveStreamings": []}}]},
                "scheduledEpisodes": {"edges": []},
            }
        }
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = self.mod.probe_or_record(object(), "tok", db_path=str(corrupt))
        self.assertEqual(rc, 1)
        self.assertIn("LEDGER_UNREADABLE", buf.getvalue())

    def test_probe_keeps_ledger_status_mock_seam(self):
        with patch.object(self.mod, "ledger_status", return_value={18301: {"active": True}}) as mocked:
            kind, data, err = self.mod.ledger_status_detail("ignored.sqlite")
        mocked.assert_called_once_with("ignored.sqlite")
        self.assertEqual(kind, "ok")
        self.assertIn(18301, data)


class F07ReconcileOrphanReceiptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_orphan_reuse_invalidated_returns_exit_code_1(self):
        media = self.root / "media"
        ledger = Ledger(media)
        rid = "a" * 32
        report = {"status": "LOST", "reasons": ["REUSED_ARCHIVE_LOST"], "reused_run": "b" * 32}
        with ledger.connection() as db:
            db.execute(
                "INSERT INTO runs(run_id,target,mode,request,started,state,report,changed,dirty) VALUES(?,?,?,?,?,?,?,?,?)",
                (rid, "live:1", "vod", json.dumps({"episode": "1", "mode": "vod", "camera": "main", "quality": "best"}),
                 "2026-12-21T00:00:00Z", "LOST", json.dumps(report), "2026-12-21T00:00:00Z", 0),
            )
        cfg_path = self.root / "config.toml"
        cfg_path.write_text(f'[paths]\nmedia_root = "{media.as_posix()}"\n', encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--config", str(cfg_path), "reconcile"])
        self.assertEqual(rc, 1, out.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(data["states"].get("REUSE_INVALIDATED"), 1)
        self.assertEqual(data["states"].get("LOST", 0), 0)


class H08AuthReplayTransientTests(unittest.TestCase):
    def test_401_then_transient_503_then_200_refreshes_once_only(self):
        class Tokens:
            def __init__(self):
                self.forced = 0

            def get_valid_id_token(self):
                return "tok-old"

            def force_refresh(self, stale_token=None):
                self.forced += 1
                return "tok-new"

        tokens = Tokens()
        calls = []

        def get_transport(url, headers):
            calls.append(headers.get("X-Authorization"))
            if len(calls) == 1:
                return 401, {}, {}
            if len(calls) == 2:
                return 503, {}, {}
            return 200, {"episode": {"id": 18286, "live_streamings": [{"name": "main", "streaming_url": "https://fixture.invalid/live"}]}}, {}

        policy = RetryPolicy(max_attempts=3, base_s=0.0, factor=1, cap_s=0.0)
        client = SourceClient(
            SourceConfig("https://fixture.invalid/graphql", "https://fixture.invalid"),
            tokens=tokens,
            transport=lambda *_: (500, {}, {}),
            get_transport=get_transport,
            retry_policy=policy,
        )
        stream = client.resolve_live(18286)
        self.assertEqual(stream.url, "https://fixture.invalid/live")
        self.assertEqual(tokens.forced, 1)
        self.assertEqual(calls, ["Bearer tok-old", "Bearer tok-new", "Bearer tok-new"])


class F13StorageReclaimTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.media = self.root / "media"
        self.ledger = Ledger(self.media)

    def _seed_run(self, rid: str, state: str, *, with_verified: bool = False):
        import hashlib
        req = {"episode": "100", "mode": "live", "camera": "main", "quality": "best"}
        work = self.media / "runs" / rid
        a0 = work / "a000"
        a0.mkdir(parents=True, exist_ok=True)
        (a0 / "capture.ts").write_bytes(b"0" * 4096)
        (work / "verify.json").write_text("{}", encoding="utf-8")
        report: dict = {}
        if with_verified:
            vdir = self.media / "verified"
            vdir.mkdir(parents=True, exist_ok=True)
            vdata = b"1" * 4096
            vfile = vdir / f"{rid}.ts"
            vfile.write_bytes(vdata)
            report = {
                "status": "VERIFIED",
                "product": str(vfile),
                "product_bytes": len(vdata),
                "product_sha256": hashlib.sha256(vdata).hexdigest(),
            }
        with self.ledger.connection() as db:
            db.execute(
                "INSERT INTO runs(run_id,target,mode,request,started,state,report,changed,dirty) VALUES(?,?,?,?,?,?,?,?,?)",
                (rid, f"live:{rid[:4]}", "live", json.dumps(req), "2026-12-21T00:00:00Z", state, json.dumps(report), "2026-12-21T00:00:00Z", 0),
            )

    def test_inspect_and_reclaim_protects_active_and_evidence(self):
        rid_ver = "1" * 32
        rid_run = "2" * 32
        rid_fail = "3" * 32
        self._seed_run(rid_ver, "VERIFIED", with_verified=True)
        self._seed_run(rid_run, "RUNNING", with_verified=False)
        self._seed_run(rid_fail, "FATAL", with_verified=False)

        info = inspect_storage(self.media)
        self.assertEqual(info["ledger_status"], "ok")
        cand_ids = {c["run_id"] for c in info["candidates"]}
        self.assertIn(rid_ver, cand_ids)
        self.assertIn(rid_fail, cand_ids)
        self.assertNotIn(rid_run, cand_ids)

        # Dry-run deletes nothing
        dry = reclaim_runs(self.media, [rid_ver, rid_run], confirm=False)
        self.assertTrue(dry["dry_run"])
        self.assertIn(rid_ver, dry["planned_ids"])
        self.assertIn(rid_run, dry["skipped"])
        self.assertTrue((self.media / "runs" / rid_ver / "a000").is_dir())

        # Confirmed reclaim uses trash_fn, deletes only a000, preserves verify.json & verified/<rid>.ts
        trashed = []

        def fake_trash(p: Path) -> None:
            trashed.append(p)
            import shutil
            shutil.rmtree(p)

        res = reclaim_runs(self.media, [rid_ver, rid_run], confirm=True, trash_fn=fake_trash)
        self.assertEqual(res["reclaimed_ids"], [rid_ver])
        self.assertIn(rid_run, res["skipped"])
        self.assertFalse((self.media / "runs" / rid_ver / "a000").exists())
        self.assertTrue((self.media / "runs" / rid_ver / "verify.json").is_file())
        self.assertTrue((self.media / "verified" / f"{rid_ver}.ts").is_file())
        self.assertTrue((self.media / "runs" / rid_run / "a000").is_dir())

    def test_reclaim_never_falls_back_to_permanent_delete_on_trash_failure(self):
        rid_fail = "4" * 32
        self._seed_run(rid_fail, "FATAL", with_verified=False)
        with patch("recorder.storage._move_to_trash", side_effect=OSError("recycle bin unavailable")):
            res = reclaim_runs(self.media, [rid_fail], confirm=True)
        self.assertEqual(res["reclaimed_ids"], [])
        self.assertIn(rid_fail, res["skipped"])
        self.assertTrue((self.media / "runs" / rid_fail / "a000").is_dir())


class BacklogW02W12W13Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_w02_ledger_reader_permission_error_is_unreadable(self):
        reader = LedgerReader(self.root)
        with patch("recorder.ledger.os.stat", side_effect=PermissionError("denied")):
            snap = reader.snapshot()
        self.assertEqual(snap["status"], "unreadable")
        self.assertEqual(snap["error"], "PermissionError")

    def test_w13_real_token_containing_example_substring_is_allowed(self):
        rt, ak = validate_auth_pair("AMf-vB-myexampletokenvalue12345", "AIzaSyPublicKey12345")
        self.assertEqual(rt, "AMf-vB-myexampletokenvalue12345")
        self.assertEqual(ak, "AIzaSyPublicKey12345")
        with self.assertRaises(CredentialError):
            validate_auth_pair("example", "AIzaSyPublicKey12345")

    def test_w12_clock_skew_permission_hardlink_missing_desktop_deps_and_bad_drive(self):
        # 1) CLOCK_SKEW failure does not overwrite existing valid auth_state
        auth = self.root / "auth_state.json"
        auth.write_text(json.dumps({"refresh_token": "RT_KEEP", "api_key": "AK_KEEP"}), encoding="utf-8")
        now = 1_700_000_000.0
        # Return token with iat far in future -> CLOCK_SKEW
        import base64
        hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
        body = base64.urlsafe_b64encode(json.dumps({"iat": int(now + 900), "exp": int(now + 4500)}).encode()).decode().rstrip("=")
        future_jwt = f"{hdr}.{body}.sig"
        with self.assertRaises(CredentialError) as ctx:
            setup_auth_state(
                auth, "https://securetoken.googleapis.com/v1/token",
                refresh_token="RT_NEW", api_key="AK_NEW",
                verify=True, transport=lambda _u, _f: (200, {"id_token": future_jwt}),
                clock=lambda: now,
            )
        self.assertEqual(ctx.exception.kind, CredentialErrorKind.CLOCK_SKEW)
        self.assertEqual(json.loads(auth.read_text(encoding="utf-8"))["refresh_token"], "RT_KEEP")

        # 2) nearest_existing_dir on unavailable drive
        self.assertIsNone(nearest_existing_dir(Path("Q:\\nonexistent_drive_xyz\\media")))

        # 3) PermissionError in hardlink probe & missing desktop_deps -> limited
        (self.root / "sl" / "streamlink").mkdir(parents=True)
        nm = self.root / "nm.exe"
        nm.write_bytes(b"x")
        cfg = {
            "paths": {"auth_state": str(auth), "media_root": str(self.root / "media")},
            "supervisor": {"streamlink_pythonpath": str(self.root / "sl"), "n_m3u8dl_exe": str(nm)},
        }
        with patch("recorder.doctor._which", return_value=True), \
             patch("recorder.doctor._probe_exe", return_value=(True, "ok")), \
             patch("recorder.doctor._probe_streamlink", return_value=(True, "ok")), \
             patch("recorder.doctor.Path.write_bytes", side_effect=PermissionError("ro")):
            res = run_doctor(cfg, deep=True)
        checks = {c["name"]: c for c in res["checks"]}
        self.assertEqual(checks["media_write_hardlink"]["status"], "FAIL")

        with patch("recorder.doctor._which", return_value=True), \
             patch("recorder.doctor.importlib.util.find_spec", return_value=None):
            res2 = run_doctor(cfg, deep=False, check_desktop=True)
        self.assertEqual(res2["summary"], "limited")
        checks2 = {c["name"]: c for c in res2["checks"]}
        self.assertEqual(checks2["desktop_deps"]["status"], "WARN")


if __name__ == "__main__":
    unittest.main()
