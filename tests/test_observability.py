"""Duty-engineer diagnostics: redaction, stages, alert details, worker exit codes, probe errors."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import uuid
from pathlib import Path

from tests._tiers import slow_integration

from recorder import backend
from recorder.evidence import verdict
from recorder.supervisor import Supervisor, SupervisorConfig
from recorder.util import error_record, redact_error


class RedactionTests(unittest.TestCase):
    def test_error_message_redacts_urls_queries_and_tokens(self):
        msg = ("GET https://api.natslive.jp/api/graphql?token=SECRET123&sig=ABC failed; "
               "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345; "
               "Cookie: session=COOKIESECRET; refresh_token=REFRESHSECRET12345")
        out = redact_error(msg)
        for secret in ("SECRET123", "&sig=ABC", "abcdefghijklmnopqrstuvwxyz012345", "COOKIESECRET", "REFRESHSECRET12345"):
            self.assertNotIn(secret, out)
        self.assertIn("api.natslive.jp", out)
        self.assertIn("Authorization", out)

    def test_relative_media_path_is_redacted(self):
        msg = ("HTTPSConnectionPool(host='fixture.invalid', port=443): Max retries exceeded "
               "with url: /natslive/00000000-0000-4000-8000-000000000000/primary.m3u8?token=SECRET "
               "(Caused by SSLError)")
        out = redact_error(msg)
        self.assertNotIn("/natslive/", out)
        self.assertNotIn("00000000-0000-4000-8000-000000000000", out)
        self.assertNotIn("primary.m3u8", out)
        self.assertNotIn("SECRET", out)
        self.assertIn("with url:", out)
        out2 = redact_error("Unable to open URL: /…/primary.m3u8?token=SECRET")
        self.assertNotIn("/…/primary.m3u8", out2)
        self.assertNotIn("SECRET", out2)
        self.assertEqual(redact_error("ordinary error: value is 5"), "ordinary error: value is 5")

    def test_error_record_has_type_message_location(self):
        def raise_it():
            raise RuntimeError("boom https://cdn.example/x.ts?token=SECRET")
        try:
            raise_it()
        except RuntimeError as exc:
            rec = error_record(exc)
        self.assertEqual(rec["type"], "RuntimeError")
        self.assertIn("boom", rec["message"])
        self.assertNotIn("SECRET", rec["message"])
        self.assertTrue(rec["location"].startswith("test_observability.py:"))


class SupervisorDiagnosticsTests(unittest.TestCase):
    def test_resolve_exception_records_stage_error_and_verdict_primary(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        request = {"episode": "18300", "mode": "live", "camera": "main", "quality": "best"}

        def resolver():
            raise RuntimeError("STREAM_TARGET_NOT_FOUND https://api.natslive.jp/x?token=SECRET")

        sup = Supervisor(resolver, "live", SupervisorConfig(restart_max=0, startup_timeout_s=5, poll_interval_s=0.01),
                         tmp.name, "live_18300", request=request)
        result = sup.run(10)
        item = result["attempts"][0]
        self.assertEqual(item["stage"], "resolve")
        self.assertEqual(item["reason"], "FAILED_RuntimeError")
        self.assertEqual(item["error"]["type"], "RuntimeError")
        self.assertIn("STREAM_TARGET_NOT_FOUND", item["error"]["message"])
        self.assertNotIn("SECRET", json.dumps(item))
        self.assertTrue(item["error"]["location"].startswith("test_observability.py:"))

        report = verdict(uuid.uuid4().hex, request, result, Path(tmp.name), (None, None))
        self.assertEqual(report["status"], "FATAL")
        self.assertEqual(report["failure_stage"], "resolve")
        self.assertEqual(report["primary"]["attempt"], 0)
        self.assertEqual(report["primary"]["reason"], "FAILED_RuntimeError")
        self.assertEqual(report["primary"]["stage"], "resolve")
        self.assertIn("FAILED_RuntimeError", report["reasons"])
        self.assertTrue(any(d["code"] == "FAILED_RuntimeError" and "RuntimeError" in d["text"]
                            for d in report["reason_details"]))


class AlertDetailsTests(unittest.TestCase):
    def test_drain_records_alert_counts_timestamps_seq_and_worker_error(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        events, alerts, worker_errors, lock = [], [], [], threading.Lock()
        data = (b"[warning] Sequence gap of 1 segment at position 1404. This is unsupported\n"
                b"[error] HTTP 403 Client Error: Forbidden for url: https://cdn.example/x.ts?token=SECRET\n"
                b"[error] HTTP 403 Client Error: Forbidden for url: https://cdn.example/y.ts?token=SECRET\n"
                b'{"error": "WORKER_EXCEPTION", "error_type": "RuntimeError", '
                b'"error_message": "boom", "error_location": "engine_worker.py:9"}\n')
        backend._drain(io.BytesIO(data), Path(tmp.name) / "stderr.log", alerts, events, worker_errors, lock)
        details = {d["code"]: d for d in backend._alert_details(events)}
        self.assertEqual(details["HTTP_403"]["count"], 2)
        self.assertEqual(details["GAP"]["count"], 1)
        self.assertEqual(details["GAP"]["seqs"], [1404])
        self.assertRegex(details["HTTP_403"]["first_ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertLessEqual(details["HTTP_403"]["first_ts"], details["HTTP_403"]["last_ts"])
        self.assertNotIn("SECRET", json.dumps(details))
        self.assertEqual(len(worker_errors), 1)
        self.assertIn("ERROR", alerts)


class EngineWorkerExitTests(unittest.TestCase):
    REQUEST = b'{"mode":"live","url":"http://127.0.0.1:1/x.m3u8","quality":"best","options":{}}'

    def run_worker(self, source: str, cwd: str):
        root = Path(__file__).resolve().parents[1]
        tools = Path((os.environ.get("NATSLIVE_TEST_TOOLS") or os.environ.get("P1_TEST_TOOLS") or root / "tools"))
        sl = tools / "streamlink-8.6.3"
        env = dict(os.environ, PYTHONPATH=str(sl), PYTHONDONTWRITEBYTECODE="1")
        code = (f"import sys\nsys.path.insert(0, {str(sl)!r})\nsys.path.insert(0, {str(root)!r})\n"
                "from recorder import engine_worker as w\n" + source + "\nraise SystemExit(w.main())\n")
        return subprocess.run([sys.executable, "-B", "-c", code], input=self.REQUEST, cwd=cwd,
                              env=env, capture_output=True, timeout=60)

    @slow_integration("spawns Streamlink engine_worker subprocesses")
    def test_no_endlist_exit3_and_internal_exception_exit5_are_distinguishable(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ok = self.run_worker("w.capture = lambda s, r: w.END_WITHOUT_ENDLIST", tmp.name)
        self.assertEqual(ok.returncode, 3, ok.stderr[-400:])
        self.assertEqual(ok.stdout.strip(), b"")

        boom = self.run_worker(
            "def boom(s, r):\n"
            "    raise RuntimeError('boom https://api.example/x.ts?token=SECRET')\n"
            "w.capture = boom", tmp.name)
        self.assertEqual(boom.returncode, 5, boom.stderr[-400:])
        payload = json.loads(boom.stdout.decode("utf-8"))
        self.assertEqual(payload["error"], "WORKER_EXCEPTION")
        self.assertEqual(payload["error_type"], "RuntimeError")
        self.assertIn("boom", payload["error_message"])
        self.assertNotIn("SECRET", payload["error_message"])
        self.assertTrue(payload["error_location"])


class ProbeErrorTests(unittest.TestCase):
    def load(self):
        path = Path(__file__).resolve().parents[1] / "scripts" / "live_window_probe.py"
        spec = importlib.util.spec_from_file_location("lwp_observability_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_gql_failure_records_probe_error_and_returns_nonzero(self):
        mod = self.load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mod.EVID = str(Path(tmp.name) / "live_probe.jsonl")

        def boom(*args, **kwargs):
            raise urllib.error.URLError("TLS EOF https://api.natslive.jp/api/graphql?token=SECRET")

        mod.gql = boom
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.probe_or_record(object(), "token")
        self.assertEqual(rc, 1)
        lines = buf.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("PROBE_ERROR stage=graphql"))
        self.assertNotIn("SECRET", lines[0])
        rec = json.loads(Path(mod.EVID).read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(rec["kind"], "probe_error")
        self.assertEqual(rec["stage"], "graphql")
        self.assertEqual(rec["error_type"], "URLError")
        self.assertIn("TLS EOF", rec["error_message"])
        self.assertNotIn("SECRET", rec["error_message"])

    def test_redact_fallback_never_echoes_input_when_p1_util_unavailable(self):
        root = Path(__file__).resolve().parents[1]
        path = root / "scripts" / "live_window_probe.py"
        code = ("import importlib.util, sys\n"
                "sys.modules['recorder.util'] = None\n"
                f"spec = importlib.util.spec_from_file_location('lwp_fallback', {str(path)!r})\n"
                "mod = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(mod)\n"
                "print(mod.redact_error('https://api.natslive.jp/x?token=SECRET'))\n")
        cp = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True,
                            timeout=30, cwd=str(root))
        self.assertEqual(cp.returncode, 0, cp.stderr[-300:])
        self.assertEqual(cp.stdout.strip(), "[REDACTED]")

    def test_success_first_line_unchanged(self):
        mod = self.load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mod.EVID = str(Path(tmp.name) / "live_probe.jsonl")
        mod.STATE = str(Path(tmp.name) / "live_windows.json")
        mod.gql = lambda op, idt, q: {"data": {"onAirEpisodes": {"edges": []},
                                               "scheduledEpisodes": {"edges": []}}}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.probe_or_record(object(), "token")
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "NO_LIVE")
        self.assertFalse(Path(mod.EVID).exists())


if __name__ == "__main__":
    unittest.main()
