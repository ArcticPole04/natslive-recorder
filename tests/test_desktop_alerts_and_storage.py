"""Batch 4 offline tests for 4B (F-05, F-06, F-08/U-06, W-01, W-03, W-04, W-11)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from desktop import engine
from desktop.core import Episode, Planner
from desktop.runtime import Meter, Runtime
from desktop.source import SCHEDULED_LIMIT, parse_with_meta, probe_episode_state
from tests._qt_helpers import destroy_window


class F05TruncationAndProbeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_parse_with_meta_flags_truncation_at_limits(self):
        import base64
        edges = []
        for i in range(1, SCHEDULED_LIMIT + 1):
            gid = base64.b64encode(f"Episode-{1000 + i}".encode()).decode()
            edges.append({"node": {"id": gid, "title": f"ep{i}", "startsAt": "2026-12-21T20:00:00+09:00"}})
        eps, meta = parse_with_meta({"onAirEpisodes": {"edges": []}, "scheduledEpisodes": {"edges": edges}})
        self.assertEqual(len(eps), SCHEDULED_LIMIT)
        self.assertTrue(meta["scheduled_truncated"])
        self.assertFalse(meta["on_air_truncated"])

    def test_truncated_schedule_does_not_mark_upcoming_booked_as_missed(self):
        p = Planner(self.root / "plan.json")
        now = 1_700_000_000
        future_ep = Episode("9001", "Future", "S", "", "", now + 3600, now + 7200, "RXBpc29kZS05MDAx", False)
        p.update([future_ep], now, truncated=False)
        p.book("9001")
        p.tasks["9001"].broken = True  # even with broken=True, truncated list must NOT miss future show
        # Truncated update where 9001 is absent from page 1
        p.update([], now + 10, truncated=True)
        p.tick(now + 10, 2)
        self.assertEqual(p.tasks["9001"].phase, "wait")

        # probe_episode_state returning "not_live" before e.end + 60 still must NOT mark missed
        p.confirm_not_live("9001", now + 20)
        p.tick(now + 20, 2)
        self.assertEqual(p.tasks["9001"].phase, "wait")

    def test_probe_episode_state_returns_live_not_live_or_none(self):
        client_live = Mock()
        client_live._graphql.return_value = (200, {"data": {"node": {"id": "gid1", "liveStreamings": [{"streamingUrl": "https://x.invalid/a.m3u8"}]}}})
        self.assertEqual(probe_episode_state(client_live, "gid1"), "live")

        client_off = Mock()
        client_off._graphql.return_value = (200, {"data": {"node": {"id": "gid1", "liveStreamings": []}}})
        self.assertEqual(probe_episode_state(client_off, "gid1"), "not_live")

        client_err = Mock()
        client_err._graphql.side_effect = RuntimeError("net")
        self.assertIsNone(probe_episode_state(client_err, "gid1"))


class F08ConcurrencyCeilingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_meter_respects_max_concurrent_ceiling(self):
        meter = Meter(self.root, max_concurrent=2)
        with patch("desktop.runtime.capacity", return_value=8):
            slots, _ = meter.measure(0)
        self.assertEqual(slots, 2)

    def test_engine_record_clamps_limit_to_config_max_concurrent(self):
        ep = Episode("18286", "T", "S", "", "", 1000, 4600, "RXBpc29kZS0xODI4Ng==", True)
        captured = {}

        def fake_cli_record(settings, *args, **kwargs):
            captured["max_concurrent"] = settings["supervisor"]["max_concurrent"]
            return {"verify": {"status": "VERIFIED", "reasons": [], "run_id": "a" * 32}}

        cfg = {"supervisor": {"max_concurrent": 2}}
        import threading
        with patch("desktop.engine.service.record", side_effect=fake_cli_record):
            engine.record(ep, "live", 10, threading.Event(), cfg)
        self.assertEqual(captured["max_concurrent"], 2)


class F06AlertsAndW11TaskStartedTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_runtime_records_live_alerts_and_clears_on_finish(self):
        p = Planner(self.root / "plan.json")
        now = 1_700_000_000
        p.update([Episode("101", "T", "S", "", "", now, now + 3600, "g", True)], now)
        p.book("101")
        meter = Mock()
        meter.measure.return_value = (2, "ok")
        rt = Runtime(p, {}, None, Mock(), meter)
        rt._handle_event("rec_event", "101", {"event": "restart", "attempt": 2, "reason": "STALL"}, now)
        self.assertIn("STALL", rt.live_alerts.get("101", ""))
        rt._handle_event("finish", "101", engine.Result("VERIFIED", "ok"), now + 5)
        self.assertNotIn("101", rt.live_alerts)

    def test_w11_finish_error_uses_per_task_started_time(self):
        auth = self.root / "auth.json"
        now = 1_700_000_500
        auth.write_text(json.dumps({"refresh_token": "RT", "api_key": "AK", "obtained_at": now - 50}), encoding="utf-8")
        os.utime(auth, (now - 50, now - 50))
        p = Planner(self.root / "plan.json")
        p.update([Episode("102", "T", "S", "", "", now - 100, now + 3500, "g", True)], now - 100)
        p.book("102")
        meter = Mock()
        meter.measure.return_value = (2, "ok")
        rt = Runtime(p, {"paths": {"auth_state": str(auth)}}, None, Mock(), meter)
        # Task started BEFORE auth was refreshed, while request_at is AFTER auth was refreshed
        rt.task_started["102"] = now - 100
        rt.request_at = now - 10
        rt._handle_event("finish_error", "102", "CredentialError:NEEDS_REAUTH", now)
        # Because auth was updated at now-50 (> task_started now-100), stale finish_error must NOT latch auth_error
        self.assertEqual(rt.auth_error, "")


class DesktopBacklogW01W03W04Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W
        cls._app = W.QApplication.instance() or W.QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_w01_refresh_ledger_uses_stat_cache_and_root_key(self):
        from desktop.window import Window
        p = Planner(self.root / "plan.json")
        win = Window(p, offline=True)
        self.addCleanup(destroy_window, win)
        rt = Mock()
        rt.cfg = {"paths": {"media_root": str(self.root / "m1")}}
        win.runtime = rt
        with patch("desktop.services.read_ledger", return_value={"status": "unavailable", "runs": {}, "error": "LedgerUnavailable"}) as rl:
            win._refresh_ledger()
            win._refresh_ledger()  # cached hit -> must NOT call read_ledger again
            self.assertEqual(rl.call_count, 1)
            # Switching media_root invalidates cache immediately
            rt.cfg = {"paths": {"media_root": str(self.root / "m2")}}
            win._refresh_ledger()
            self.assertEqual(rl.call_count, 2)

    def test_w03_second_recovery_preserves_existing_corrupt_backup_path(self):
        plan_path = self.root / "plan.json"
        plan_path.write_text("{corrupt", encoding="utf-8")
        p = Planner(plan_path)
        self.assertTrue(p.recovery_needed)
        # First call: rename succeeds, save() fails
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.backup_corrupt_plan()
        first_backup = p.recovery_backup
        self.assertIsNotNone(first_backup)
        self.assertTrue(first_backup.exists())
        self.assertTrue(p.recovery_needed)
        # Second call: plan_path is gone, save() now succeeds -> MUST return existing first_backup!
        second_backup = p.backup_corrupt_plan()
        self.assertEqual(second_backup, first_backup)
        self.assertFalse(p.recovery_needed)

    def test_w04_follow_unfollow_mark_read_ui_save_failures(self):
        from desktop.window import Window
        p = Planner(self.root / "plan.json")
        p.notify("e1", "T", "B")
        p.save()
        win = Window(p, offline=True)
        self.addCleanup(destroy_window, win)

        # 1) follow save failure
        win.search.setText("CastA")
        with patch.object(p, "save", side_effect=OSError("ro")):
            win.follow()
        self.assertIn("保存失败", win.status.text())
        self.assertEqual(p.follows, [])

        # Add follow cleanly, then fail unfollow
        p.follow("CastA")
        win.search.setText("CastA")
        with patch.object(p, "save", side_effect=OSError("ro")):
            win.follow()
        self.assertIn("保存失败", win.status.text())
        self.assertEqual(p.follows, ["CastA"])

        # 3) mark_read save failure
        with patch.object(p, "save", side_effect=OSError("ro")):
            win.mark_read()
        self.assertIn("保存失败", win.status.text())
        self.assertTrue(any(not n["read"] for n in p.notices))


if __name__ == "__main__":
    unittest.main()
