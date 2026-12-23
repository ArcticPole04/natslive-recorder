"""P0 desktop parity: ledger reconcile, manual episode add, max_concurrent setting."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from desktop.core import Episode, Planner
from desktop.runtime import Power, Runtime
from desktop.source import (
    EPISODE_LOOKUP_QUERY,
    lookup_episode,
    parse_episode_ref,
)
from recorder.ledger import Ledger

NOW = 1_700_000_000


def _drive(predicate, timeout=5.0):
    """Process Qt events until predicate() is truthy or timeout."""
    from PySide6 import QtWidgets as W

    app = W.QApplication.instance() or W.QApplication([])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return predicate()


def _close_window(win) -> None:
    win.offline = True
    win.runtime = None
    try:
        win.timer.stop()
    except Exception:
        pass
    win.close()


def _make_episode(eid="18326", *, live=False, **changes) -> Episode:
    payload = {
        "eid": eid,
        "title": "测试场次 " + eid,
        "series": "",
        "cast": "",
        "description": "",
        "start": NOW - 60,
        "end": NOW + 3600,
        "gid": base64.b64encode(f"Episode-{eid}".encode("ascii")).decode("ascii"),
        "live": live,
    }
    payload.update(changes)
    return Episode(**payload)


class P01ReconcileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    def _window(self, p, offline=False):
        from PySide6 import QtWidgets as W
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        win = Window(p, offline=True)
        if not offline:
            win.offline = False
            win.runtime = SimpleNamespace(
                cfg={"paths": {"media_root": str(self.media)}},
                meter=SimpleNamespace(root=self.media, max_concurrent=2),
                client=None,
                next_fetch=0,
                folders={},
                running={},
                live_alerts={},
            )
        self.addCleanup(_close_window, win)
        return win

    def test_reconcile_threaded_recovers_planner_and_refreshes_ui(self):
        from PySide6 import QtWidgets as W

        plan_path = self.root / "plan.json"
        p = Planner(plan_path)
        # Build three recovered tasks and matching ledger rows.
        p.episodes["100"] = _make_episode("100", live=True)
        p.episodes["101"] = _make_episode("101", live=True)
        p.episodes["102"] = _make_episode("102", live=True)
        from desktop.core import Task

        p.tasks["100"] = Task(
            phase="backup", pending_check_run="1" * 32, pending_check_mode="live",
            camera="main", version=2,
        )
        p.tasks["101"] = Task(
            phase="backup", pending_check_run="2" * 32, pending_check_mode="live",
            camera="main", version=2,
        )
        p.tasks["102"] = Task(
            phase="backup", pending_check_run="3" * 32, pending_check_mode="live",
            camera="main", version=2,
        )
        p.save()
        Ledger(self.media)
        con = sqlite3.connect(self.media / ".natslive" / "recorder.sqlite")
        try:
            with con:
                for rid, eid, state in (
                    ("1" * 32, "100", "PUBLISHING"),
                    ("2" * 32, "101", "LOST"),
                    ("3" * 32, "102", "INTERRUPTED"),
                ):
                    con.execute(
                        "INSERT INTO runs(run_id,target,mode,request,started,state,report,changed,dirty) "
                        "VALUES(?,?,?,?,?,?,?,?,0)",
                        (
                            rid,
                            "t-" + eid,
                            "live",
                            json.dumps({"episode": eid, "camera": "main"}),
                            "2026-01-01T00:00:00Z",
                            state,
                            json.dumps({"reasons": ["OWNER_EXITED"]}),
                            "2026-01-01T00:00:00Z",
                        ),
                    )
        finally:
            con.close()

        win = self._window(p)
        worker_ident = []
        called_full = []
        summary = {
            "states": {"PUBLISHING": 1, "LOST": 1, "INTERRUPTED": 1},
            "busy": ["target-a"],
            "faults": [{"target": "target-b", "error": "OSError"}],
        }

        class FakeLedger:
            def __init__(self, root):
                self.root = Path(root)

            def reconcile(self, full=False):
                worker_ident.append(threading.get_ident())
                called_full.append(full)
                return summary

        infos = []
        warnings = []
        on_done = Mock()
        main_ident = threading.get_ident()
        with (
            patch("desktop.services.Ledger", FakeLedger),
            patch.object(W.QMessageBox, "information", side_effect=lambda _p, t, m: infos.append((t, m))),
            patch.object(W.QMessageBox, "warning", side_effect=lambda _p, t, m: warnings.append((t, m))),
        ):
            win.reconcile_ledger(on_done=on_done)
            self.assertTrue(win._reconciling)
            self.assertTrue(_drive(lambda: not win._reconciling))

        self.assertEqual(warnings, [])
        self.assertEqual(len(worker_ident), 1)
        self.assertNotEqual(worker_ident[0], main_ident)
        self.assertEqual(called_full, [True])
        self.assertEqual(on_done.call_count, 1)
        # PUBLISHING stays review and preserves pending_check_run for subsequent full reconcile;
        # LOST enters review and clears pending_check_run; INTERRUPTED clears pending check.
        self.assertEqual(p.tasks["100"].phase, "review")
        self.assertEqual(p.tasks["100"].pending_check_run, "1" * 32)
        self.assertEqual(p.tasks["101"].phase, "review")
        self.assertEqual(p.tasks["102"].phase, "backup")
        for key in ("101", "102"):
            self.assertEqual(p.tasks[key].pending_check_run, "")
        self.assertEqual(len(infos), 1)
        self.assertEqual(infos[0][0], "账本对账完成")
        self.assertIn("PUBLISHING=1", infos[0][1])
        self.assertIn("活跃忙任务数：1", infos[0][1])
        self.assertIn("异常故障数：1", infos[0][1])
        self.assertIn("target-b", infos[0][1])

    def test_reconcile_recovers_verified_archive_to_done(self):
        from PySide6 import QtWidgets as W
        from desktop.core import Task

        p = Planner(self.root / "plan2.json")
        p.episodes["200"] = _make_episode("200", live=True)
        rid = "a" * 32
        p.tasks["200"] = Task(
            phase="backup", pending_check_run=rid, pending_check_mode="live", camera="main", version=1
        )
        p.save()
        Ledger(self.media)
        verified = self.media / "verified"
        verified.mkdir()
        payload = b"x" * 1024
        product = verified / f"{rid}.ts"
        product.write_bytes(payload)
        sha = hashlib.sha256(payload).hexdigest()
        con = sqlite3.connect(self.media / ".natslive" / "recorder.sqlite")
        try:
            with con:
                con.execute(
                    "INSERT INTO runs(run_id,target,mode,request,started,state,report,changed,dirty) "
                    "VALUES(?,?,?,?,?,?,?,?,0)",
                    (
                        rid,
                        "t-200",
                        "live",
                        json.dumps({"episode": "200", "camera": "main"}),
                        "2026-01-01T00:00:00Z",
                        "VERIFIED",
                        json.dumps({
                            "status": "VERIFIED",
                            "product": str(product),
                            "product_bytes": len(payload),
                            "product_sha256": sha,
                            "reasons": [],
                        }),
                        "2026-01-01T00:00:00Z",
                    ),
                )
        finally:
            con.close()
        win = self._window(p)

        class FakeLedger:
            def __init__(self, root):
                pass

            def reconcile(self, full=False):
                return {"states": {"VERIFIED": 1}, "busy": [], "faults": []}

        with (
            patch("desktop.services.Ledger", FakeLedger),
            patch.object(W.QMessageBox, "information"),
            patch.object(W.QMessageBox, "warning"),
        ):
            win.reconcile_ledger()
            self.assertTrue(_drive(lambda: not win._reconciling))

        self.assertEqual(p.tasks["200"].phase, "done")
        self.assertIn(str(product), p.tasks["200"].files)
        self.assertEqual(win._ledger_snapshot.get("status"), "ok")

    def test_b2_startup_publishing_review_recovers_to_done_after_manual_reconcile(self):
        from PySide6 import QtWidgets as W
        from desktop.core import Task
        from desktop.runtime import Meter

        plan_path = self.root / "plan_b2.json"
        p = Planner(plan_path)
        rid = "b" * 32
        p.episodes["210"] = _make_episode("210", live=True)
        p.tasks["210"] = Task(phase="live", active_run=rid, camera="main", version=2)
        p.save()

        Ledger(self.media)
        verified = self.media / "verified"
        verified.mkdir(exist_ok=True)
        payload = b"V" * 2048
        product = verified / f"{rid}.ts"
        product.write_bytes(payload)
        sha = hashlib.sha256(payload).hexdigest()
        db_path = self.media / ".natslive" / "recorder.sqlite"
        con = sqlite3.connect(db_path)
        try:
            with con:
                con.execute(
                    "INSERT INTO runs(run_id,target,mode,request,started,state,report,changed,dirty) "
                    "VALUES(?,?,?,?,?,?,?,?,0)",
                    (
                        rid,
                        "live:210:main:best",
                        "live",
                        json.dumps({"episode": "210", "camera": "main"}),
                        "2026-01-01T00:00:00Z",
                        "PUBLISHING",
                        json.dumps({"status": "PUBLISHING", "reasons": []}),
                        "2026-01-01T00:00:00Z",
                    ),
                )
        finally:
            con.close()

        # 1. Restart + Runtime.__init__ moves PUBLISHING task to review while preserving pending_check_run.
        reopened = Planner(plan_path)
        self.assertEqual(reopened.tasks["210"].pending_check_run, rid)
        rt = Runtime(
            reopened,
            {"paths": {"media_root": str(self.media)}},
            None,
            Power(),
            Meter(self.media, max_concurrent=2),
        )
        self.assertEqual(reopened.tasks["210"].phase, "review")
        self.assertEqual(reopened.tasks["210"].pending_check_run, rid)
        self.assertEqual(reopened.tasks["210"].pending_check_mode, "live")

        # Subsequent Runtime.step() must NOT repeatedly hammer reconcile_recovered for review tasks.
        with (
            patch.object(reopened, "reconcile_recovered", side_effect=AssertionError("no repeat reconcile on step")),
            patch("desktop.runtime.background"),
        ):
            rt.step(NOW)

        # 2. User runs manual reconcile_ledger(); Ledger promotes PUBLISHING -> VERIFIED;
        #    desktop callback runs R10 with include_review=True and promotes review -> done!
        win = self._window(reopened)
        win.runtime = rt

        class PromotingLedger:
            def __init__(self, root):
                self.root = Path(root)

            def reconcile(self, full=False):
                c = sqlite3.connect(db_path)
                try:
                    with c:
                        c.execute(
                            "UPDATE runs SET state='VERIFIED', report=? WHERE run_id=?",
                            (
                                json.dumps({
                                    "status": "VERIFIED",
                                    "product": str(product),
                                    "product_bytes": len(payload),
                                    "product_sha256": sha,
                                    "reasons": [],
                                }),
                                rid,
                            ),
                        )
                finally:
                    c.close()
                return {"states": {"VERIFIED": 1}, "busy": [], "faults": []}

        with (
            patch("desktop.services.Ledger", PromotingLedger),
            patch.object(W.QMessageBox, "information"),
            patch.object(W.QMessageBox, "warning"),
        ):
            win.reconcile_ledger()
            self.assertTrue(_drive(lambda: not win._reconciling))

        self.assertEqual(reopened.tasks["210"].phase, "done")
        self.assertEqual(reopened.tasks["210"].pending_check_run, "")
        self.assertIn(str(product), reopened.tasks["210"].files)

    def test_b3_recovery_needed_blocks_set_startup_and_external_side_effects(self):
        from PySide6 import QtWidgets as W

        corrupt_path = self.root / "corrupt_plan.json"
        corrupt_path.write_text("{not valid json", encoding="utf-8")
        p = Planner(corrupt_path)
        self.assertTrue(p.recovery_needed)
        win = self._window(p, offline=False)

        # 1. Settings in recovery mode must NEVER call set_startup() or update_settings().
        warnings = []

        def drive_settings(dlg):
            auto_cb = dlg.findChild(W.QCheckBox)
            self.assertFalse(auto_cb.isEnabled())
            save_btn = next(b for b in dlg.findChildren(W.QPushButton) if "保存设置" in b.text())
            self.assertFalse(save_btn.isEnabled())
            # Even if invoked programmatically, save must refuse without calling set_startup.
            save_btn.setEnabled(True)
            save_btn.click()
            return 0

        with (
            patch("desktop.dialogs.startup", side_effect=AssertionError("must not read startup in recovery")),
            patch("desktop.dialogs.set_startup", side_effect=AssertionError("must not write registry in recovery")),
            patch.object(W.QDialog, "exec", drive_settings),
            patch.object(W.QMessageBox, "warning", side_effect=lambda _p, t, m: warnings.append((t, m))),
        ):
            win.settings()
        self.assertEqual(len(warnings), 1)
        self.assertIn("无法保存设置", warnings[0][0])

        # 2. Normal mode: if update_settings fails with OSError, set_startup must NOT be called!
        p_ok = Planner(self.root / "plan_ok_order.json")
        win_ok = self._window(p_ok, offline=False)

        def drive_save_fail(dlg):
            save_btn = next(b for b in dlg.findChildren(W.QPushButton) if "保存设置" in b.text())
            save_btn.click()
            return 0

        with (
            patch("desktop.dialogs.startup", return_value=False),
            patch("desktop.dialogs.set_startup", side_effect=AssertionError("must not write startup before plan.save")),
            patch.object(p_ok, "save", side_effect=OSError("disk full")),
            patch.object(W.QDialog, "exec", drive_save_fail),
            patch.object(W.QMessageBox, "warning"),
        ):
            win_ok.settings()

        # 3. storage_dialog, reconcile_ledger, add_episode_dialog all blocked in recovery_needed.
        warnings.clear()
        with (
            patch("desktop.services.Ledger", side_effect=AssertionError("must not reconcile in recovery")),
            patch("desktop.services.inspect_storage", side_effect=AssertionError("must not inspect storage in recovery")),
            patch.object(W.QMessageBox, "warning", side_effect=lambda _p, t, m: warnings.append((t, m))),
        ):
            win.reconcile_ledger()
            win.storage_dialog()
            win.add_episode_dialog()
        self.assertEqual(len(warnings), 3)

        # 4. doctor_dialog in recovery_needed MUST stay read-only (deep=False) and disable reconcile button,
        #    while normal mode continues to pass deep=True and keep reconcile enabled.
        fake_report = {
            "summary": "ready",
            "tools_root": str(self.root),
            "tools_source": "test",
            "ok": True,
            "checks": [],
        }
        doctor_calls: list[tuple[str, dict, bool]] = []

        def record_doctor(label_tag):
            def _drive(dlg):
                btn = next(
                    b for b in dlg.findChildren(W.QPushButton) if b.text() == "账本对账与恢复"
                )
                doctor_calls[-1] = (label_tag, doctor_calls[-1][1], btn.isEnabled())
                return 0

            return _drive

        with (
            patch.object(win, "_load_p1_config", return_value={}),
            patch(
                "desktop.services.run_doctor",
                side_effect=lambda _cfg, **kw: doctor_calls.append(("recovery", kw, True)) or fake_report,
            ),
            patch.object(W.QDialog, "exec", record_doctor("recovery")),
        ):
            win.doctor_dialog()

        with (
            patch.object(win_ok, "_load_p1_config", return_value={}),
            patch(
                "desktop.services.run_doctor",
                side_effect=lambda _cfg, **kw: doctor_calls.append(("normal", kw, False)) or fake_report,
            ),
            patch.object(W.QDialog, "exec", record_doctor("normal")),
        ):
            win_ok.doctor_dialog()

        self.assertEqual(
            doctor_calls,
            [
                ("recovery", {"deep": False, "check_desktop": True}, False),
                ("normal", {"deep": True, "check_desktop": True}, True),
            ],
        )

    def test_reconcile_r2_offline_blocked(self):
        p = Planner(self.root / "plan3.json")
        win = self._window(p, offline=True)
        with (
            patch("desktop.services.Ledger", side_effect=AssertionError("must not touch ledger")),
            patch.object(win, "_load_p1_config", side_effect=AssertionError("must not load config")),
            patch.object(win, "_ledger_root", return_value=self.media),
        ):
            win.reconcile_ledger()
        self.assertFalse(win._reconciling)

    def test_reconcile_error_handling_is_safe(self):
        from PySide6 import QtWidgets as W

        p = Planner(self.root / "plan4.json")
        win = self._window(p)
        warnings = []

        class BrokenLedger:
            def __init__(self, root):
                pass

            def reconcile(self, full=False):
                raise OSError("disk unavailable")

        with (
            patch("desktop.services.Ledger", BrokenLedger),
            patch.object(W.QMessageBox, "warning", side_effect=lambda _p, t, m: warnings.append((t, m))),
        ):
            win.reconcile_ledger()
            self.assertTrue(_drive(lambda: not win._reconciling))
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0][0], "账本对账失败")
        self.assertIn("OSError", warnings[0][1])

        # Failure during on_done is also handled without crashing.
        class OkLedger:
            def __init__(self, root):
                pass

            def reconcile(self, full=False):
                return {"states": {"VERIFIED": 1}, "busy": [], "faults": []}

        warnings.clear()
        with (
            patch("desktop.services.Ledger", OkLedger),
            patch.object(W.QMessageBox, "information"),
            patch.object(W.QMessageBox, "warning", side_effect=lambda _p, t, m: warnings.append((t, m))),
        ):
            win.reconcile_ledger(on_done=Mock(side_effect=RuntimeError("ui boom")))
            self.assertTrue(_drive(lambda: not win._reconciling))
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0][0], "账本对账后刷新失败")

    def test_storage_and_doctor_dialogs_expose_new_buttons(self):
        from PySide6 import QtGui as G
        from PySide6 import QtWidgets as W

        p = Planner(self.root / "plan5.json")
        win = self._window(p)
        info = {
            "media_root": str(self.media),
            "ledger_status": "ok",
            "verified_bytes": 0,
            "active_bytes": 0,
            "reclaimable_bytes": 0,
            "free_bytes": 1024**3,
            "retention_note": "note",
            "candidates": [],
        }
        opened = []
        calls = []

        def drive_storage(dlg):
            texts = {b.text(): b for b in dlg.findChildren(W.QPushButton)}
            self.assertIn("刷新列表", texts)
            self.assertIn("账本对账与恢复", texts)
            self.assertIn("打开媒体根目录", texts)
            with patch(
                "desktop.services.inspect_storage", side_effect=lambda root: calls.append(root) or dict(info)
            ) as insp, patch.object(
                win, "reconcile_ledger", side_effect=lambda parent=None, on_done=None: calls.append(("rec", parent, on_done))
            ), patch.object(G.QDesktopServices, "openUrl", side_effect=lambda url: opened.append(url.toString())):
                texts["刷新列表"].click()
                self.assertEqual(len(calls), 1)
                texts["账本对账与恢复"].click()
                texts["打开媒体根目录"].click()
                insp.assert_called()
            return 0

        with (
            patch.object(win, "_load_p1_config", return_value={"paths": {"media_root": str(self.media)}}),
            patch.object(W.QDialog, "exec", drive_storage),
        ):
            win.storage_dialog()
        # Parent is the dialog; on_done is callable.
        rec_call = next(c for c in calls if isinstance(c, tuple) and c[0] == "rec")
        self.assertIsNotNone(rec_call[1])
        self.assertTrue(callable(rec_call[2]))
        self.assertTrue(opened and opened[0].startswith("file:"))

        report = {
            "summary": "ready",
            "tools_root": str(self.root),
            "tools_source": "test",
            "ok": True,
            "checks": [{"status": "ok", "name": "x", "detail": "y", "hint": ""}],
        }
        doctor_calls = []

        def drive_doctor(dlg):
            btn = next(b for b in dlg.findChildren(W.QPushButton) if b.text() == "账本对账与恢复")
            with patch.object(
                win,
                "reconcile_ledger",
                side_effect=lambda parent=None, on_done=None: doctor_calls.append((parent, on_done)),
            ):
                btn.click()
            return 0

        with (
            patch.object(win, "_load_p1_config", return_value={}),
            patch("desktop.services.run_doctor", return_value=report),
            patch.object(W.QDialog, "exec", drive_doctor),
        ):
            win.doctor_dialog()
        self.assertEqual(len(doctor_calls), 1)

    def test_reconcile_closing_parent_dialog_mid_flight_is_safe(self):
        from PySide6 import QtWidgets as W

        p = Planner(self.root / "plan_closed.json")
        win = self._window(p)
        started = threading.Event()
        release = threading.Event()

        class SlowLedger:
            def __init__(self, root):
                pass

            def reconcile(self, full=False):
                started.set()
                release.wait(timeout=3.0)
                return {"states": {"VERIFIED": 1}, "busy": [], "faults": []}

        on_done = Mock()
        msg_parents = []
        dlg = W.QDialog(win)
        with (
            patch("desktop.services.Ledger", SlowLedger),
            patch.object(
                W.QMessageBox,
                "information",
                side_effect=lambda parent_arg, t, m: msg_parents.append((parent_arg, t, m)),
            ),
        ):
            win.reconcile_ledger(parent=dlg, on_done=on_done)
            self.assertTrue(started.wait(timeout=2.0))
            dlg.reject()
            dlg.deleteLater()
            release.set()
            self.assertTrue(_drive(lambda: not win._reconciling))

        # on_done must be skipped for closed dialog; QMessageBox falls back to win.
        on_done.assert_not_called()
        self.assertEqual(len(msg_parents), 1)
        self.assertIs(msg_parents[0][0], win)

    def test_reconcile_thread_start_failure_and_window_close_cleanup(self):
        from PySide6 import QtWidgets as W

        p = Planner(self.root / "plan_thr_fail.json")
        win = self._window(p)
        warnings = []
        with (
            patch("desktop.dialogs.threading.Thread.start", side_effect=RuntimeError("thread limit")),
            patch.object(W.QMessageBox, "warning", side_effect=lambda _p, t, m: warnings.append((t, m))),
        ):
            win.reconcile_ledger()
        self.assertFalse(win._reconciling)
        self.assertIsNone(win._reconcile_timer)
        self.assertIsNone(W.QApplication.overrideCursor())
        self.assertEqual(len(warnings), 1)
        self.assertIn("RuntimeError", warnings[0][1])

        # Closing main window mid-reconcile stops timer and restores WaitCursor cleanly.
        started = threading.Event()
        release = threading.Event()

        class SlowLedger:
            def __init__(self, root):
                pass

            def reconcile(self, full=False):
                started.set()
                release.wait(timeout=3.0)
                return {"states": {}, "busy": [], "faults": []}

        win2 = self._window(Planner(self.root / "plan_win_close.json"))
        with (
            patch("desktop.services.Ledger", SlowLedger),
            patch.object(W.QMessageBox, "information", side_effect=AssertionError("must not show after close")),
        ):
            win2.reconcile_ledger()
            self.assertTrue(started.wait(timeout=2.0))
            win2.quitting = True
            win2.close()
            self.assertFalse(win2._reconciling)
            self.assertIsNone(win2._reconcile_timer)
            self.assertIsNone(W.QApplication.overrideCursor())
            release.set()
            _drive(lambda: False, timeout=0.1)


class P02EpisodeRefTests(unittest.TestCase):
    GID = base64.b64encode(b"Episode-18304").decode("ascii")
    GID_UNPADDED = GID.rstrip("=")

    def test_parse_episode_ref_valid_forms(self):
        for raw in (
            "18304",
            f" {self.GID} ",
            self.GID_UNPADDED,
            "https://natslive.jp/episodes/18304",
            "https://natslive.jp/episodes/18304/",
            "https://natslive.jp:443/episodes/18304",
            "http://natslive.jp:80/episodes/18304",
            "https://www.natslive.jp/episodes/18304?foo=1#bar",
            "http://natslive.jp/episodes/18304/?a=b#c",
        ):
            with self.subTest(raw=raw):
                eid, gid = parse_episode_ref(raw)
                self.assertEqual(eid, "18304")
                self.assertEqual(gid, self.GID)

    def test_parse_episode_ref_rejects_invalid_forms(self):
        non_episode = base64.b64encode(b"User-12345").decode("ascii")
        leading_zero_gid = base64.b64encode(b"Episode-01").decode("ascii")
        bad_inputs = [
            "",
            "   ",
            "0",
            "-1",
            "01",
            "1234567890123456",
            "18304\n",
            "18304\x85",
            "18\u0000304",
            "\n",
            "https://evil.com/episodes/18304",
            "https://natslive.jp.evil.com/episodes/18304",
            "https://nat\u017flive.jp/episodes/18304",
            "https://user@natslive.jp/episodes/18304",
            "https://natslive.jp:8443/episodes/18304",
            "https://natslive.jp:80/episodes/18304",
            "http://natslive.jp:443/episodes/18304",
            "https://natslive.jp/programs/18304",
            "https://natslive.jp/episodes/../18304",
            "https://natslive.jp/episodes/0",
            "https://natslive.jp/episodes/",
            "ftp://natslive.jp/episodes/18304",
            "javascript://natslive.jp/episodes/18304",
            non_episode,
            leading_zero_gid,
            self.GID_UNPADDED + "===",
            "!!!not-base64!!!",
            "Episode-18304",
        ]
        for raw in bad_inputs:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    parse_episode_ref(raw)
        with self.assertRaises(ValueError):
            parse_episode_ref(None)  # type: ignore[arg-type]


class P02LookupTests(unittest.TestCase):
    GID = base64.b64encode(b"Episode-18304").decode("ascii")

    def test_lookup_episode_normalizes_cameras_times_and_ended_vs_live(self):
        captured = []

        class Client:
            def __init__(self, node):
                self.node = node

            def _graphql(self, query, variables=None):
                captured.append((query, variables))
                return 200, {"data": {"node": self.node}}

        # 1. Active on-air episode (endedAt is None) -> has_live=True, ep.live=True.
        live_node = {
            "id": self.GID,
            "title": "在播标题",
            "startsAt": "2026-01-01T10:00:00+09:00",
            "startedAt": "2026-01-01T10:05:00+09:00",
            "endedAt": None,
            "liveStreamings": [
                {"streamingType": "main", "streamingUrl": "https://x/a"},
                {"streamingType": "secondary", "streamingUrl": "https://x/b"},
                {"streamingType": "empty", "streamingUrl": ""},
            ],
            "archiveStreamings": [],
        }
        res = lookup_episode(Client(live_node), "18304")
        self.assertEqual(captured[0][0], EPISODE_LOOKUP_QUERY)
        self.assertEqual(captured[0][1], {"episodeId": self.GID})
        self.assertEqual(res["live_cameras"], ["main", "secondary"])
        self.assertEqual(res["archive_cameras"], [])
        self.assertTrue(res["has_live"])
        self.assertFalse(res["has_archive"])
        ep = res["episode"]
        self.assertEqual(ep.eid, "18304")
        self.assertEqual(ep.gid, self.GID)
        self.assertEqual(ep.title, "在播标题")
        self.assertTrue(ep.live)
        from desktop.source import LIVE_ESTIMATE_SECONDS, stamp

        self.assertEqual(ep.start, stamp("2026-01-01T10:05:00+09:00"))
        self.assertEqual(ep.end, ep.start + LIVE_ESTIMATE_SECONDS)

        # 2. Ended episode with stale liveStreamings URLs AND unpadded server node.id:
        #    must NOT be treated as live, must preserve exact server node.id for backend ownership
        #    matching (B1), and auto mode must route to VOD backup (not live dispatch).
        ended_node = {
            "id": self.GID.rstrip("="),
            "title": "已结束标题",
            "startsAt": "2026-01-01T10:00:00+09:00",
            "startedAt": "2026-01-01T10:05:00+09:00",
            "endedAt": "2026-01-01T11:30:00+09:00",
            "liveStreamings": [
                {"streamingType": "main", "streamingUrl": "https://x/stale-live"},
            ],
            "archiveStreamings": [
                {"streamingType": "Main", "streamingUrl": "https://x/c"},
                {"streamingType": "sub_cam", "streamingUrl": "   "},
            ],
        }
        with patch("desktop.source.time.time", return_value=stamp("2026-01-01T12:00:00+09:00")):
            res_ended = lookup_episode(Client(ended_node), "18304")
        self.assertFalse(res_ended["has_live"])
        self.assertTrue(res_ended["has_archive"])
        self.assertEqual(res_ended["archive_cameras"], ["main"])
        ep_ended = res_ended["episode"]
        self.assertFalse(ep_ended.live)
        self.assertEqual(ep_ended.gid, self.GID.rstrip("="))
        self.assertEqual(ep_ended.end, stamp("2026-01-01T11:30:00+09:00"))

        # B1 end-to-end through REAL recorder.source.SourceClient:
        # lookup_episode -> resolve_archive -> list_archive_cameras must all succeed for BOTH
        # padded and unpadded server node.id, and reject mismatched node.id.
        from recorder.source import SourceClient, SourceConfig

        for server_id in (self.GID, self.GID.rstrip("=")):
            with self.subTest(server_id=server_id):
                def transport(_url, _headers, _body, sid=server_id):
                    return 200, {
                        "data": {
                            "node": {
                                "id": sid,
                                "title": "回放验证",
                                "startedAt": "2026-01-01T10:00:00+09:00",
                                "endedAt": "2026-01-01T11:00:00+09:00",
                                "liveStreamings": [],
                                "archiveStreamings": [
                                    {"id": "1", "streamingType": "main", "streamingUrl": "https://cdn/main.m3u8"},
                                    {"id": "2", "streamingType": "sub", "streamingUrl": "https://cdn/sub.m3u8"},
                                ],
                            }
                        }
                    }, {}

                real_client = SourceClient(
                    SourceConfig(graphql_url="https://api.test/gql", rest_base="https://api.test"),
                    transport=transport,
                )
                with patch("desktop.source.time.time", return_value=stamp("2026-01-01T12:00:00+09:00")):
                    looked = lookup_episode(real_client, "18304")
                ep_real = looked["episode"]
                self.assertEqual(ep_real.gid, server_id)
                desc = real_client.resolve_archive(ep_real.gid, "main")
                self.assertEqual(desc.url, "https://cdn/main.m3u8")
                self.assertEqual(real_client.list_archive_cameras(ep_real.gid), ["main", "sub"])

        with tempfile.TemporaryDirectory() as td:
            p = Planner(Path(td) / "plan.json")
            t_now = stamp("2026-01-01T12:00:00+09:00")
            p.update([], t_now)
            touched = p.add_manual_episode(ep_ended, mode="auto", now=t_now)
            self.assertEqual(touched, ["18304"])
            self.assertEqual(p.tasks["18304"].phase, "backup")
            self.assertTrue(p.tasks["18304"].manual_replay)
            self.assertEqual(p.tick(t_now, 2), [("vod", "18304")])

    def test_lookup_episode_time_fallbacks_and_no_archive(self):
        from desktop.source import LIVE_ESTIMATE_SECONDS, stamp

        class Client:
            def __init__(self, node):
                self.node = node
                self.gid = P02LookupTests.GID

            def _graphql(self, query, variables=None):
                return 200, {"data": {"node": self.node}}

        node = {
            "id": self.GID,
            "title": "A",
            "startsAt": "2026-01-01T10:00:00+09:00",
            "liveStreamings": [],
            "archiveStreamings": [],
        }
        res = lookup_episode(Client(node), self.GID)
        self.assertFalse(res["has_live"])
        self.assertFalse(res["has_archive"])
        start = stamp("2026-01-01T10:00:00+09:00")
        self.assertEqual(res["episode"].start, start)
        self.assertEqual(res["episode"].end, start + LIVE_ESTIMATE_SECONDS)

        node2 = {
            "id": self.GID,
            "title": "",
            "endedAt": "2026-01-01T11:00:00+09:00",
            "liveStreamings": None,
            "archiveStreamings": [{"streamingType": "main", "streamingUrl": "u"}],
        }
        res2 = lookup_episode(Client(node2), self.GID)
        end = stamp("2026-01-01T11:00:00+09:00")
        self.assertEqual(res2["episode"].end, end)
        self.assertEqual(res2["episode"].start, end - LIVE_ESTIMATE_SECONDS)
        self.assertEqual(res2["episode"].title, "标题待公布")

        node3 = {"id": self.GID, "title": "B"}
        before = int(time.time())
        res3 = lookup_episode(Client(node3), self.GID)
        after = int(time.time())
        self.assertGreaterEqual(res3["episode"].start, before)
        self.assertLessEqual(res3["episode"].start, after)
        self.assertEqual(res3["episode"].end, res3["episode"].start + LIVE_ESTIMATE_SECONDS)

        # Abnormal timestamps (0, millisecond epoch) fall back safely and remain renderable.
        from desktop.window import local

        for bad_ended in (0, -100, 1767225600000, float("inf")):
            with self.subTest(bad_ended=bad_ended):
                node_bad = {"id": self.GID, "title": "BadTs", "endedAt": bad_ended}
                res_bad = lookup_episode(Client(node_bad), self.GID)
                self.assertTrue(local(res_bad["episode"].start))
                self.assertTrue(local(res_bad["episode"].end))

    def test_lookup_episode_rejects_errors_and_mismatched_owner(self):
        class Client:
            def __init__(self, response):
                self.response = response

            def _graphql(self, query, variables=None):
                return self.response

        gid = self.GID
        bad_responses = [
            (500, {"data": {"node": {"id": gid}}}),
            (200, {"errors": [{"message": "boom"}], "data": {"node": {"id": gid}}}),
            (200, {"data": {"node": {"id": "RXBpc29kZS0xMDA"}}}),
            (200, {"data": {"node": None}}),
            (200, {"data": {}}),
            (200, "not-a-dict"),
            (200, {}),
        ]
        for response in bad_responses:
            with self.subTest(response=response):
                with self.assertRaisesRegex(RuntimeError, "未找到对应场次或返回归属不匹配"):
                    lookup_episode(Client(response), "18304")


class P02PlannerManualEpisodeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.plan_path = self.root / "plan.json"
        self.p = Planner(self.plan_path)

    def test_auto_live_adds_wait_and_preserves_existing_metadata(self):
        old = _make_episode("300", series="旧系列", cast="旧出演", description="旧简介")
        self.p.update([old], NOW)
        new_ep = _make_episode(
            "300", live=True, title="新标题", series="", cast="新出演", description=""
        )
        touched = self.p.add_manual_episode(new_ep, mode="auto", cameras="both")
        self.assertEqual(sorted(touched), ["300", "300::secondary"])
        self.assertEqual(self.p.episodes["300"].title, "新标题")
        self.assertEqual(self.p.episodes["300"].series, "旧系列")
        self.assertEqual(self.p.episodes["300"].cast, "新出演")
        self.assertEqual(self.p.episodes["300"].description, "旧简介")
        self.assertIn("300", self.p.air)
        self.assertNotIn("300", self.p.upcoming)
        for tk in ("300", "300::secondary"):
            task = self.p.tasks[tk]
            self.assertEqual(task.phase, "wait")
            self.assertEqual(task.camera, "secondary" if "::" in tk else "main")
            self.assertEqual(task.version, 1)
        self.assertEqual(Planner(self.plan_path).tasks["300::secondary"].phase, "wait")

    def test_auto_ended_creates_backup_replay_and_live_mode_upcoming(self):
        ended = _make_episode("301", live=False)
        touched = self.p.add_manual_episode(ended, mode="auto", important=True, cameras="secondary")
        self.assertEqual(touched, ["301::secondary"])
        task = self.p.tasks["301::secondary"]
        self.assertEqual(task.phase, "backup")
        self.assertEqual(task.after, 0)
        self.assertEqual(task.retries, 0)
        self.assertEqual(task.camera_retries, 0)
        self.assertTrue(task.manual_replay)
        self.assertEqual(task.replay, "yes")
        self.assertTrue(task.important)
        self.assertEqual(task.detail, "已手动添加历史回放补录")

        self.p.add_manual_episode(ended, mode="live", replay="no", cameras="main")
        self.assertIn("301", self.p.upcoming)
        self.assertEqual(self.p.tasks["301"].phase, "wait")
        self.assertEqual(self.p.tasks["301"].replay, "no")

        # Explicit vod on an on-air episode still queues VOD replay.
        live = _make_episode("302", live=True)
        touched = self.p.add_manual_episode(live, mode="vod", cameras="main")
        self.assertEqual(touched, ["302"])
        t = self.p.tasks["302"]
        self.assertEqual(t.phase, "backup")
        self.assertTrue(t.manual_replay)
        self.assertEqual(t.replay, "yes")

        # Future scheduled episode in auto mode books upcoming live reservation (not immediate VOD).
        future = _make_episode("303", live=False, start=NOW + 7200, end=NOW + 10800)
        touched_future = self.p.add_manual_episode(future, mode="auto", cameras="main", now=NOW)
        self.assertEqual(touched_future, ["303"])
        self.assertIn("303", self.p.upcoming)
        self.assertNotIn("303", self.p.air)
        self.assertEqual(self.p.tasks["303"].phase, "wait")
        self.assertFalse(self.p.tasks["303"].manual_replay)

    def test_does_not_break_active_or_done_and_revives_cancelled(self):
        from desktop.core import Task

        p = self.p
        p.episodes["400"] = _make_episode("400", live=True)
        p.tasks["400"] = Task(phase="live", camera="main", active_run="a" * 32, version=5)
        p.tasks["400::secondary"] = Task(phase="cancelled", camera="secondary", detail="old", version=2)
        p.episodes["401"] = _make_episode("401", live=True)
        p.tasks["401"] = Task(phase="done", camera="main", files=["f.ts"], version=9)
        p.episodes["402"] = _make_episode("402", live=False)
        p.tasks["402"] = Task(phase="failed", camera="main", detail="bad", version=4)
        p.tasks["402::secondary"] = Task(phase="review", camera="secondary", detail="bad", version=3)
        p.episodes["403"] = _make_episode("403", live=False)
        p.tasks["403"] = Task(phase="vod", camera="main", active_run="b" * 32, version=7)

        touched_live = p.add_manual_episode(
            _make_episode("400", live=True), mode="live", cameras="both"
        )
        self.assertEqual(touched_live, ["400::secondary"])
        self.assertEqual(p.tasks["400"].phase, "live")
        self.assertEqual(p.tasks["400"].active_run, "a" * 32)
        self.assertEqual(p.tasks["400"].version, 5)
        self.assertEqual(p.tasks["400::secondary"].phase, "wait")
        self.assertEqual(p.tasks["400::secondary"].detail, "")
        self.assertEqual(p.tasks["400::secondary"].version, 3)

        touched_done = p.add_manual_episode(
            _make_episode("401", live=True), mode="live", cameras="main"
        )
        self.assertEqual(touched_done, [])
        self.assertEqual(p.tasks["401"].phase, "done")
        self.assertEqual(p.tasks["401"].files, ["f.ts"])
        self.assertEqual(p.tasks["401"].version, 9)

        touched_vod = p.add_manual_episode(
            _make_episode("402", live=False), mode="vod", cameras="both"
        )
        self.assertEqual(sorted(touched_vod), ["402", "402::secondary"])
        for tk in touched_vod:
            self.assertEqual(p.tasks[tk].phase, "backup")
            self.assertTrue(p.tasks[tk].manual_replay)

        touched_vod_active = p.add_manual_episode(
            _make_episode("403", live=False), mode="vod", cameras="main"
        )
        self.assertEqual(touched_vod_active, [])
        self.assertEqual(p.tasks["403"].phase, "vod")
        self.assertEqual(p.tasks["403"].active_run, "b" * 32)

        # Unreconciled R10 pending_check_run tasks must not be overwritten before ledger check.
        p.episodes["404"] = _make_episode("404", live=False)
        p.tasks["404"] = Task(
            phase="backup", pending_check_run="c" * 32, pending_check_mode="live", camera="main", version=3
        )
        touched_pending = p.add_manual_episode(
            _make_episode("404", live=False), mode="vod", cameras="main"
        )
        self.assertEqual(touched_pending, [])
        self.assertEqual(p.tasks["404"].pending_check_run, "c" * 32)
        self.assertEqual(p.tasks["404"].version, 3)

        # H2: Re-adding a protected active live task with stale ended episode data must NOT
        # mutate episodes, air/upcoming, notices, or break subsequent INTERRUPTED live reconnect.
        from desktop.core import Result

        p2 = Planner(self.root / "plan_h2.json")
        p2.follows.append("测试出演")
        live_ep = _make_episode("450", live=True, title="原直播", cast="测试出演", start=NOW - 10, end=NOW + 3600)
        p2.update([live_ep], NOW)
        p2.book("450", replay="yes")
        self.assertEqual(p2.tick(NOW, 2), [("live", "450")])
        snap_before = p2._snapshot_state()
        stale_ended = _make_episode("450", live=False, title="过期标题", start=NOW - 10, end=NOW - 1)
        self.assertEqual(p2.add_manual_episode(stale_ended, mode="auto", cameras="main", now=NOW), [])
        self.assertEqual(p2._snapshot_state(), snap_before)
        self.assertIn("450", p2.air)
        p2.finish("450", Result("INTERRUPTED", "断线"), NOW + 5)
        self.assertEqual(p2.tasks["450"].phase, "wait")

        # Dual-camera H2: adding secondary while main is live must still keep main's fresh air fact.
        p3 = Planner(self.root / "plan_h2_dual.json")
        p3.update([live_ep], NOW)
        p3.book("450", replay="yes")
        self.assertEqual(p3.tick(NOW, 2), [("live", "450")])
        touched_dual = p3.add_manual_episode(stale_ended, mode="vod", cameras="both", now=NOW)
        self.assertEqual(touched_dual, ["450::secondary"])
        self.assertIn("450", p3.air)
        self.assertTrue(p3.episodes["450"].live)
        p3.finish("450", Result("INTERRUPTED", "断线"), NOW + 5)
        self.assertEqual(p3.tasks["450"].phase, "wait")

        # Reverse H2: when fresh schedule ALREADY ended the episode while main is still live,
        # adding secondary with stale live=True must NOT resurrect Episode.live or air!
        p4 = Planner(self.root / "plan_h2_reverse.json")
        p4.update([live_ep], NOW)
        p4.book("450", replay="yes")
        self.assertEqual(p4.tick(NOW, 2), [("live", "450")])
        p4.update([], NOW + 1)
        self.assertEqual(p4.air, set())
        self.assertFalse(p4.episodes["450"].live)
        stale_live = _make_episode("450", live=True, title="过期在播", start=NOW - 10, end=NOW + 3600)
        touched_rev = p4.add_manual_episode(stale_live, mode="auto", cameras="both", now=NOW + 2)
        self.assertEqual(touched_rev, ["450::secondary"])
        self.assertEqual(p4.air, set())
        self.assertFalse(p4.episodes["450"].live)
        p4.finish("450", Result("INTERRUPTED", "断线"), NOW + 5)
        self.assertEqual(p4.tasks["450"].phase, "backup")
        self.assertNotIn(("live", "450"), p4.tick(NOW + 6, 2))

    def test_validation_and_atomic_rollback(self):
        p = self.p
        ep = _make_episode("500", live=True)
        snap_empty = p._snapshot_state()
        for kwargs in (
            {"mode": "bad"},
            {"replay": "maybe"},
            {"cameras": "all"},
            {"important": 1},
            {"now": "bad"},
            {"now": True},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    p.add_manual_episode(ep, **kwargs)
                self.assertEqual(p._snapshot_state(), snap_empty)
        self.assertNotIn("500", p.episodes)
        self.assertEqual(p.tasks, {})
        for bad_eid in ("", "0", "01", "bad/id", "18304::secondary"):
            with self.subTest(bad_eid=bad_eid):
                with self.assertRaises(ValueError):
                    p.add_manual_episode(_make_episode(bad_eid, live=True))
                self.assertEqual(p._snapshot_state(), snap_empty)
        for bad_ts in (-3600, 0, 1767225600000):
            with self.subTest(bad_ts=bad_ts):
                with self.assertRaises(ValueError):
                    p.add_manual_episode(_make_episode("500", start=bad_ts))
                self.assertEqual(p._snapshot_state(), snap_empty)
                with self.assertRaises(ValueError):
                    p.add_manual_episode(_make_episode("500", end=bad_ts))
                self.assertEqual(p._snapshot_state(), snap_empty)
        with self.assertRaises(ValueError):
            p.add_manual_episode(_make_episode("500", start="bad"))  # type: ignore[arg-type]
        self.assertEqual(p._snapshot_state(), snap_empty)
        with self.assertRaises(ValueError):
            p.add_manual_episode("not-episode")  # type: ignore[arg-type]
        self.assertEqual(p._snapshot_state(), snap_empty)

        before_text = p.path.read_text(encoding="utf-8") if p.path.exists() else ""
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.add_manual_episode(ep, mode="live", cameras="both")
        self.assertNotIn("500", p.episodes)
        self.assertNotIn("500", p.tasks)
        self.assertNotIn("500::secondary", p.tasks)
        self.assertNotIn("500", p.air)
        self.assertNotIn("500", p.upcoming)
        after_text = p.path.read_text(encoding="utf-8") if p.path.exists() else ""
        self.assertEqual(before_text, after_text)

        # Rollback also restores versions of an existing task.
        p.episodes["501"] = _make_episode("501", live=False)
        from desktop.core import Task

        p.tasks["501"] = Task(phase="cancelled", camera="main", version=2)
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.add_manual_episode(_make_episode("501", live=False), mode="vod")
        self.assertEqual(p.tasks["501"].phase, "cancelled")
        self.assertEqual(p.tasks["501"].version, 2)
        self.assertFalse(p.tasks["501"].manual_replay)


class P02WindowAddDialogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    def _offline_window(self):
        from PySide6 import QtWidgets as W
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        p = Planner(self.root / "plan.json")
        win = Window(p, offline=True)
        self.addCleanup(_close_window, win)
        return win, p

    def test_offline_blocks_button_and_dialog(self):
        win, _p = self._offline_window()
        self.assertFalse(win.add_ep_btn.isEnabled())
        self.assertEqual(win.add_ep_btn.text(), "按场次号添加…")
        with patch("desktop.dialogs.lookup_episode", side_effect=AssertionError("offline must not query")):
            win.add_episode_dialog()
        self.assertIsNone(win.runtime)

    def test_dialog_query_then_add_end_to_end(self):
        from PySide6 import QtWidgets as W

        win, p = self._offline_window()
        win.offline = False
        cfg = {"paths": {"media_root": str(self.root / "media")}}
        runtime = SimpleNamespace(
            client=object(),
            cfg=cfg,
            meter=SimpleNamespace(root=self.root / "media", max_concurrent=2),
            next_fetch=100,
            folders={},
            running={},
            live_alerts={},
        )
        win.runtime = runtime
        ep = _make_episode("600", live=False, title="回放场次", start=NOW - 7200, end=NOW - 3600)
        lookup_result = {
            "episode": ep,
            "has_live": False,
            "has_archive": True,
            "live_cameras": [],
            "archive_cameras": ["main", "secondary"],
        }
        queries = []

        def fake_lookup(client, raw):
            queries.append(raw)
            time.sleep(0.03)
            return lookup_result

        seen = {}

        def drive(dlg):
            edit = dlg.findChild(W.QLineEdit)
            edit.setText("600")
            buttons = {b.text(): b for b in dlg.findChildren(W.QPushButton)}
            self.assertIn("查询场次", buttons)
            self.assertIn("添加到队列", buttons)
            combos = dlg.findChildren(W.QComboBox)
            self.assertEqual(len(combos), 2)
            # First combo is camera, second is mode.
            combos[0].setCurrentIndex(1)
            combos[1].setCurrentIndex(0)
            buttons["查询场次"].click()
            self.assertTrue(
                _drive(lambda: "回放场次" in "".join(lbl.text() for lbl in dlg.findChildren(W.QLabel)))
            )
            labels = [lbl.text() for lbl in dlg.findChildren(W.QLabel)]
            self.assertTrue(any("可补录回放" in text for text in labels))
            self.assertTrue(any("secondary" in text for text in labels))
            buttons["添加到队列"].click()
            seen["accepted"] = True
            return 0

        with (
            patch("desktop.dialogs.lookup_episode", side_effect=fake_lookup),
            patch.object(W.QDialog, "exec", drive),
            patch.object(W.QMessageBox, "warning", side_effect=lambda *a: self.fail(f"unexpected warning {a}")),
        ):
            win.add_episode_dialog()

        self.assertEqual(queries, ["600"])
        self.assertEqual(runtime.next_fetch, 0)
        self.assertEqual(p.episodes["600"].title, "回放场次")
        self.assertIn("600", p.tasks)
        self.assertIn("600::secondary", p.tasks)
        self.assertEqual(p.tasks["600"].phase, "backup")
        self.assertEqual(p.tasks["600::secondary"].phase, "backup")
        self.assertEqual(win.mode, 1)
        self.assertEqual(win.key, "600")

    def test_dialog_add_without_query_queries_first(self):
        from PySide6 import QtWidgets as W

        win, p = self._offline_window()
        win.offline = False
        runtime = SimpleNamespace(
            client=object(),
            cfg={"paths": {"media_root": str(self.root / "media")}},
            meter=SimpleNamespace(root=self.root / "media", max_concurrent=2),
            next_fetch=50,
            folders={},
            running={},
            live_alerts={},
        )
        win.runtime = runtime
        ep = _make_episode("601", live=True, title="直播场次", start=NOW - 30, end=NOW + 3600)
        result = {
            "episode": ep,
            "has_live": True,
            "has_archive": False,
            "live_cameras": ["main"],
            "archive_cameras": [],
        }
        calls = []

        def fake_lookup(client, raw):
            calls.append(raw)
            return result

        def drive(dlg):
            edit = dlg.findChild(W.QLineEdit)
            edit.setText("https://natslive.jp/episodes/601")
            buttons = {b.text(): b for b in dlg.findChildren(W.QPushButton)}
            combos = dlg.findChildren(W.QComboBox)
            combos[0].setCurrentIndex(0)
            combos[1].setCurrentIndex(0)
            buttons["添加到队列"].click()
            self.assertTrue(_drive(lambda: "601" in p.episodes))
            return 0

        with (
            patch("desktop.dialogs.lookup_episode", side_effect=fake_lookup),
            patch.object(W.QDialog, "exec", drive),
            patch.object(W.QMessageBox, "warning", side_effect=lambda *a: self.fail(f"unexpected warning {a}")),
        ):
            win.add_episode_dialog()
        self.assertEqual(calls, ["https://natslive.jp/episodes/601"])
        self.assertIn("601", p.air)
        self.assertEqual(p.tasks["601"].phase, "wait")
        self.assertEqual(runtime.next_fetch, 0)

    def test_dialog_handles_lookup_and_save_errors(self):
        from PySide6 import QtWidgets as W

        win, p = self._offline_window()
        win.offline = False
        win.runtime = SimpleNamespace(
            client=object(),
            cfg={"paths": {"media_root": str(self.root / "media")}},
            meter=SimpleNamespace(root=self.root / "media", max_concurrent=2),
            next_fetch=10,
            folders={},
            running={},
            live_alerts={},
        )
        warnings = []

        def drive(dlg):
            edit = dlg.findChild(W.QLineEdit)
            edit.setText("999")
            buttons = {b.text(): b for b in dlg.findChildren(W.QPushButton)}
            buttons["查询场次"].click()
            self.assertTrue(
                _drive(lambda: any("查询失败" in lbl.text() for lbl in dlg.findChildren(W.QLabel)))
            )
            return 0

        with (
            patch("desktop.dialogs.lookup_episode", side_effect=RuntimeError("未找到对应场次或返回归属不匹配")),
            patch.object(W.QDialog, "exec", drive),
            patch.object(W.QMessageBox, "warning", side_effect=lambda _p, t, m: warnings.append((t, m))),
        ):
            win.add_episode_dialog()
        self.assertEqual(warnings[0][0], "查询失败")
        self.assertIn("未找到对应场次", warnings[0][1])

        # Save OSError during add is reported clearly.
        ep = _make_episode("602", live=False)
        result = {
            "episode": ep,
            "has_live": False,
            "has_archive": True,
            "live_cameras": [],
            "archive_cameras": ["main"],
        }
        warnings.clear()

        def drive2(dlg):
            edit = dlg.findChild(W.QLineEdit)
            edit.setText("602")
            buttons = {b.text(): b for b in dlg.findChildren(W.QPushButton)}
            buttons["查询场次"].click()
            self.assertTrue(
                _drive(lambda: any("测试场次 602" in lbl.text() for lbl in dlg.findChildren(W.QLabel)))
            )
            with patch.object(p, "save", side_effect=OSError("disk full")):
                buttons["添加到队列"].click()
            return 0

        with (
            patch("desktop.dialogs.lookup_episode", return_value=result),
            patch.object(W.QDialog, "exec", drive2),
            patch.object(W.QMessageBox, "warning", side_effect=lambda _p, t, m: warnings.append((t, m))),
        ):
            win.add_episode_dialog()
        self.assertEqual(warnings[0][0], "添加失败")
        self.assertIn("disk full", warnings[0][1])
        self.assertNotIn("602", p.episodes)

    def test_dialog_thread_start_failure_and_close_mid_lookup_cleanup(self):
        from PySide6 import QtCore as C
        from PySide6 import QtWidgets as W

        win, _p = self._offline_window()
        win.offline = False
        win.runtime = SimpleNamespace(
            client=object(),
            cfg={"paths": {"media_root": str(self.root / "media")}},
            meter=SimpleNamespace(root=self.root / "media", max_concurrent=2),
            next_fetch=10,
            folders={},
            running={},
            live_alerts={},
        )
        warnings = []
        btn_states = []

        def drive_start_fail(dlg):
            edit = dlg.findChild(W.QLineEdit)
            edit.setText("603")
            buttons = {b.text(): b for b in dlg.findChildren(W.QPushButton)}
            timers = dlg.findChildren(C.QTimer)
            buttons["查询场次"].click()
            btn_states.append((
                buttons["查询场次"].isEnabled(),
                buttons["添加到队列"].isEnabled(),
                edit.isEnabled(),
                any(t.isActive() for t in timers),
            ))
            return 0

        with (
            patch("desktop.dialogs.threading.Thread.start", side_effect=RuntimeError("thread limit")),
            patch.object(W.QDialog, "exec", drive_start_fail),
            patch.object(W.QMessageBox, "warning", side_effect=lambda _p, t, m: warnings.append((t, m))),
        ):
            win.add_episode_dialog()
        self.assertEqual(btn_states, [(True, True, True, False)])
        self.assertEqual(len(warnings), 1)
        self.assertIn("RuntimeError", warnings[0][1])

        # Closing dialog mid-lookup must stop QTimer immediately and ignore late results.
        started = threading.Event()
        release = threading.Event()
        timer_after_close = []

        def slow_lookup(_client, _raw):
            started.set()
            release.wait(timeout=3.0)
            return {
                "episode": _make_episode("604", live=False),
                "has_live": False,
                "has_archive": True,
                "live_cameras": [],
                "archive_cameras": ["main"],
            }

        def drive_close_mid(dlg):
            edit = dlg.findChild(W.QLineEdit)
            edit.setText("604")
            buttons = {b.text(): b for b in dlg.findChildren(W.QPushButton)}
            timers = dlg.findChildren(C.QTimer)
            buttons["查询场次"].click()
            self.assertTrue(started.wait(timeout=2.0))
            dlg.reject()
            timer_after_close.append(any(t.isActive() for t in timers))
            release.set()
            _drive(lambda: False, timeout=0.1)
            return 0

        with (
            patch("desktop.dialogs.lookup_episode", side_effect=slow_lookup),
            patch.object(W.QDialog, "exec", drive_close_mid),
            patch.object(W.QMessageBox, "warning", side_effect=AssertionError("no warning after close")),
        ):
            win.add_episode_dialog()
        self.assertEqual(timer_after_close, [False])

    def test_dialog_cache_does_not_bypass_control_char_validation(self):
        from PySide6 import QtWidgets as W

        win, p = self._offline_window()
        win.offline = False
        win.runtime = SimpleNamespace(
            client=object(),
            cfg={"paths": {"media_root": str(self.root / "media")}},
            meter=SimpleNamespace(root=self.root / "media", max_concurrent=2),
            next_fetch=10,
            folders={},
            running={},
            live_alerts={},
        )
        ep = _make_episode("605", live=False, title="缓存检查")
        queries = []
        warnings = []

        def fake_lookup(_client, raw):
            queries.append(raw)
            parse_episode_ref(raw)
            return {
                "episode": ep,
                "has_live": False,
                "has_archive": True,
                "live_cameras": [],
                "archive_cameras": ["main"],
            }

        def drive(dlg):
            edit = dlg.findChild(W.QLineEdit)
            buttons = {b.text(): b for b in dlg.findChildren(W.QPushButton)}
            edit.setText("605")
            buttons["查询场次"].click()
            self.assertTrue(
                _drive(lambda: any("缓存检查" in lbl.text() for lbl in dlg.findChildren(W.QLabel)))
            )
            # Append C1 NEL control char: must NOT hit cache; must re-validate and fail.
            edit.setText("605\x85")
            buttons["添加到队列"].click()
            self.assertTrue(_drive(lambda: len(warnings) == 1))
            return 0

        with (
            patch("desktop.dialogs.lookup_episode", side_effect=fake_lookup),
            patch.object(W.QDialog, "exec", drive),
            patch.object(W.QMessageBox, "warning", side_effect=lambda _p, t, m: warnings.append((t, m))),
        ):
            win.add_episode_dialog()
        self.assertEqual(queries, ["605", "605\x85"])
        self.assertEqual(warnings[0][0], "查询失败")
        self.assertNotIn("605", p.episodes)


class P03MaxConcurrentPlannerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.plan_path = self.root / "plan.json"

    def test_planner_legacy_compat_boundaries_and_rejects_bad_values(self):
        legacy = {
            "version": 1,
            "stay": True,
            "follows": ["旧关注"],
            "episodes": {},
            "tasks": {},
            "updated": 1_700_000_000,
        }
        self.plan_path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        p = Planner(self.plan_path)
        self.assertFalse(p.recovery_needed)
        self.assertIsNone(p.max_concurrent)
        self.assertTrue(p.stay)

        for boundary in (1, 8, 3):
            p.update_settings(False, ["出演者A"], max_concurrent=boundary)
            self.assertEqual(p.max_concurrent, boundary)
            reloaded = Planner(self.plan_path)
            self.assertFalse(reloaded.recovery_needed)
            self.assertEqual(reloaded.max_concurrent, boundary)

        for bad in (0, 9, -1, True, False, 2.5, "4"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    reloaded.update_settings(True, ["坏值"], max_concurrent=bad)
        self.assertFalse(reloaded.stay)
        self.assertEqual(reloaded.follows, ["出演者A"])
        self.assertEqual(reloaded.max_concurrent, 3)

        for corrupt_val in (True, False, 2.5, "4", 0, 9, -1, [2], {"v": 2}):
            raw = json.loads(self.plan_path.read_text(encoding="utf-8"))
            raw["max_concurrent"] = corrupt_val
            corrupt_path = self.root / f"corrupt_{type(corrupt_val).__name__}_{corrupt_val}.json"
            corrupt_path.write_text(json.dumps(raw), encoding="utf-8")
            corrupt = Planner(corrupt_path)
            self.assertTrue(corrupt.recovery_needed, f"expected recovery_needed for {corrupt_val!r}")

    def test_update_settings_atomic_rolls_back_all_four_fields(self):
        p = Planner(self.plan_path)
        p.update_settings(False, ["旧"], download_threads=2, max_concurrent=4)
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.update_settings(True, ["新"], download_threads=7, max_concurrent=8)
        self.assertFalse(p.stay)
        self.assertEqual(p.follows, ["旧"])
        self.assertEqual(p.download_threads, 2)
        self.assertEqual(p.max_concurrent, 4)
        self.assertEqual(Planner(self.plan_path).max_concurrent, 4)

        # Invalid max_concurrent with a DIFFERENT valid download_threads must NOT partially mutate download_threads.
        with self.assertRaises(ValueError):
            p.update_settings(True, ["新"], download_threads=7, max_concurrent=9)
        self.assertFalse(p.stay)
        self.assertEqual(p.follows, ["旧"])
        self.assertEqual(p.download_threads, 2)
        self.assertEqual(p.max_concurrent, 4)

        # M1: Invalid stay or follows must fail before mutating ANY of the 4 fields.
        for bad_stay, bad_follows in (
            (1, ["新"]),
            ("yes", ["新"]),
            (True, None),
            (True, "不是列表"),
            (True, ["合法", 123]),
        ):
            with self.subTest(bad_stay=bad_stay, bad_follows=bad_follows):
                with self.assertRaises(ValueError):
                    p.update_settings(bad_stay, bad_follows, download_threads=7, max_concurrent=6)
                self.assertFalse(p.stay)
                self.assertEqual(p.follows, ["旧"])
                self.assertEqual(p.download_threads, 2)
                self.assertEqual(p.max_concurrent, 4)


class P03RuntimeMaxConcurrentTests(unittest.TestCase):
    NOW = NOW

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.plan_path = self.root / "plan.json"

    def _register(self, p, eids, live=True):
        eps = [
            _make_episode(eid, live=live, start=self.NOW - 10, end=self.NOW + 3600)
            for eid in eids
        ]
        p.update(eps, self.NOW)
        for eid in eids:
            p.book(eid)

    def test_step_syncs_meter_capacity_and_clamps_slots(self):
        p = Planner(self.plan_path)
        self._register(p, ["700", "701", "702"])
        base_cfg = {"supervisor": {"max_concurrent": 2}}
        meter = Mock()
        meter.root = self.media
        meter.max_concurrent = 2
        meter.measure.return_value = (5, "ok")
        rt = Runtime(p, base_cfg, None, Power(), meter)
        with patch("desktop.runtime.background", side_effect=lambda *a, **k: None):
            rt.step(self.NOW)
        # Default cfg max_concurrent=2 -> only 2 of 3 tasks dispatched.
        self.assertEqual(len(rt.running), 2)
        self.assertEqual(meter.max_concurrent, 2)

        # Plan override raises capacity to 3 dynamically.
        p.update_settings(False, [], max_concurrent=3)
        meter.measure.return_value = (5, "ok")
        with patch("desktop.runtime.background", side_effect=lambda *a, **k: None):
            rt.step(self.NOW + 1)
        self.assertEqual(len(rt.running), 3)
        self.assertEqual(meter.max_concurrent, 3)
        # No task was stopped by the setting change.
        self.assertFalse(any(ev.is_set() for ev in rt.running.values()))

        # Plan override 1 clamps slots down to 1 for new dispatches.
        p2 = Planner(self.root / "plan2.json")
        self._register(p2, ["710", "711"])
        p2.update_settings(False, [], max_concurrent=1)
        meter2 = Mock()
        meter2.root = self.media
        meter2.measure.return_value = (5, "ok")
        rt2 = Runtime(p2, {"supervisor": {"max_concurrent": 8}}, None, Power(), meter2)
        with patch("desktop.runtime.background", side_effect=lambda *a, **k: None):
            rt2.step(self.NOW)
        self.assertEqual(len(rt2.running), 1)
        self.assertEqual(meter2.max_concurrent, 1)

    def test_effective_max_concurrent_validation_clamps_cfg(self):
        p = Planner(self.plan_path)
        rt = Runtime(p, {"supervisor": {"max_concurrent": 99}}, None, Power(), Mock())
        self.assertEqual(rt._effective_max_concurrent(), 32)
        rt = Runtime(p, {"supervisor": {"max_concurrent": 0}}, None, Power(), Mock())
        self.assertEqual(rt._effective_max_concurrent(), 1)
        rt = Runtime(p, {"supervisor": {"max_concurrent": "bad"}}, None, Power(), Mock())
        self.assertEqual(rt._effective_max_concurrent(), 2)
        rt = Runtime(p, {"supervisor": {"max_concurrent": True}}, None, Power(), Mock())
        self.assertEqual(rt._effective_max_concurrent(), 2)
        rt = Runtime(p, {"supervisor": {"max_concurrent": False}}, None, Power(), Mock())
        self.assertEqual(rt._effective_max_concurrent(), 2)
        rt = Runtime(p, {}, None, Power(), Mock())
        self.assertEqual(rt._effective_max_concurrent(), 2)
        p.max_concurrent = 6
        rt.p = p
        self.assertEqual(rt._effective_max_concurrent(), 6)

    def test_dispatch_snapshot_isolates_base_cfg_and_inflight_task(self):
        p = Planner(self.plan_path)
        self._register(p, ["720"])
        p.update_settings(False, [], max_concurrent=3)
        base_cfg = {
            "paths": {"media_root": str(self.media)},
            "supervisor": {"max_concurrent": 2, "streamlink_segment_threads": 1},
        }
        meter = Mock()
        meter.root = self.media
        meter.measure.return_value = (4, "ok")
        rt = Runtime(p, base_cfg, None, Power(), meter)
        deferred = []
        captured = []

        def fake_record(ep_arg, rk, sl, st, cf, cl, nt, on_event=None):
            captured.append((ep_arg.eid, cf))
            return None

        def defer_bg(events, topic, k, fn, *args):
            if topic == "finish":
                deferred.append((k, fn, args))

        with (
            patch("desktop.runtime.record", side_effect=fake_record),
            patch("desktop.runtime.background", side_effect=defer_bg),
        ):
            rt.step(self.NOW)
            self.assertEqual(len(deferred), 1)
            # Task already dispatched is still running and unaffected by setting change.
            self.assertEqual(len(rt.running), 1)
            p.update_settings(False, [], max_concurrent=4)
            p.update(
                [
                    _make_episode("720", live=True, start=self.NOW - 10, end=self.NOW + 3600),
                    _make_episode("721", live=True, start=self.NOW - 10, end=self.NOW + 3600),
                ],
                self.NOW + 1,
            )
            p.book("721")
            rt.step(self.NOW + 1)
            self.assertEqual(len(deferred), 2)
            self.assertFalse(any(ev.is_set() for ev in rt.running.values()))
            for _k, fn, args in deferred:
                fn(*args)

        self.assertEqual(len(captured), 2)
        first_cfg = captured[0][1]
        second_cfg = captured[1][1]
        self.assertEqual(first_cfg["supervisor"]["max_concurrent"], 3)
        self.assertEqual(second_cfg["supervisor"]["max_concurrent"], 4)
        # Base config dict and nested supervisor are untouched.
        self.assertEqual(base_cfg["supervisor"]["max_concurrent"], 2)
        self.assertEqual(base_cfg["supervisor"]["streamlink_segment_threads"], 1)
        self.assertIsNot(captured[0][1], base_cfg)
        self.assertIsNot(first_cfg["supervisor"], base_cfg["supervisor"])

    def test_effective_cfg_injects_max_concurrent_without_thread_override(self):
        p = Planner(self.plan_path)
        eps = [_make_episode("730", live=True, start=self.NOW - 10, end=self.NOW + 3600)]
        p.update(eps, self.NOW)
        p.book("730")
        p.max_concurrent = 5
        base_cfg = {"supervisor": {"max_concurrent": 2}}
        meter = Mock()
        meter.root = self.media
        meter.measure.return_value = (5, "ok")
        rt = Runtime(p, base_cfg, None, Power(), meter)
        captured = []

        def fake_record(ep_arg, rk, sl, st, cf, cl, nt, on_event=None):
            captured.append(cf)
            return None

        deferred = []

        def defer_bg(events, topic, k, fn, *args):
            if topic == "finish":
                deferred.append((fn, args))

        with (
            patch("desktop.runtime.record", side_effect=fake_record),
            patch("desktop.runtime.background", side_effect=defer_bg),
        ):
            rt.step(self.NOW)
            self.assertEqual(len(deferred), 1)
            fn, args = deferred[0]
            fn(*args)
        self.assertEqual(captured[0]["supervisor"]["max_concurrent"], 5)
        self.assertEqual(base_cfg["supervisor"]["max_concurrent"], 2)
        self.assertNotIn("streamlink_segment_threads", captured[0]["supervisor"])


class P03WindowSettingsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    def _prod_window(self, p):
        from PySide6 import QtWidgets as W
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        with (
            patch.object(Window, "install_tray"),
            patch.object(Window, "reload"),
            patch("desktop.dialogs.startup", return_value=False),
        ):
            win = Window(p, offline=False)
        self.addCleanup(_close_window, win)
        return win

    def test_settings_offline_never_loads_config_and_saves_max_concurrent(self):
        from PySide6 import QtWidgets as W
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        plan_path = self.root / "plan_off.json"
        p = Planner(plan_path)
        win = Window(p, offline=True)
        self.addCleanup(win.close)
        seen = []

        def drive(dlg):
            spins = dlg.findChildren(W.QSpinBox)
            self.assertEqual(len(spins), 2)
            threads_spin, conc_spin = spins
            seen.append(
                (
                    (threads_spin.minimum(), threads_spin.maximum(), threads_spin.value()),
                    (conc_spin.minimum(), conc_spin.maximum(), conc_spin.value(), conc_spin.suffix()),
                )
            )
            threads_spin.setValue(4)
            conc_spin.setValue(3)
            save_btn = next(b for b in dlg.findChildren(W.QPushButton) if "保存设置" in b.text())
            save_btn.click()
            return 0

        with (
            patch.object(win, "_load_p1_config") as load_config,
            patch.object(W.QDialog, "exec", drive),
            patch("desktop.dialogs.set_startup"),
        ):
            win.settings()
        load_config.assert_not_called()
        self.assertEqual(seen, [((1, 10, 1), (1, 8, 2, " 路"))])
        self.assertEqual(p.download_threads, 4)
        self.assertEqual(p.max_concurrent, 3)
        reloaded = Planner(plan_path)
        self.assertEqual(reloaded.max_concurrent, 3)
        self.assertEqual(reloaded.download_threads, 4)

    def test_settings_production_reads_cfg_and_falls_back_to_two(self):
        from PySide6 import QtWidgets as W

        p = Planner(self.root / "plan_prod.json")
        win = self._prod_window(p)
        values = []

        def drive(dlg):
            spins = dlg.findChildren(W.QSpinBox)
            self.assertEqual(len(spins), 2)
            values.append((spins[0].value(), spins[1].value()))
            return 0

        cases = [
            ({"supervisor": {"streamlink_segment_threads": 2, "max_concurrent": 5}}, (2, 5)),
            ({"supervisor": {"max_concurrent": 8}}, (1, 8)),
            ({"supervisor": {"max_concurrent": "5"}}, (1, 2)),
            ({"supervisor": {"max_concurrent": 9}}, (1, 2)),
            ({"supervisor": {"max_concurrent": 0}}, (1, 2)),
            ({"supervisor": {"max_concurrent": True}}, (1, 2)),
            ({"supervisor": "not-a-dict"}, (1, 2)),
            ({"supervisor": {"streamlink_segment_threads": 3, "max_concurrent": 4}}, (3, 4)),
        ]
        with patch.object(W.QDialog, "exec", drive), patch("desktop.dialogs.set_startup"):
            for cfg, _expected in cases:
                with patch.object(win, "_load_p1_config", return_value=cfg):
                    win.settings()
            with patch.object(win, "_load_p1_config", side_effect=ValueError("corrupt toml")):
                win.settings()
            with patch.object(win, "_load_p1_config", side_effect=OSError("missing toml")):
                win.settings()
        expected = [item[1] for item in cases] + [(1, 2), (1, 2)]
        self.assertEqual(values, expected)

        # Plan override takes precedence over cfg without calling _load_p1_config.
        p2 = Planner(self.root / "plan_prod2.json")
        p2.update_settings(
            False, [], max_concurrent=6, download_threads=3, max_runtime_s=7200
        )
        win2 = self._prod_window(p2)
        called = []
        seen = []

        def drive2(dlg):
            spins = dlg.findChildren(W.QSpinBox)
            seen.append((spins[0].value(), spins[1].value()))
            return 0

        with (
            patch.object(win2, "_load_p1_config", side_effect=lambda: called.append(1) or {}),
            patch.object(W.QDialog, "exec", drive2),
            patch("desktop.dialogs.set_startup"),
        ):
            win2.settings()
        self.assertEqual(seen, [(3, 6)])
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
