"""Wave 3 P1 observability, status fidelity, and probe coverage regression tests (R9, R11, R5)."""
from __future__ import annotations

import base64
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from desktop import engine as desktop_engine
from desktop.core import Episode, Planner
from desktop.runtime import Runtime
from recorder import backend, cli
from recorder.ledger import Ledger
from recorder.supervisor import Supervisor, SupervisorConfig


def _gid(num: int) -> str:
    return base64.b64encode(f"Episode-{num}".encode("ascii")).decode("ascii")


def _load_probe_module():
    root = Path(__file__).resolve().parents[1]
    path = root / "scripts" / "live_window_probe.py"
    spec = importlib.util.spec_from_file_location("wave3_live_window_probe", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class R9LiveAlertAndAttemptChainTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.media = self.root / "media"

    def test_full_callback_chain_preserves_sticky_403_across_1based_retries_without_leaks(self):
        p = Planner(self.root / "plan.json")
        now = 1_700_000_000
        ep = Episode("18326", "测试直播", "", "出演者", "", now, now + 3600, gid=_gid(18326), live=True)
        p.update([ep], now)
        p.book("18326")
        meter = Mock()
        meter.measure.return_value = (2, "ok")
        rt = Runtime(p, {}, None, Mock(), meter)

        observed_live_alerts: list[str] = []
        snapshots_per_attempt: dict[int, str] = {}

        def on_event(summary: dict) -> None:
            rt._handle_event("rec_event", "18326", summary, now)
            cur = rt.live_alerts.get("18326", "")
            if cur:
                observed_live_alerts.append(cur)

        def fake_capture(owner, folder, desc, item, deadline, plan=None, *, open_until=None):
            att = item["attempt"]
            if att == 0:
                raw_pipe = io.BytesIO(
                    b"[error] HTTP 403 Client Error: Forbidden for url: "
                    b"https://cdn.example/secret/path.ts?token=DO_NOT_LEAK_TOKEN_999\n"
                )
                alerts, alert_events, worker_errors = [], [], []
                lock = threading.Lock()
                backend._drain(
                    raw_pipe,
                    folder / "stderr.log",
                    alerts,
                    alert_events,
                    worker_errors,
                    lock,
                    on_alert=lambda code: owner.emit_alert(code, att),
                )
                snapshots_per_attempt[0] = rt.live_alerts.get("18326", "")
                item.update(exit_code=1, reason="BACKEND_EXIT", alerts=sorted(set(alerts)))
            elif att == 1:
                # Entering attempt 1 (2nd attempt): sticky HTTP 403 MUST NOT be wiped out!
                snapshots_per_attempt[1] = rt.live_alerts.get("18326", "")
                item.update(exit_code=1, reason="STALLED", alerts=[])
            else:
                snapshots_per_attempt[2] = rt.live_alerts.get("18326", "")
                item.update(exit_code=1, reason="STOPPED", alerts=[])

        class _FakeSource:
            def resolve_live(self, eid, camera):
                return SimpleNamespace(
                    episode_id=str(eid),
                    mode="live",
                    streaming_type=camera,
                    url="https://cdn.invalid/live.m3u8",
                    started_at=None,
                    ended_at=None,
                )

        cfg = {
            "paths": {"media_root": str(self.media)},
            "supervisor": {
                "restart_max": 2,
                "restart_base_s": 0.0,
                "restart_cap_s": 0.0,
                "max_concurrent": 2,
                "max_runtime_s": 60,
                "startup_timeout_s": 10,
                "stall_timeout_s": 10,
            },
        }
        with patch("recorder.supervisor.capture", side_effect=fake_capture):
            cli.record(cfg, "live", 18326, "main", client=_FakeSource(), on_event=on_event)

        # 1. Real-time HTTP 403 arrived BEFORE attempt 0 finished
        self.assertIn("HTTP 403", snapshots_per_attempt[0])
        # 2. Entering attempt 1 & attempt 2 retains HTTP 403 alongside accurate 1-based attempt numbers
        self.assertIn("第 2 次尝试", snapshots_per_attempt[1])
        self.assertIn("HTTP 403", snapshots_per_attempt[1])
        self.assertIn("第 3 次尝试", snapshots_per_attempt[2])
        self.assertIn("HTTP 403", snapshots_per_attempt[2])
        # 3. Finish clears both live_alerts and sticky 403 state
        rt._handle_event("finish", "18326", desktop_engine.Result("VERIFIED", "ok"), now + 10)
        self.assertNotIn("18326", rt.live_alerts)
        self.assertNotIn("18326", rt._task_saw_403)
        # 4. Zero raw URL or token leaked anywhere
        joined = "\n".join(observed_live_alerts)
        self.assertNotIn("DO_NOT_LEAK_TOKEN_999", joined)
        self.assertNotIn("https://", joined)
        self.assertNotIn("cdn.example", joined)

    def test_real_capture_drain_thread_emits_403_via_supervisor_before_exit(self):
        """End-to-end test through real backend.capture() subprocess + _drain thread -> Supervisor.emit_alert."""
        worker_script = self.root / "fake_worker_403.py"
        worker_script.write_text(
            "import sys, time\n"
            "sys.stdin.read()\n"
            "sys.stderr.write('[error] HTTP 403 Client Error: Forbidden for url: https://cdn.invalid/x?token=RAW_SECRET\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(0.25)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        received: list[tuple[str, int]] = []
        cfg = SupervisorConfig(
            restart_max=0,
            restart_base_s=0.0,
            restart_cap_s=0.0,
            poll_interval_s=0.05,
            startup_timeout_s=10,
            stall_timeout_s=10,
            max_runtime_s=20,
        )
        sup = Supervisor(
            resolver=lambda: None,
            mode="live",
            cfg=cfg,
            out_dir=self.root / "work",
            task_name="live_403",
            on_alert=lambda code, att: received.append((code, att)),
        )
        folder = self.root / "work" / "a000"
        folder.mkdir(parents=True, exist_ok=True)
        desc = SimpleNamespace(mode="live", url="https://cdn.invalid/live.m3u8")
        item = {"attempt": 0, "reason": "RESOLVING", "stage": "resolve"}
        deadline = time.monotonic() + 10.0

        with patch.object(backend, "WORKER", str(worker_script)):
            backend.capture(sup, folder, desc, item, deadline, open_until=deadline)

        self.assertIn(("HTTP_403", 0), received)
        self.assertIn("HTTP_403", item.get("alerts", []))
        self.assertNotIn("RAW_SECRET", json.dumps(received))

    def test_malicious_reason_and_error_text_are_dropped_at_cli_event_boundary(self):
        forwarded: list[dict] = []

        def fake_capture(owner, folder, desc, item, deadline, plan=None, *, open_until=None):
            # Inject unsanitized URL/token into reason and error type — must never reach on_event!
            item.update(
                exit_code=1,
                reason="https://cdn.invalid/secret?token=LEAK_REASON",
                error={"type": "Err https://leak.invalid/?sig=1"},
            )

        class _FakeSource:
            def resolve_live(self, eid, camera):
                return SimpleNamespace(
                    episode_id=str(eid), mode="live", streaming_type=camera,
                    url="https://cdn.invalid/live.m3u8", started_at=None, ended_at=None,
                )

        cfg = {
            "paths": {"media_root": str(self.media)},
            "supervisor": {
                "restart_max": 0, "restart_base_s": 0.0, "restart_cap_s": 0.0,
                "max_concurrent": 2, "max_runtime_s": 30, "startup_timeout_s": 10, "stall_timeout_s": 10,
            },
        }
        with patch("recorder.supervisor.capture", side_effect=fake_capture):
            cli.record(cfg, "live", 18326, "main", client=_FakeSource(), on_event=forwarded.append)
        dumped = json.dumps(forwarded, ensure_ascii=False)
        self.assertNotIn("LEAK_REASON", dumped)
        self.assertNotIn("https://", dumped)
        self.assertNotIn("sig=1", dumped)


class R11PartialStatusFidelityTests(unittest.TestCase):
    NOW = 1_700_000_000

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _run_scenario(self, report: dict, *, replay: str = "yes", cancelled: bool = False):
        plan_path = self.root / f"plan_{report['status']}_{'_'.join(report['reasons'])}_{replay}_{cancelled}.json"
        p = Planner(plan_path)
        ep = Episode("18326", "测试直播", "", "出演者", "", self.NOW - 3600, self.NOW - 60, gid=_gid(18326), live=False)
        p.update([ep], self.NOW)
        p.book("18326", replay=replay)
        p.tasks["18326"].phase = "live"
        res = desktop_engine.translate(report, cancelled=cancelled)
        p.finish("18326", res, self.NOW)
        return res, p.tasks["18326"]

    def test_same_replay_settings_distinguish_restarted_partial_gap_partial_unknown_and_cancelled(self):
        # 1. Ledger PARTIAL with only RESTARTED + replay="yes" -> stays PARTIAL, auto-schedules VOD backup (Decision 2A)
        res_restart, task_restart = self._run_scenario(
            {"status": "PARTIAL", "reasons": ["RESTARTED"], "product": "live_a1.ts", "run_id": "1" * 32},
            replay="yes",
        )
        self.assertEqual(res_restart.state, "PARTIAL")
        self.assertIn("RESTARTED", res_restart.detail)
        self.assertEqual(task_restart.phase, "backup")
        self.assertIn("live_a1.ts", task_restart.files)

        # 2. Ledger PARTIAL with COVERAGE_GAP + replay="yes" -> stays PARTIAL, auto-schedules VOD backup
        res_gap, task_gap = self._run_scenario(
            {"status": "PARTIAL", "reasons": ["COVERAGE_GAP"], "product": "live_gap.ts", "run_id": "2" * 32},
            replay="yes",
        )
        self.assertEqual(res_gap.state, "PARTIAL")
        self.assertEqual(task_gap.phase, "backup")

        # 3. Ledger UNKNOWN (boundary unproven) + replay="yes" -> stays UNKNOWN, enters manual review (no auto-replay)
        res_unk, task_unk = self._run_scenario(
            {"status": "UNKNOWN", "reasons": ["BOUNDARY_UNPROVEN"], "product": "live_unk.ts", "run_id": "3" * 32},
            replay="yes",
        )
        self.assertEqual(res_unk.state, "UNKNOWN")
        self.assertEqual(task_unk.phase, "review")

        # 4. PARTIAL + RESTARTED with replay="unknown" -> enters review
        res_r_unk, task_r_unk = self._run_scenario(
            {"status": "PARTIAL", "reasons": ["RESTARTED"], "product": "live_a1.ts", "run_id": "4" * 32},
            replay="unknown",
        )
        self.assertEqual(res_r_unk.state, "PARTIAL")
        self.assertEqual(task_r_unk.phase, "review")

        # 5. PARTIAL + RESTARTED with replay="no" -> enters failed (does not auto-replay)
        res_r_no, task_r_no = self._run_scenario(
            {"status": "PARTIAL", "reasons": ["RESTARTED"], "product": "live_a1.ts", "run_id": "5" * 32},
            replay="no",
        )
        self.assertEqual(res_r_no.state, "PARTIAL")
        self.assertEqual(task_r_no.phase, "failed")

        # 6. cancelled=True translates PARTIAL to INTERRUPTED (priority preserved)
        res_cancel = desktop_engine.translate(
            {"status": "PARTIAL", "reasons": ["RESTARTED"], "product": "live_c.ts", "run_id": "6" * 32},
            cancelled=True,
        )
        self.assertEqual(res_cancel.state, "INTERRUPTED")


class R5CoveragePaginationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.media = self.root / "media"
        self.ledger = Ledger(self.media)
        self.db_path = self.media / ".natslive" / "recorder.sqlite"
        self.mod = _load_probe_module()
        self.mod.EVID = str(self.root / "probe.jsonl")
        self.mod.STATE = str(self.root / "windows.json")
        self.mod.LOCK = self.root / "windows.lock"
        self.mod.DB = str(self.db_path)

    def _add_run(self, eid: int, state: str):
        rid = f"{eid:032x}"
        req = {"episode": str(eid), "mode": "live", "camera": "main", "quality": "best"}
        with self.ledger.connection() as db:
            db.execute(
                "INSERT INTO runs(run_id,target,mode,request,started,state,report,changed,dirty) VALUES(?,?,?,?,?,?,?,?,?)",
                (rid, f"live:{eid}", "live", json.dumps(req), "2026-12-21T00:00:00Z", state, json.dumps({"status": state}), "2026-12-21T00:00:00Z", 0),
            )

    def _bj_now(self):
        return datetime.now(timezone(timedelta(hours=8)))

    def _make_edge(self, eid: int, dt: datetime):
        return {"node": {"id": _gid(eid), "title": f"Ep {eid}", "startedAt": dt.isoformat()}}

    def test_60_full_page_without_valid_page_info_reports_incomplete_not_ok(self):
        now_bj = self._bj_now()
        edges = []
        for i in range(60):
            eid = 20000 + i
            self._add_run(eid, "VERIFIED")
            edges.append(self._make_edge(eid, now_bj - timedelta(seconds=i)))

        # Both missing pageInfo and malformed pageInfo={} (missing bool hasNextPage) must be INCOMPLETE!
        for extra in ({}, {"pageInfo": {}}):
            with self.subTest(extra=extra):
                payload = {"data": {"episodes": {"edges": edges, **extra}}}
                self.mod.gql = lambda op, idt, q, p=payload: p
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = self.mod.coverage(object(), "tok", db_path=self.db_path)
                text = out.getvalue()
                self.assertEqual(rc, 2)
                self.assertIn("LIST_TRUNCATED", text)
                self.assertIn("COVERAGE_INCOMPLETE truncated=true", text)
                self.assertNotIn("COVERAGE_OK", text)

    def test_61_episodes_paginates_and_catches_earliest_missing_or_passes_when_all_verified(self):
        now_bj = self._bj_now()
        yesterday_bj = now_bj - timedelta(days=1)
        page1 = []
        for i in range(60):
            eid = 21000 + i
            self._add_run(eid, "VERIFIED")
            page1.append(self._make_edge(eid, now_bj - timedelta(seconds=i)))
        earliest_eid = 21060
        page2 = [
            self._make_edge(earliest_eid, now_bj - timedelta(seconds=61)),
            self._make_edge(21061, yesterday_bj),
        ]

        def fake_gql(op, idt, q):
            if 'after: "cur1"' in q:
                return {"data": {"episodes": {"pageInfo": {"hasNextPage": True, "endCursor": "cur2"}, "edges": page2}}}
            return {"data": {"episodes": {"pageInfo": {"hasNextPage": True, "endCursor": "cur1"}, "edges": page1}}}

        self.mod.gql = fake_gql
        out1 = io.StringIO()
        with contextlib.redirect_stdout(out1):
            rc1 = self.mod.coverage(object(), "tok", db_path=self.db_path)
        self.assertEqual(rc1, 2)
        self.assertIn("COVERAGE_GAP never_tested=1 failed=0 ok=60", out1.getvalue())
        self.assertNotIn("COVERAGE_OK", out1.getvalue())

        self._add_run(earliest_eid, "VERIFIED")
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            rc2 = self.mod.coverage(object(), "tok", db_path=self.db_path)
        self.assertEqual(rc2, 0)
        self.assertIn("COVERAGE_OK total=61 ok=61", out2.getvalue())

    def test_missing_cursor_repeated_cursor_max_pages_and_out_of_order_report_incomplete(self):
        now_bj = self._bj_now()
        self._add_run(23001, "VERIFIED")
        edge1 = self._make_edge(23001, now_bj)

        # 1. hasNextPage=True but missing endCursor -> INCOMPLETE
        self.mod.gql = lambda op, idt, q: {"data": {"episodes": {"pageInfo": {"hasNextPage": True, "endCursor": None}, "edges": [edge1]}}}
        out1 = io.StringIO()
        with contextlib.redirect_stdout(out1):
            rc1 = self.mod.coverage(object(), "tok", db_path=self.db_path)
        self.assertEqual(rc1, 2)
        self.assertIn("COVERAGE_INCOMPLETE", out1.getvalue())

        # 2. Repeated cursor stops immediately on repeat (2 calls, not max_pages=10)
        calls = {"n": 0}

        def repeat_cursor(op, idt, q):
            calls["n"] += 1
            return {"data": {"episodes": {"pageInfo": {"hasNextPage": True, "endCursor": "stuck_cur"}, "edges": [edge1]}}}

        self.mod.gql = repeat_cursor
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            rc2 = self.mod.coverage(object(), "tok", db_path=self.db_path, max_pages=10)
        self.assertEqual(rc2, 2)
        self.assertEqual(calls["n"], 2)
        self.assertIn("COVERAGE_INCOMPLETE", out2.getvalue())

        # 3. max_pages exhausted -> INCOMPLETE
        calls["n"] = 0

        def endless_pages(op, idt, q):
            calls["n"] += 1
            return {"data": {"episodes": {"pageInfo": {"hasNextPage": True, "endCursor": f"c{calls['n']}"}, "edges": [edge1]}}}

        self.mod.gql = endless_pages
        out3 = io.StringIO()
        with contextlib.redirect_stdout(out3):
            rc3 = self.mod.coverage(object(), "tok", db_path=self.db_path, max_pages=2)
        self.assertEqual(rc3, 2)
        self.assertEqual(calls["n"], 2)
        self.assertIn("COVERAGE_INCOMPLETE", out3.getvalue())

        # 4. Natural end (hasNextPage=False) + out-of-order timestamps (all VERIFIED) MUST NOT report COVERAGE_OK!
        self._add_run(23002, "VERIFIED")
        self._add_run(23003, "VERIFIED")
        oo_natural = [
            self._make_edge(23001, now_bj),
            self._make_edge(23002, now_bj - timedelta(minutes=60)),
            self._make_edge(23003, now_bj - timedelta(minutes=30)),  # newer than previous -> out of order!
        ]
        self.mod.gql = lambda op, idt, q: {"data": {"episodes": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "edges": oo_natural}}}
        out4 = io.StringIO()
        with contextlib.redirect_stdout(out4):
            rc4 = self.mod.coverage(object(), "tok", db_path=self.db_path, max_pages=10)
        self.assertEqual(rc4, 2)
        self.assertIn("COVERAGE_INCOMPLETE", out4.getvalue())
        self.assertNotIn("COVERAGE_OK", out4.getvalue())

    def test_main_preserves_rc2_when_note_probe_success_write_fails(self):
        cfg_path = self.root / "config.toml"
        cfg_path.write_text(
            f'[paths]\nmedia_root = "{self.media.as_posix()}"\n'
            f'auth_state = "{(self.root / "auth.json").as_posix()}"\n',
            encoding="utf-8",
        )
        fake_tm = SimpleNamespace(get_valid_id_token=lambda: "tok")
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["probe", "--config", str(cfg_path), "--coverage"]), \
             patch("recorder.cli.make_tokens", return_value=fake_tm), \
             patch.object(self.mod, "coverage", return_value=2), \
             patch.object(self.mod, "note_probe_success", side_effect=OSError("disk readonly")), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = self.mod.main()
        self.assertEqual(rc, 2)
        self.assertIn("PROBE_STATE_WARN OSError", err.getvalue())

    def test_empty_page_failure_exit_codes_and_docstring_consistency(self):
        self.assertIn("COVERAGE_GAP", self.mod.__doc__ or "")
        self.assertNotIn("COVERAGE_GAPS", self.mod.__doc__ or "")

        self.mod.gql = lambda op, idt, q: {"data": {"episodes": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "edges": []}}}
        out_empty = io.StringIO()
        with contextlib.redirect_stdout(out_empty):
            rc_empty = self.mod.coverage(object(), "tok", db_path=self.db_path)
        self.assertEqual(rc_empty, 0)
        self.assertIn("COVERAGE_ZERO_EPISODES", out_empty.getvalue())

        now_bj = self._bj_now()
        self._add_run(22001, "VERIFIED")
        self._add_run(22002, "PARTIAL")
        edges = [self._make_edge(22001, now_bj), self._make_edge(22002, now_bj - timedelta(seconds=10))]
        self.mod.gql = lambda op, idt, q: {"data": {"episodes": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "edges": edges}}}
        out_fail = io.StringIO()
        with contextlib.redirect_stdout(out_fail):
            rc_fail = self.mod.coverage(object(), "tok", db_path=self.db_path)
        self.assertEqual(rc_fail, 2)
        self.assertIn("COVERAGE_WITH_FAILURES never_tested=0 failed=1 ok=1", out_fail.getvalue())


if __name__ == "__main__":
    unittest.main()
