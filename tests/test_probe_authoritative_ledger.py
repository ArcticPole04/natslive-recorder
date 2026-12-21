"""WP4: SQLite is authoritative for probe/coverage; monitored retries one fatalless FATAL only."""
import contextlib
import importlib.util
import io
import json
import sqlite3
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from recorder.ledger import Ledger, Monitored

ROOT = Path(__file__).resolve().parents[1]
ID_18301 = "RXBpc29kZS0xODMwMQ=="
ID_18299 = "RXBpc29kZS0xODI5OQ=="


def load_probe():
    path = ROOT / "scripts" / "live_window_probe.py"
    spec = importlib.util.spec_from_file_location("lwp_wp4_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def add_run(ledger, episode, state, report=None, mode="live"):
    rid = uuid.uuid4().hex
    now = "2026-12-16T00:00:00Z"
    request = {"episode": str(episode), "mode": mode, "camera": "main", "quality": "best"}
    with ledger.connection() as db:
        db.execute("INSERT INTO runs(run_id,target,mode,request,started,state,report,changed) "
                   "VALUES(?,?,?,?,?,?,?,?)",
                   (rid, "t-" + rid, mode, json.dumps(request), now, state,
                    json.dumps(report or {"status": state}), now))
    return rid


class FakeResponse:
    status = 200

    def read(self):
        return b"#EXTM3U\n"


class FakeOpener:
    def open(self, request, timeout=30):
        return FakeResponse()


class ProbeLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.media = Path(self.tmp.name) / "media"
        self.ledger = Ledger(self.media)
        self.mod = load_probe()
        self.mod.DB = str(self.ledger.db)
        self.mod.STATE = str(Path(self.tmp.name) / "live_windows.json")
        self.mod.EVID = str(Path(self.tmp.name) / "live_probe.jsonl")
        self.mod.LOCK = Path(self.tmp.name) / ".live_windows.lock"

    def node(self, gid, title="番組"):
        return {"id": gid, "title": title, "startedAt": "2026-12-16T10:00:00+09:00",
                "liveStreamings": [{"streamingType": "MAIN", "streamingUrl": "https://cdn.example/x.m3u8"}]}

    def test_probe_skips_running_run_from_sqlite(self):
        add_run(self.ledger, 18301, "RUNNING", {"status": "RUNNING"})
        self.mod.gql = lambda op, idt, q: {"data": {"onAirEpisodes": {"edges": [{"node": self.node(ID_18301)}]},
                                                     "scheduledEpisodes": {"edges": []}}}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.mod.probe_or_record(object(), "tok")
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "LIVE_ALREADY_TESTED 1")
        self.assertFalse(Path(self.mod.EVID).exists())

    def test_probe_ignores_vod_run_for_same_episode(self):
        add_run(self.ledger, 18301, "VERIFIED", {"status": "VERIFIED"}, mode="vod")
        self.mod.gql = lambda op, idt, q: {"data": {"onAirEpisodes": {"edges": [{"node": self.node(ID_18301)}]},
                                                     "scheduledEpisodes": {"edges": []}}}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.mod.probe_or_record(FakeOpener(), "tok")
        self.assertEqual(rc, 0)
        self.assertTrue(buf.getvalue().strip().startswith("NEW_WINDOW"), buf.getvalue())

    def test_probe_treats_legacy_seen_as_untested_and_reports_new_window(self):
        Path(self.mod.STATE).write_text(json.dumps({"tested": [
            {"id": 18301, "result": "SEEN", "at": "x", "history": []}]}), encoding="utf-8")
        self.mod.gql = lambda op, idt, q: {"data": {"onAirEpisodes": {"edges": [{"node": self.node(ID_18301)}]},
                                                     "scheduledEpisodes": {"edges": []}}}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.mod.probe_or_record(FakeOpener(), "tok")
        self.assertEqual(rc, 0)
        self.assertTrue(buf.getvalue().strip().startswith("NEW_WINDOW"))
        self.assertTrue(Path(self.mod.EVID).exists())

    def test_ledger_status_degrades_gracefully(self):
        self.assertEqual(self.mod.ledger_status(str(Path(self.tmp.name) / "missing.sqlite")), {})
        corrupt = Path(self.tmp.name) / "corrupt.sqlite"
        corrupt.write_bytes(b"this is not a sqlite database")
        self.assertEqual(self.mod.ledger_status(str(corrupt)), {})
        notable = Path(self.tmp.name) / "notable.sqlite"
        conn = sqlite3.connect(notable)
        conn.execute("CREATE TABLE other(a)")
        conn.commit()
        conn.close()
        self.assertEqual(self.mod.ledger_status(str(notable)), {})

    def test_coverage_reads_sqlite_not_legacy_json(self):
        add_run(self.ledger, 18301, "VERIFIED", {"status": "VERIFIED"})
        Path(self.mod.STATE).write_text(json.dumps({"tested": [
            {"id": 18301, "result": "SEEN", "at": "x", "history": []}]}), encoding="utf-8")
        bj = timezone(timedelta(hours=8))
        started = datetime.now(bj).isoformat()
        self.mod.gql = lambda op, idt, q: {"data": {"episodes": {"edges": [{"node": {
            "id": ID_18301, "title": "番組", "startedAt": started}}]}}}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.mod.coverage(object(), "tok")
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("TESTED_OK", out)
        self.assertIn("result=VERIFIED", out)
        self.assertIn("COVERAGE_OK total=1 ok=1", out)


class MonitoredRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.media = Path(self.tmp.name) / "media"
        self.ledger = Ledger(self.media)
        self.req = {"episode": "18301", "mode": "live", "camera": "main", "quality": "best"}

    def finish_auto(self, report):
        with self.ledger.lease(self.req, 2, automatic=True) as (rid, work):
            return rid, self.ledger.finish(rid, report)

    def test_fatalless_fatal_retries_once_then_locks(self):
        fatal = {"status": "FATAL", "exit_code": 1, "reasons": ["NO_PRODUCT"], "coverage": "UNKNOWN"}
        rid1, _ = self.finish_auto(fatal)
        rid2, _ = self.finish_auto(dict(fatal))
        self.assertNotEqual(rid1, rid2)
        with self.assertRaises(Monitored) as caught:
            with self.ledger.lease(self.req, 2, automatic=True):
                self.fail("third automatic attempt must be locked")
        self.assertEqual(caught.exception.rid, rid2)
        self.assertEqual(caught.exception.status, "FATAL")

    def test_fatal_with_product_stays_locked(self):
        report = {"status": "FATAL", "exit_code": 1, "reasons": ["X"], "coverage": "UNKNOWN",
                  "product": "C:/some/a.ts"}
        self.finish_auto(report)
        with self.assertRaises(Monitored) as caught:
            with self.ledger.lease(self.req, 2, automatic=True):
                self.fail("FATAL with product must not retry")
        self.assertEqual(caught.exception.status, "FATAL")

    def test_unknown_stays_locked(self):
        self.finish_auto({"status": "UNKNOWN", "exit_code": 2, "reasons": ["X"], "coverage": "UNKNOWN"})
        with self.assertRaises(Monitored):
            with self.ledger.lease(self.req, 2, automatic=True):
                self.fail("UNKNOWN must not retry")

    def test_legacy_monitored_row_without_retry_table_row_allows_one_retry(self):
        fatal = {"status": "FATAL", "exit_code": 1, "reasons": ["NO_PRODUCT"], "coverage": "UNKNOWN"}
        rid1, _ = self.finish_auto(fatal)
        with self.ledger.connection() as db:
            db.execute("DELETE FROM monitor_retry")
        rid2, _ = self.finish_auto(dict(fatal))
        self.assertNotEqual(rid1, rid2)
        with self.assertRaises(Monitored):
            with self.ledger.lease(self.req, 2, automatic=True):
                self.fail("retry budget exhausted")


if __name__ == "__main__":
    unittest.main()
