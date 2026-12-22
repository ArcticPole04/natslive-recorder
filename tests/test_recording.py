"""Acceptance gates for production dispatch; only loopback, synthetic credentials, scratch media."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from tests._tiers import slow_integration

from recorder import cli
from recorder.credential import TokenManager, TokenState
from recorder.evidence import live_evidence, technical
from recorder.ledger import Ledger, Busy
from recorder.retry import RetryError
from recorder.source import StreamDescriptor
from recorder.util import sha256_file, StorageError


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "sl863"
FIXTURE_T = ROOT / "tests" / "fixtures" / "t"
TOOLS = Path((os.environ.get("NATSLIVE_TEST_TOOLS") or os.environ.get("P1_TEST_TOOLS") or ROOT / "tools"))
SL = TOOLS / "streamlink-8.6.3"
NM = TOOLS / "nm3u8dl-0.6.0" / "N_m3u8DL-RE.exe"
MOCK = Path(__file__).with_name("fixture_engine.py")
START = "2026-12-09T08:00:00+00:00"
FINISH = "2026-12-09T08:00:06+00:00"


class Source:
    def __init__(self, base, bounds=(None, None)):
        self.base = base
        self.bounds = bounds

    def resolve_live(self, episode, camera):
        return StreamDescriptor(self.base + "/live.m3u8", "live", "番組", str(episode), camera,
                                started_at=self.bounds[0], ended_at=self.bounds[1])

    def resolve_archive(self, episode, camera):
        return StreamDescriptor(self.base + "/vod.m3u8", "vod", "番組", episode, camera)

    def list_on_air(self):
        return [{"episode_id": "18286"}, {"episode_id": "18287"}]


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_data(self, data, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        data = {"data": {"onAirEpisodes": {"edges": [{"node": {"id": "RXBpc29kZS0xODI4Ng==",
                "liveStreamings": [{"streamingType": "main", "streamingUrl": self.server.base + "/live.m3u8"}]}}]}}}
        self.send_data(json.dumps(data).encode(), "application/json")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/live_episodes/"):
            data = {"episode": {"id": 18286, "title": "fixture", "live_streamings": [
                    {"streaming_type": "main", "streaming_url": self.server.base + "/live.m3u8"}]}}
            self.send_data(json.dumps(data).encode(), "application/json")
        elif path in {"/live.m3u8", "/vod.m3u8"}:
            self.send_data(self.server.manifest.encode(), "application/vnd.apple.mpegurl")
        elif path in ("/s0.ts", "/s1.ts", "/s2.ts"):
            self.send_data((FIXTURE / path[1:]).read_bytes(), "video/mp2t")
        else:
            self.send_error(404)


class RecordingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (SL / "streamlink").is_dir():
            raise RuntimeError("Missing provisioned Streamlink: configure P1_TEST_TOOLS")
        if not all(shutil.which(x) for x in ("ffmpeg", "ffprobe")):
            raise RuntimeError("Missing ffmpeg/ffprobe")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        cls.server.base = "http://127.0.0.1:%d" % cls.server.server_port
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        root = ROOT / ".scratch"
        root.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.media = self.d / "media"
        self.source = Source(self.server.base)
        self.server.manifest = (FIXTURE / "ok.m3u8").read_text().replace(
            "#EXTINF:2.0,\ns0.ts", "#EXT-X-PROGRAM-DATE-TIME:" + START + "\n#EXTINF:2.0,\ns0.ts")
        self.cfg = {"paths": {"media_root": str(self.media)}, "supervisor": {
            "streamlink_pythonpath": str(SL), "n_m3u8dl_exe": str(NM),
            "max_runtime_s": 30, "startup_timeout_s": 10, "stall_timeout_s": 10,
            "restart_base_s": 0.01, "restart_max": 0}}
        env = patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*", "PYTHONDONTWRITEBYTECODE": "1"})
        env.start()
        self.addCleanup(env.stop)

    def record(self, mode="live", episode="18286", **kwargs):
        return cli.record(self.cfg, mode, episode, client=self.source, **kwargs)

    def mock_vod(self, behavior="normal"):
        def command(cfg, url, folder, name, tmp):
            return [sys.executable, "-B", str(MOCK), behavior, str(FIXTURE)]
        return patch("recorder.backend.build_nm3u8dl_cmd", command)

    @slow_integration("real Streamlink + ffmpeg live capture")
    def test_real_streamlink_late_start_is_unknown_and_never_reuses_old_files(self):
        old = self.media / "直播" / "番組"
        old.mkdir(parents=True)
        (old / "attempt_001.ts").write_bytes(b"old 740s")
        (old / "attempt_000.ts").write_bytes(b"old 902s")
        first, second = self.record(), self.record()
        self.assertNotEqual(first["verify"]["run_id"], second["verify"]["run_id"])
        for result in (first, second):
            report = result["verify"]
            self.assertEqual((report["status"], report["exit_code"]), ("UNKNOWN", 2), report)
            self.assertEqual(report["decode"], "PASS")
            self.assertEqual(report["evidence"]["committed"], 3)
            self.assertEqual(report["product_sha256"], sha256_file(FIXTURE / "ok.ts"))
            self.assertEqual(report["evidence"]["gaps"], [])
            self.assertIn(report["run_id"], report["product"])
        self.assertEqual((old / "attempt_000.ts").read_bytes(), b"old 902s")
        self.assertEqual((old / "attempt_001.ts").read_bytes(), b"old 740s")
        self.assertFalse((self.media / "verified").exists())

    @slow_integration("real Streamlink + ffmpeg live capture")
    def test_real_streamlink_authoritative_boundaries_and_artifact(self):
        self.source.bounds = (START, FINISH)
        r = self.record()["verify"]
        self.assertEqual((r["status"], r["exit_code"]), ("VERIFIED", 0), r)
        self.assertEqual(sha256_file(r["product"]), sha256_file(FIXTURE / "ok.ts"))
        self.assertFalse(os.path.samefile(r["product"], r["raw_product"]))
        self.source.bounds = ("2026-12-09T07:59:00+00:00", FINISH)
        bad = self.record()["verify"]
        self.assertEqual(bad["status"], "PARTIAL")
        self.assertEqual(bad["evidence"]["gaps"][0]["kind"], "LATE_START")
        coverage = Path(bad["product"]).with_name("coverage.json")
        self.assertEqual(json.loads(coverage.read_text())["gaps"], bad["evidence"]["gaps"])
        self.assertEqual(sha256_file(r["product"]), sha256_file(FIXTURE / "ok.ts"))

    @slow_integration("real Streamlink + ffmpeg live capture")
    def test_live_source_event_persists_playlist_target_duration(self):
        r = self.record()["verify"]
        folder = self.media / "runs" / r["run_id"] / "a000"
        source = next(json.loads(line) for line in (folder / "events.jsonl").read_text().splitlines()
                      if json.loads(line)["event"] == "SOURCE")
        self.assertEqual(source["target_duration_s"], 2.0)
        self.assertEqual(r["evidence"]["target_duration_s"], 2.0)
        self.assertEqual(r["evidence"]["target_duration_source"], "playlist")
        self.assertEqual(r["a1_gates"][0]["legacy_tolerance_s"], 4.0)

    @slow_integration("real Streamlink + ffmpeg live capture")
    def test_live_declared_gap_vetoes_otherwise_complete_capture(self):
        self.server.manifest = self.server.manifest.replace("s1.ts", "#EXT-X-GAP\ns1.ts")
        self.source.bounds = (START, FINISH)
        report = self.record()["verify"]
        self.assertEqual(report["status"], "PARTIAL", report)
        self.assertEqual(report["decode"], "PASS")
        self.assertIn({"kind": "DECLARED_GAP"}, report["evidence"]["gaps"])
        self.assertFalse((self.media / "verified").exists())

    @slow_integration("VOD fixture subprocess + ffmpeg decode")
    def test_export_marks_verify_canonical_and_manifest_index_aliases(self):
        with self.mock_vod():
            report = self.record("vod")["verify"]
        work = self.media / "runs" / report["run_id"]
        verify = json.loads((work / "verify.json").read_text(encoding="utf-8"))
        manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
        index = json.loads((work / "index.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(verify["canonical"], "verify.json")
        self.assertEqual(verify["schema_version"], 1)
        self.assertNotIn("alias_of", verify)
        self.assertEqual(manifest["canonical"], "verify.json")
        self.assertEqual(manifest["alias_of"], "verify.json")
        self.assertEqual(index["canonical"], "verify.json")
        self.assertEqual(index["alias_of"], "verify.json")

    @slow_integration("real Streamlink + ffmpeg live capture")
    def test_live_bounds_failure_is_recorded_not_silent(self):
        calls = []

        def boom(episode):
            calls.append(episode)
            raise RuntimeError("bounds failed https://api.natslive.jp/x?token=SECRET")

        self.source.live_bounds = boom
        report = self.record()["verify"]
        self.assertNotEqual(report["status"], "VERIFIED")
        self.assertEqual(calls, [18286, 18286])  # one short retry
        self.assertEqual(report["bounds_error"]["type"], "RuntimeError")
        self.assertIn("bounds failed", report["bounds_error"]["message"])
        self.assertNotIn("SECRET", json.dumps(report, ensure_ascii=False))
        self.assertTrue(report["bounds_error"]["location"].startswith("test_recording.py:"))
        self.assertEqual(report["attempts"][-1]["bounds_error"], report["bounds_error"])
        verify_file = self.media / "runs" / report["run_id"] / "verify.json"
        self.assertTrue(verify_file.is_file())
        self.assertNotIn(b"SECRET", verify_file.read_bytes())

    @slow_integration("spawns 3 CLI subprocesses with real Streamlink + ffmpeg")
    def test_cli_and_monitor_share_contract(self):
        auth = self.d / "dummy.json"
        auth.write_text(json.dumps(dict(id_token="fixture", refresh_token="fixture", api_key="fixture",
                                        id_token_exp=time.time() + 3000)))
        config = self.d / "test.toml"
        config.write_text(
            '[paths]\nmedia_root = ' + json.dumps(str(self.media)) + '\nauth_state = ' + json.dumps(str(auth))
            + '\n[source]\ngraphql_url = "' + self.server.base + '/graphql"\nrest_base = "' + self.server.base
            + '"\n[supervisor]\nstreamlink_pythonpath = ' + json.dumps(str(SL)) + '\nrestart_max=0\n',
            encoding="utf-8")
        for entry in ("record-live", "monitor-once"):
            cp = subprocess.run([sys.executable, "-B", "-m", "recorder.cli", "--config", str(config), entry,
                                 "--episode-id", "18286", "--max-runtime", "20"], cwd=ROOT,
                                capture_output=True, timeout=40, env=dict(os.environ, PYTHONUTF8="1"))
            self.assertEqual(cp.returncode, 2, cp.stderr)
            result = json.loads(cp.stdout)
            r = result["verify"] if entry == "record-live" else result["results"][0]
            self.assertEqual((r["decode"], r["status"]), ("PASS", "UNKNOWN"))
            self.assertNotIn(b"http://", cp.stdout)
            self.assertNotIn(b"fixture", cp.stdout)
        wrapper = ROOT / "scripts" / "live_window_probe.py"
        cp = subprocess.run([sys.executable, "-B", str(wrapper), "--record", "--config", str(config),
                             "--episode-id", "18286"], cwd=ROOT, capture_output=True, timeout=15)
        self.assertEqual(cp.returncode, 2, cp.stderr)
        self.assertEqual(json.loads(cp.stdout)["results"][0]["status"], "ALREADY_MONITORED")
        self.assertEqual(Ledger(self.media).reconcile()["states"], {"UNKNOWN": 2})

    @slow_integration("10 sequential VOD subprocess + ffmpeg decode cycles")
    def test_vod_plan_binding_order_reuse_and_tamper(self):
        with self.mock_vod():
            good = self.record("vod")["verify"]
            self.assertEqual(good["status"], "VERIFIED", good)
            again = self.record("vod")["verify"]
            self.assertEqual(again["status"], "ALREADY_COMPLETE")
            self.assertEqual(again["reused_run"], good["run_id"])
            alt = self.record("vod", preferred="sub")["verify"]
            self.assertNotEqual(alt["run_id"], good["run_id"])
            self.assertEqual(alt["status"], "VERIFIED")
            Path(good["product"]).write_bytes(b"tampered")
            replaced = self.record("vod")["verify"]
            self.assertEqual(replaced["status"], "VERIFIED")
            self.assertNotEqual(replaced["product"], good["product"])
            self.assertEqual(Path(good["product"]).read_bytes(), b"tampered")
            self.assertEqual(Ledger(self.media).reconcile()["states"]["LOST"], 1)
            self.server.manifest = self.server.manifest.replace("s1.ts", "s1.ts?choice=other")
            changed = self.record("vod")["verify"]
            self.assertEqual(changed["status"], "VERIFIED")
            self.assertNotEqual(changed["plan_sha256"], replaced["plan_sha256"])
        for behavior in ("reordered", "short", "nonzero", "missing_meta", "wrong_bytes"):
            with self.subTest(behavior=behavior), self.mock_vod(behavior):
                bad = self.record("vod", "other-" + behavior)["verify"]
                self.assertEqual((bad["status"], bad["exit_code"]), ("PARTIAL", 2), bad)
                self.assertNotIn("verified", Path(bad["product"]).parts)

    @slow_integration("real Streamlink + ffmpeg live capture")
    def test_wrong_camera_and_quality_never_fall_back(self):
        self.source.resolve_live = lambda episode, camera: StreamDescriptor(
            self.server.base + "/live.m3u8", "live", "demo", str(episode), "alternate")
        r = self.record()["verify"]
        self.assertEqual(r["status"], "FATAL")
        self.assertIn("SOURCE_TARGET_MISMATCH", r["reasons"])
        self.source = Source(self.server.base, (START, FINISH))
        r = self.record(quality="1080p")["verify"]
        self.assertIn("QUALITY_MISMATCH", r["reasons"])
        self.assertFalse((self.media / "verified").exists())

    def test_probe_no_timestamp_samples_is_not_a_pass(self):
        stream = json.dumps({"streams": [{"index": 0, "codec_type": "video"},
                                         {"index": 1, "codec_type": "audio"}], "format": {"duration": 6}})
        good = subprocess.CompletedProcess([], 0, stream.encode(), b"")
        for code, expected in ((0, "DTS_NO_SAMPLES"), (1, "DTS_UNREADABLE")):
            with patch("recorder.evidence.subprocess.run", side_effect=[
                    good, subprocess.CompletedProcess([], code, None, b"")]):
                self.assertEqual(technical(FIXTURE / "ok.ts")["failure"], expected)

    def test_corrupt_buffer_and_sequence_gap_are_localized(self):
        source = (FIXTURE / "s0.ts").read_bytes()
        (self.d / "capture.ts").write_bytes(source)
        events = [{"event": "OBSERVED", "seq": 10, "epoch": 0, "duration": 2, "pdt": START},
                  {"event": "OBSERVED", "seq": 12, "epoch": 0, "duration": 2, "pdt": FINISH},
                  {"event": "BUFFERED", "seq": 10, "size": len(source), "sha256": "0" * 64},
                  {"event": "ENDLIST", "last": 12}]
        (self.d / "events.jsonl").write_text("\n".join(map(json.dumps, events)))
        proof = live_evidence(self.d, (START, FINISH))
        self.assertEqual(proof["committed"], 0)
        self.assertIn("FILE_BYTES_DISAGREE", proof["issues"])
        self.assertTrue(any(row.get("first") == row.get("last") == 11 for row in proof["gaps"]))

    @slow_integration("multi-attempt VOD subprocess + ffmpeg decode")
    def test_zero_output_no_fallback_and_previous_attempt_retained(self):
        with self.mock_vod("empty"):
            r = self.record("vod")["verify"]
            self.assertEqual((r["status"], r["exit_code"]), ("FATAL", 1))
        self.cfg["supervisor"]["restart_max"] = 1
        with self.mock_vod("one_then_empty"):
            result = self.record("vod")
        r = result["verify"]
        self.assertEqual(r["status"], "PARTIAL")
        self.assertIn("RESTARTED", r["reasons"])
        self.assertEqual([x["attempt"] for x in r["candidates"]], [0])
        self.assertNotIn("product", r)
        self.assertEqual(len(r["attempts"]), 2)
        self.assertEqual(r["attempts"][1]["reason"], "NO_PRODUCT")
        self.assertTrue(Path(r["candidates"][0]["product"]).is_file())
        self.assertFalse((self.media / "verified").exists())

    @slow_integration("real wall-clock startup/stall/runtime timeout waits")
    def test_startup_stall_and_global_runtime_are_separate_limits(self):
        for scenario, key, reason in [("stop", "startup_timeout_s", "STARTUP_TIMEOUT"),
                                      ("stalled", "stall_timeout_s", "STALLED"),
                                      ("stop", "max_runtime_s", "RUNTIME_LIMIT")]:
            with self.subTest(scenario=scenario, key=key), self.mock_vod(scenario):
                cfg = self.cfg["supervisor"]
                cfg.update(startup_timeout_s=10, stall_timeout_s=10, max_runtime_s=20)
                cfg[key] = 0.9 if key != "startup_timeout_s" else 3
                t0 = time.monotonic()
                r = self.record("vod")
                self.assertEqual(r["supervisor"]["reason"], reason, r)
                self.assertLess(time.monotonic()-t0, 12)
                self.assertNotEqual(r["verify"]["status"], "VERIFIED")

    def test_http_permanent_error_is_not_retried_by_supervisor(self):
        self.cfg["supervisor"]["restart_max"] = 5
        with patch.object(self.source, "resolve_live", side_effect=RetryError("NOT_RETRYABLE", 1, 404)) as resolver:
            r = self.record()
            self.assertEqual(resolver.call_count, 1)
            self.assertEqual(r["supervisor"]["reason"], "NOT_RETRYABLE")

    def test_actual_process_lock_capacity_and_release(self):
        request = cli._request("live", 18286, "main", "best")
        other = cli._request("live", 18287, "main", "best")
        db = Ledger(self.media)
        with db.lease(request, 1):
            result = subprocess.run([sys.executable, "-B", "-c",
                "import sys,json;from recorder.ledger import Ledger,Busy\n"
                "try:\n with Ledger(sys.argv[1]).lease(json.loads(sys.argv[2]),2): print('bad')\n"
                "except Busy as e: print(e)", str(self.media), json.dumps(request)], cwd=ROOT,
                capture_output=True, text=True, timeout=10)
            self.assertEqual(result.stdout.strip(), "TARGET_BUSY", result.stderr)
            with self.assertRaisesRegex(Busy, "CAPACITY_BUSY"), db.lease(other, 1):
                self.fail("capacity bypass")
            with db.lease(other, 2):
                self.assertEqual(db.reconcile()["states"]["RUNNING"], 2)
        self.assertEqual(db.reconcile()["states"]["INTERRUPTED"], 2)

    def test_real_owner_crash_reclaims_orphan_before_other_target_admission(self):
        req = cli._request("live", 18286, "main", "best")
        code = ("import sys,json,os; from recorder.ledger import Ledger\n"
                "with Ledger(sys.argv[1]).lease(json.loads(sys.argv[2]),1) as (rid,work):\n"
                " (work/'a000').mkdir(); (work/'a000'/'capture.ts').write_bytes(b'partial'); os._exit(19)")
        cp = subprocess.run([sys.executable, "-B", "-c", code, str(self.media), json.dumps(req)],
                            cwd=ROOT, timeout=10)
        self.assertEqual(cp.returncode, 19)
        db = Ledger(self.media)
        with db.lease(cli._request("live", 18287, "main", "best"), 1):
            self.assertEqual(db.reconcile()["states"]["INTERRUPTED"], 1)
        self.assertEqual(next(self.media.glob("runs/*/a000/capture.ts")).read_bytes(), b"partial")

    @slow_integration("3 real Streamlink + ffmpeg publication recovery cycles")
    def test_publication_intent_recovery_before_after_link_and_export(self):
        self.source.bounds = (START, FINISH)
        for phase in ("before", "after", "export"):
            old_link = os.link
            # Bind phase and old_link now: crash runs later, inside self.record(),
            # by which time the loop variable would already hold the last value.
            def crash(src, dst, phase=phase, old_link=old_link):
                if phase == "after":
                    old_link(src, dst)
                raise OSError("controlled publication interruption")
            fault = patch.object(Ledger, "export", side_effect=OSError("controlled export")) if phase == "export" \
                    else patch("recorder.ledger.os.link", side_effect=crash)
            with self.subTest(phase=phase), fault, self.assertRaises(OSError):
                self.record()
            db = Ledger(self.media)
            with db.connection() as conn:
                rid, state = conn.execute("SELECT run_id,state FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
            self.assertEqual(state, "VERIFIED" if phase == "export" else "PUBLISHING")
            state = db.reconcile()
            self.assertFalse(state["faults"])
            work, final = db.paths(rid)
            self.assertEqual(sha256_file(final), sha256_file(FIXTURE / "ok.ts"))
            index = work / "index.jsonl"
            index.write_text("torn")
            db.reconcile(full=True)
            db.reconcile(full=True)
            self.assertEqual(len(index.read_text().splitlines()), 1)
            self.assertEqual(json.loads(index.read_text())["status"], "VERIFIED")
            self.assertTrue((work / "a000" / "capture.ts").is_file())

    @slow_integration("real Streamlink + ffmpeg live capture")
    def test_publish_conflict_preserves_foreign_and_raw_bytes(self):
        self.source.bounds = (START, FINISH)
        with patch("recorder.ledger.os.link", side_effect=OSError("interruption")), self.assertRaises(OSError):
            self.record()
        db = Ledger(self.media)
        with db.connection() as conn:
            rid, = conn.execute("SELECT run_id FROM runs").fetchone()
        work, final = db.paths(rid)
        final.write_bytes(b"other")
        result = db.reconcile()
        self.assertEqual(result["states"]["LOST"], 1)
        self.assertEqual(final.read_bytes(), b"other")
        self.assertEqual(sha256_file(work / "a000" / "capture.ts"), sha256_file(FIXTURE / "ok.ts"))

    def test_credential_write_failure_releases_waiters_and_retries(self):
        manager = TokenManager(TokenState("example", "example"), self.d / "dummy.json",
                               "https://example.invalid/token", transport=lambda *_: (200, {"id_token": "fresh"}))
        with patch.object(manager, "_save_locked", side_effect=StorageError("DISK_FULL", "redacted")), \
                self.assertRaises(StorageError):
            manager.get_valid_id_token()
        self.assertFalse(manager._inflight)
        self.assertIsNone(manager.peek_token())
        self.assertEqual(manager.get_valid_id_token(), "fresh")

    @slow_integration("VOD fixture subprocess")
    def test_unknown_legacy_manifest_cannot_authorize_reuse(self):
        legacy = self.media / "回放" / "old"
        legacy.mkdir(parents=True)
        (legacy / "manifest.json").write_text(json.dumps({"status": "VERIFIED", "product": str(FIXTURE / "ok.ts")}))
        with self.mock_vod("empty"):
            result = self.record("vod")["verify"]
        self.assertEqual(result["status"], "FATAL")

    def test_offline_manual_verification_does_not_grant_archive_authority(self):
        from recorder.verify import verify_and_commit
        p = FIXTURE / "ok.ts"
        r = verify_and_commit("manual", p, FIXTURE / "ok.m3u8", self.d / "manual")
        self.assertEqual((r["status"], r["exit_code"]), ("UNKNOWN", 2))
        (self.d / "manual" / "index.jsonl").unlink()
        verify_and_commit("manual", p, FIXTURE / "ok.m3u8", self.d / "manual")
        self.assertEqual(len((self.d / "manual" / "index.jsonl").read_text().splitlines()), 1)

    def test_monitor_once_is_durable_per_target_after_failure(self):
        with patch.object(self.source, "resolve_live", side_effect=RetryError("NOT_RETRYABLE", 1, 404)) as resolve:
            def monitor(eid, camera="main"):
                return cli.monitor_once(self.cfg, [eid], preferred=camera, client=self.source)[0]["results"][0]
            first = monitor(18286)
            self.assertEqual(first["status"], "FATAL")
            retried = monitor(18286)
            self.assertEqual(retried["status"], "FATAL")
            self.assertNotEqual(retried["run_id"], first["run_id"])
            skipped = monitor(18286)
            self.assertEqual(skipped["previous_run"], retried["run_id"])
            self.assertEqual(skipped["status"], "ALREADY_MONITORED")
            self.assertEqual(skipped["previous_status"], "FATAL")
            self.assertTrue(skipped["previous_started"])
            self.assertTrue(skipped["previous_changed"])
            self.assertEqual(resolve.call_count, 2)
            self.assertEqual(monitor(18287)["status"], "FATAL")
            self.assertEqual(monitor(18286, "sub")["status"], "FATAL")
            self.assertEqual(self.record()["verify"]["status"], "FATAL")
            self.assertEqual(resolve.call_count, 5)

    @slow_integration("VOD loopback manifest planning")
    def test_no_vod_download_for_unbound_encrypted_or_sliding_input(self):
        expected = self.d / "supplied.m3u8"
        expected.write_text(self.server.manifest.replace("s1.ts", "other.ts"))
        ordinary = self.server.manifest
        with patch("recorder.supervisor.capture", side_effect=AssertionError("engine should not start")) as capture:
            r = self.record("vod", playlist=expected)["verify"]
            self.assertIn("PLAYLIST_MISMATCH", r["reasons"])
            self.server.manifest = ordinary.replace("#EXT-X-ENDLIST", "")
            r = self.record("vod")["verify"]
            self.assertIn("FINITE_MEDIA_PLAYLIST_REQUIRED", r["reasons"])
            self.server.manifest = ordinary.replace("#EXTINF:2.0,", '#EXT-X-KEY:METHOD=AES-128,URI="ignored"\n#EXTINF:2.0,')
            r = self.record("vod")["verify"]
            self.assertIn("UNSUPPORTED_ENCRYPTION", r["reasons"])
            self.assertEqual(capture.call_count, 0)

    @slow_integration("VOD fixture subprocess + ffmpeg decode")
    def test_transient_metadata_removed_and_logs_do_not_save_urls(self):
        sentinel = "fixture-sensitive-signed-query"
        self.server.manifest = self.server.manifest.replace("s1.ts", "s1.ts?choice=" + sentinel)
        with self.mock_vod():
            r = self.record("vod")
        self.assertEqual(r["verify"]["status"], "VERIFIED")
        work = Path(r["supervisor"]["work_dir"])
        self.assertTrue((work / "a000" / "receipts.json").is_file())
        self.assertFalse((work / "a000" / "frozen.m3u8").exists())
        for path in work.rglob("*"):
            if path.is_file() and path.suffix != ".ts":
                self.assertNotIn(sentinel.encode(), path.read_bytes(), path)
        self.assertNotIn(sentinel.encode(), Ledger(self.media).db.read_bytes())

    @slow_integration("2 real Streamlink + ffmpeg live captures")
    def test_unwritable_pending_publication_does_not_block_other_show(self):
        self.cfg["supervisor"]["max_concurrent"] = 1
        self.source.bounds = (START, FINISH)
        with patch("recorder.ledger.os.link", side_effect=PermissionError("fixture")):
            with self.assertRaises(PermissionError):
                self.record()
            self.source.bounds = (None, None)
            result = self.record(episode="18287")
            self.assertEqual(result["verify"]["status"], "UNKNOWN")
            self.assertTrue(Ledger(self.media).reconcile()["faults"])
        recovered = Ledger(self.media).reconcile()
        self.assertEqual(recovered["states"], {"UNKNOWN": 1, "VERIFIED": 1})

    @slow_integration("2 concurrent real Streamlink + ffmpeg live captures")
    def test_two_different_live_targets_use_independent_engines(self):
        results, code = cli.monitor_once(self.cfg, [18286, 18287], client=self.source)
        self.assertEqual(code, 2, results)
        reports = results["results"]
        self.assertEqual(len({r["run_id"] for r in reports}), 2)
        self.assertEqual(len({r["product"] for r in reports}), 2)
        self.assertTrue(all(r["evidence"]["committed"] == 3 for r in reports))
        self.assertEqual({r["status"] for r in reports}, {"UNKNOWN"})

    def test_load_actual_retained_fixture_layout_missing_segment_is_not_a_receipt(self):
        from recorder.evidence import vod_evidence
        tmp = self.d / "tmp" / "capture"
        shutil.copytree(FIXTURE_T, tmp)
        source = json.loads((tmp / "meta_selected.json").read_text(encoding="utf-8-sig"))[0]
        segments = source["Playlist"]["MediaParts"][0]["MediaSegments"]
        plan = {"height": None, "rows": [{"duration": seg["Duration"], "seq": seg["Index"],
                 "exact": hashlib.sha256(seg["Url"].encode()).hexdigest()} for seg in segments]}
        evidence = vod_evidence(self.d, plan)
        self.assertFalse(evidence["boundary"])
        self.assertIn("DISK_SEQUENCE_MISMATCH", evidence["issues"])
