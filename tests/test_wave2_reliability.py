"""Wave 2 P0/P1 reliability & recovery regression tests (R10, R4, R7, R3)."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop.core import Episode, Planner
from desktop.runtime import Meter, Power, Runtime
from recorder import cli
from recorder.credential import CredentialError, CredentialErrorKind, describe_credential_error, setup_auth_state
from recorder.ledger import Ledger
from recorder.storage import reclaim_runs
from recorder.util import StorageError
from tests._qt_helpers import destroy_window


class R4OfflineOverwriteLockTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_locked_recheck_blocks_concurrent_unverified_overwrite(self):
        auth = self.root / "private_inputs" / "auth_state.json"
        import recorder.credential as cred_mod

        orig_inspect = cred_mod.inspect_auth_file
        injected = {"done": False}

        def interleave_verified_save(path, *args, **kwargs):
            res = orig_inspect(path, *args, **kwargs)
            if not injected["done"] and res["status"] == "missing":
                injected["done"] = True
                auth.parent.mkdir(parents=True, exist_ok=True)
                auth.write_text(
                    json.dumps({
                        "refresh_token": "rt_verified_bbbbbbbbbbbb",
                        "api_key": "AIzaSyVerifiedByProcessB01",
                        "id_token": "",
                        "id_token_exp": 0.0,
                        "id_token_iat": 0.0,
                        "obtained_at": 100.0,
                    }),
                    encoding="utf-8",
                )
            return res

        with patch.object(cred_mod, "inspect_auth_file", side_effect=interleave_verified_save):
            with self.assertRaises(CredentialError) as ctx:
                setup_auth_state(
                    auth,
                    "https://securetoken.invalid/v1/token",
                    refresh_token="rt_unverified_aaaaaaaaaa",
                    api_key="AIzaSyUnverifiedProcessA01",
                    verify=False,
                    force=False,
                )
        self.assertEqual(ctx.exception.kind, CredentialErrorKind.INVALID_STATE)
        saved = json.loads(auth.read_text(encoding="utf-8"))
        self.assertEqual(saved["refresh_token"], "rt_verified_bbbbbbbbbbbb")


class R7AuthSaveErrorHandlingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_mkdir_disk_full_and_replace_errors_become_credential_errors_preserving_old_file(self):
        auth = self.root / "private_inputs" / "auth_state.json"
        setup_auth_state(
            auth,
            "https://securetoken.invalid/v1/token",
            refresh_token="rt_old_1111111111111111",
            api_key="AIzaSyOldValidKey00000001",
            verify=False,
        )
        old_text = auth.read_text(encoding="utf-8")

        with patch.object(Path, "mkdir", side_effect=PermissionError("denied")):
            with self.assertRaises(CredentialError) as ctx1:
                setup_auth_state(
                    auth,
                    "https://securetoken.invalid/v1/token",
                    refresh_token="rt_new_2222222222222222",
                    api_key="AIzaSyNewValidKey00000002",
                    verify=False,
                    force=True,
                )
        self.assertEqual(ctx1.exception.kind, CredentialErrorKind.TRANSIENT)
        self.assertIn("无权", describe_credential_error(ctx1.exception))
        self.assertEqual(auth.read_text(encoding="utf-8"), old_text)

        with patch("recorder.credential.write_json_atomic", side_effect=StorageError("DISK_FULL", str(auth), "enospc")):
            with self.assertRaises(CredentialError) as ctx2:
                setup_auth_state(
                    auth,
                    "https://securetoken.invalid/v1/token",
                    refresh_token="rt_new_2222222222222222",
                    api_key="AIzaSyNewValidKey00000002",
                    verify=False,
                    force=True,
                )
        self.assertIn("磁盘空间不足", describe_credential_error(ctx2.exception))
        self.assertEqual(auth.read_text(encoding="utf-8"), old_text)

        with patch("recorder.util.os.replace", side_effect=OSError(5, "replace failed")):
            with self.assertRaises(CredentialError) as ctx3:
                setup_auth_state(
                    auth,
                    "https://securetoken.invalid/v1/token",
                    refresh_token="rt_new_2222222222222222",
                    api_key="AIzaSyNewValidKey00000002",
                    verify=False,
                    force=True,
                )
        self.assertIn("原有凭据未被修改", describe_credential_error(ctx3.exception))
        self.assertEqual(auth.read_text(encoding="utf-8"), old_text)

    def test_desktop_auth_wizard_displays_credential_and_storage_errors_and_stays_retryable(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        auth = self.root / "private_inputs" / "auth_state.json"
        cfg = {
            "paths": {"auth_state": str(auth), "media_root": str(self.root / "media")},
            "credential": {"securetoken_url": "https://securetoken.invalid/v1/token"},
        }
        p = Planner(self.root / "plan.json")
        win = Window(p, offline=False)
        self.addCleanup(destroy_window, win)

        for injected_exc, expected_substr in (
            (CredentialError(CredentialErrorKind.TRANSIENT, "auth_state save failed: DISK_FULL"), "磁盘空间不足"),
            (StorageError("WRITE_FAILED", str(auth), "io"), "WRITE_FAILED"),
            (OSError("raw io error"), "OSError"),
        ):
            observed = {"hint": "", "accepted": False, "retry_enabled": False}

            # noqa: B023 - exc is bound via the default argument; observed is
            # rebound each iteration and read before the next one starts.
            def drive_dialog(dlg, exc=injected_exc):  # noqa: B023
                edits = dlg.findChildren(W.QLineEdit)
                edits[1].setText("rt_retry_111111111111111")
                edits[2].setText("AIzaSyRetryTestKey0000001")
                for cb in dlg.findChildren(W.QCheckBox):
                    cb.setChecked(True)
                save_btn = next(b for b in dlg.findChildren(W.QPushButton) if "验证并保存" in b.text())
                with patch("desktop.services.setup_auth_state", side_effect=exc):
                    save_btn.click()
                alerts = [lbl.text() for lbl in dlg.findChildren(W.QLabel) if lbl.objectName() == "alert" and lbl.text()]
                observed["hint"] = alerts[0] if alerts else ""  # noqa: B023
                observed["retry_enabled"] = save_btn.isEnabled()  # noqa: B023
                observed["accepted"] = dlg.result() == W.QDialog.Accepted  # noqa: B023
                return 0

            with patch.object(win, "_load_p1_config", return_value=cfg), \
                 patch.object(W.QDialog, "exec", drive_dialog):
                win.auth_setup()

            self.assertIn(expected_substr, observed["hint"])
            self.assertNotIn(str(self.root), observed["hint"])
            self.assertTrue(observed["retry_enabled"])
            self.assertFalse(observed["accepted"])


class R3PartialReclaimReportingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.media = self.root / "media"
        self.ledger = Ledger(self.media)

    def _seed_failed(self, rid: str, dirs: list[tuple[str, int]]):
        req = {"episode": "300", "mode": "live", "camera": "main", "quality": "best"}
        work = self.media / "runs" / rid
        for name, size in dirs:
            d = work / name
            d.mkdir(parents=True, exist_ok=True)
            (d / "capture.ts").write_bytes(b"x" * size)
        (work / "verify.json").write_text("{}", encoding="utf-8")
        with self.ledger.connection() as db:
            db.execute(
                "INSERT INTO runs(run_id,target,mode,request,started,state,report,changed,dirty) VALUES(?,?,?,?,?,?,?,?,?)",
                (rid, f"live:{rid[:6]}", "live", json.dumps(req), "2026-12-21T00:00:00Z", "FATAL", "{}", "2026-12-21T00:00:00Z", 0),
            )

    def test_partial_reclaim_reports_moved_failed_remaining_bytes_and_cli_exit_1(self):
        rid = "1" * 32
        self._seed_failed(rid, [("a000", 4096), ("a001", 8192), ("a002", 2048)])
        cfg_path = self.root / "config.toml"
        cfg_path.write_text(
            f'[paths]\nmedia_root = "{self.media.as_posix()}"\n'
            f'auth_state = "{(self.root / "auth.json").as_posix()}"\n',
            encoding="utf-8",
        )

        def fail_on_a001(path: Path) -> None:
            if path.name == "a001":
                raise OSError("locked")
            shutil.rmtree(path)

        out = io.StringIO()
        with patch("recorder.storage._move_to_trash", side_effect=fail_on_a001), contextlib.redirect_stdout(out):
            rc = cli.main(["--config", str(cfg_path), "reclaim", "--run-id", rid, "--execute"])
        self.assertEqual(rc, 1)
        res = json.loads(out.getvalue())
        self.assertFalse(res["ok"])
        self.assertEqual(res["reclaimed_ids"], [])
        self.assertEqual(res["partial_ids"], [rid])
        self.assertEqual(res["reclaimed_bytes"], 4096)
        self.assertIn(rid, res["skipped"])
        det = res["details"][rid]
        self.assertEqual(det["moved_dirs"], ["a000"])
        self.assertEqual(det["moved_bytes"], 4096)
        self.assertEqual(det["failed_dir"], "a001")
        self.assertEqual(det["remaining_dirs"], ["a001", "a002"])
        self.assertFalse((self.media / "runs" / rid / "a000").exists())
        self.assertTrue((self.media / "runs" / rid / "a001").is_dir())
        self.assertTrue((self.media / "runs" / rid / "a002").is_dir())

    def test_desktop_storage_dialog_reports_partial_and_zero_moved_honestly(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        rid_ok = "2" * 32
        rid_part = "3" * 32
        rid_zero = "4" * 32
        self._seed_failed(rid_ok, [("a000", 4096)])
        self._seed_failed(rid_part, [("a000", 4096), ("a001", 8192)])
        self._seed_failed(rid_zero, [("a000", 4096)])

        p = Planner(self.root / "plan.json")
        win = Window(p, offline=False)
        self.addCleanup(destroy_window, win)
        cfg = {"paths": {"media_root": str(self.media)}}

        # 1. Partial batch
        warnings: list[tuple[str, str]] = []
        infos: list[tuple[str, str]] = []

        def fake_partial(_root, rids, confirm=False):
            return reclaim_runs(
                self.media,
                rids,
                confirm=confirm,
                trash_fn=lambda path: (_ for _ in ()).throw(OSError("busy")) if path.name == "a001" else shutil.rmtree(path),
            )

        def drive_select(target_rids, reclaim_fn):
            def _exec(dlg):
                lst = dlg.findChild(W.QListWidget)
                for i in range(lst.count()):
                    if lst.item(i).data(0x0100) in target_rids:
                        lst.item(i).setSelected(True)
                btn = next(b for b in dlg.findChildren(W.QPushButton) if "回收所选" in b.text())
                with patch.object(W.QMessageBox, "question", return_value=W.QMessageBox.Yes), \
                     patch.object(W.QMessageBox, "warning", side_effect=lambda _p, t, m: warnings.append((t, m))), \
                     patch.object(W.QMessageBox, "information", side_effect=lambda _p, t, m: infos.append((t, m))), \
                     patch("desktop.services.reclaim_runs", side_effect=reclaim_fn):
                    btn.click()
                return 0
            return _exec

        with patch.object(win, "_load_p1_config", return_value=cfg), \
             patch.object(W.QDialog, "exec", drive_select({rid_ok, rid_part}, fake_partial)):
            win.storage_dialog()

        self.assertEqual(infos, [])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0][0], "部分回收完成")
        self.assertIn("部分移出 1 项", warnings[0][1])
        self.assertIn("a000", warnings[0][1])
        self.assertIn("a001", warnings[0][1])
        self.assertNotIn("均未被移走", warnings[0][1])

        # 2. Zero-moved branch
        warnings.clear()

        def fake_zero(_root, rids, confirm=False):
            return reclaim_runs(
                self.media,
                rids,
                confirm=confirm,
                trash_fn=lambda _path: (_ for _ in ()).throw(OSError("trash denied")),
            )

        with patch.object(win, "_load_p1_config", return_value=cfg), \
             patch.object(W.QDialog, "exec", drive_select({rid_zero}, fake_zero)):
            win.storage_dialog()

        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0][0], "未执行回收")
        self.assertIn("所选原片目录均未被移走", warnings[0][1])


class R10RestartLedgerReconcileTests(unittest.TestCase):
    NOW = 1_700_000_000

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.media = self.root / "media"
        self.plan_path = self.root / "plan.json"
        self.ep = Episode("18326", "测试直播", "", "出演者A", "", self.NOW - 3600, self.NOW - 100, gid="RXBpc29kZS0xODMyNg==")

    def _seed_crashed_plan(
        self,
        active_rid: str,
        *,
        phase: str = "live",
        older_runs: list[str] | None = None,
        older_files: list[str] | None = None,
    ) -> None:
        p = Planner(self.plan_path)
        p.update([self.ep], self.NOW - 4000)
        p.book("18326", replay="yes")
        t = p.tasks["18326"]
        t.phase = phase
        t.runs = list(older_runs or [])
        t.files = list(older_files or [])
        if active_rid:
            t.runs.append(active_rid)
            t.active_run = active_rid
        p.save()

    def _seed_ledger_row(
        self,
        rid: str,
        state: str,
        *,
        mode: str = "live",
        episode: str = "18326",
        target: str | None = None,
        verified_bytes: bytes | None = None,
        report: dict | None = None,
    ) -> Path | None:
        ledger = Ledger(self.media)
        req = {"episode": episode, "mode": mode, "camera": "main", "quality": "best"}
        work = self.media / "runs" / rid
        (work / "a000").mkdir(parents=True, exist_ok=True)
        (work / "a000" / "capture.ts").write_bytes(b"raw" * 1000)
        vfile = None
        rep = dict(report or {})
        if verified_bytes is not None:
            vdir = self.media / "verified"
            vdir.mkdir(parents=True, exist_ok=True)
            vfile = vdir / f"{rid}.ts"
            vfile.write_bytes(verified_bytes)
            rep.setdefault("status", state)
            rep.setdefault("product", str(vfile))
            rep.setdefault("product_bytes", len(verified_bytes))
            rep.setdefault("product_sha256", hashlib.sha256(verified_bytes).hexdigest())
        tgt = target or f"{mode}:{episode}:main:best"
        with ledger.connection() as db:
            db.execute(
                "INSERT INTO runs(run_id,target,mode,request,started,state,report,changed,dirty) VALUES(?,?,?,?,?,?,?,?,?)",
                (rid, tgt, mode, json.dumps(req), "2026-12-21T00:00:00Z", state, json.dumps(rep), "2026-12-21T00:00:00Z", 0),
            )
        return vfile

    def test_case1_current_run_verified_restores_done_via_runtime_step_with_zero_dispatch(self):
        rid = "a" * 32
        vfile = self._seed_ledger_row(rid, "VERIFIED", verified_bytes=b"V" * 4096)
        self._seed_crashed_plan(rid, phase="live")

        # Second restart before reconcile preserves pending_check_run
        reopened1 = Planner(self.plan_path)
        self.assertEqual(reopened1.tasks["18326"].pending_check_run, rid)
        reopened2 = Planner(self.plan_path)
        self.assertEqual(reopened2.tasks["18326"].pending_check_run, rid)

        # Runtime.__init__ + step() reconciles before tick() and dispatches zero recordings
        reopened2.update([], self.NOW)
        rt = Runtime(reopened2, {"paths": {"media_root": str(self.media)}}, None, Power(), Meter(self.media, max_concurrent=2))
        with patch("desktop.runtime.record", side_effect=AssertionError("must not dispatch")):
            rt.step(self.NOW)
        t = reopened2.tasks["18326"]
        self.assertEqual(t.phase, "done")
        self.assertIn(str(vfile), t.files)
        self.assertEqual(rt.running, {})

    def test_case2_corrupted_missing_zero_symlink_lost_and_publishing_all_enter_review(self):
        for tag, setup_fn in (
            ("corrupt", lambda rid: self._seed_ledger_row(rid, "VERIFIED", verified_bytes=b"V" * 4096).write_bytes(b"X" * 4096)),
            ("zero", lambda rid: self._seed_ledger_row(rid, "VERIFIED", verified_bytes=b"V" * 4096).write_bytes(b"")),
            ("missing_file", lambda rid: self._seed_ledger_row(rid, "VERIFIED", verified_bytes=b"V" * 4096).unlink()),
            ("lost", lambda rid: self._seed_ledger_row(rid, "LOST", verified_bytes=None, report={"status": "LOST"})),
            ("publishing", lambda rid: self._seed_ledger_row(rid, "PUBLISHING", verified_bytes=None, report={"status": "PUBLISHING"})),
        ):
            with self.subTest(case=tag):
                shutil.rmtree(self.media, ignore_errors=True)
                self.plan_path.unlink(missing_ok=True)
                rid = ("b" * 31) + str(len(tag) % 10)
                setup_fn(rid)
                self._seed_crashed_plan(rid)
                reopened = Planner(self.plan_path)
                reopened.reconcile_recovered(self.media)
                t = reopened.tasks["18326"]
                self.assertEqual(t.phase, "review")
                reopened.update([], self.NOW)
                self.assertEqual(reopened.tick(self.NOW, 2), [])

        # Symlink verified artifact rejected
        shutil.rmtree(self.media, ignore_errors=True)
        self.plan_path.unlink(missing_ok=True)
        rid_sym = "7" * 32
        vfile = self._seed_ledger_row(rid_sym, "VERIFIED", verified_bytes=b"S" * 4096)
        self._seed_crashed_plan(rid_sym)
        reopened = Planner(self.plan_path)
        orig_is_symlink = Path.is_symlink
        with patch.object(Path, "is_symlink", side_effect=lambda self_p: self_p == vfile or orig_is_symlink(self_p), autospec=True):
            reopened.reconcile_recovered(self.media)
        self.assertEqual(reopened.tasks["18326"].phase, "review")

    def test_case3_only_older_run_verified_does_not_mark_current_failed_run_done(self):
        old_rid = "c" * 32
        new_rid = "d" * 32
        old_vfile = self._seed_ledger_row(old_rid, "VERIFIED", verified_bytes=b"O" * 4096)
        self._seed_ledger_row(new_rid, "FATAL", verified_bytes=None, report={"status": "FATAL"})
        self._seed_crashed_plan(new_rid, older_runs=[old_rid], older_files=[str(old_vfile)])

        reopened = Planner(self.plan_path)
        reopened.reconcile_recovered(self.media)
        t = reopened.tasks["18326"]
        self.assertEqual(t.phase, "wait")
        self.assertEqual(t.pending_check_run, "")

    def test_case4_unreadable_unavailable_and_missing_row_fail_closed_to_review(self):
        # 4a. Unreadable DB
        rid1 = "e" * 32
        (self.media / ".natslive").mkdir(parents=True, exist_ok=True)
        (self.media / ".natslive" / "recorder.sqlite").write_bytes(b"corrupt sqlite bytes")
        self._seed_crashed_plan(rid1)
        p1 = Planner(self.plan_path)
        p1.reconcile_recovered(self.media)
        self.assertEqual(p1.tasks["18326"].phase, "review")
        self.assertIn("不可读", p1.tasks["18326"].detail)

        # 4b. Unavailable (no DB at all)
        shutil.rmtree(self.media, ignore_errors=True)
        self.plan_path.unlink(missing_ok=True)
        rid2 = "1" * 32
        self._seed_crashed_plan(rid2)
        p2 = Planner(self.plan_path)
        p2.reconcile_recovered(self.media)
        self.assertEqual(p2.tasks["18326"].phase, "review")
        self.assertIn("不可用", p2.tasks["18326"].detail)

        # 4c. Empty DB (row missing)
        shutil.rmtree(self.media, ignore_errors=True)
        self.plan_path.unlink(missing_ok=True)
        Ledger(self.media)  # creates empty valid DB
        rid3 = "2" * 32
        self._seed_crashed_plan(rid3)
        p3 = Planner(self.plan_path)
        p3.reconcile_recovered(self.media)
        self.assertEqual(p3.tasks["18326"].phase, "review")
        self.assertIn("未找到匹配", p3.tasks["18326"].detail)

    def test_already_complete_origin_binding_valid_vs_cross_episode_mismatch(self):
        # Valid VOD ALREADY_COMPLETE reusing same target
        orig_rid = "3" * 32
        alias_rid = "4" * 32
        data = b"M" * 4096
        sha = hashlib.sha256(data).hexdigest()
        same_target = "vod:RXBpc29kZS0xODMyNg==:main:best"
        vfile = self._seed_ledger_row(orig_rid, "VERIFIED", mode="vod", episode=self.ep.gid, target=same_target, verified_bytes=data)
        self._seed_ledger_row(
            alias_rid,
            "ALREADY_COMPLETE",
            mode="vod",
            episode=self.ep.gid,
            target=same_target,
            verified_bytes=None,
            report={"status": "ALREADY_COMPLETE", "reused_run": orig_rid, "product": str(vfile), "product_bytes": len(data), "product_sha256": sha},
        )
        self._seed_crashed_plan(alias_rid, phase="vod")
        p_ok = Planner(self.plan_path)
        self.assertEqual(p_ok.tasks["18326"].phase, "backup")
        self.assertEqual(p_ok.tasks["18326"].pending_check_mode, "vod")
        p_ok.reconcile_recovered(self.media)
        self.assertEqual(p_ok.tasks["18326"].phase, "done")
        self.assertIn(str(vfile), p_ok.tasks["18326"].files)

        # Cross-episode forged ALREADY_COMPLETE pointing to episode 99999 origin -> MUST enter review!
        shutil.rmtree(self.media, ignore_errors=True)
        self.plan_path.unlink(missing_ok=True)
        other_rid = "5" * 32
        bad_alias = "6" * 32
        other_vfile = self._seed_ledger_row(other_rid, "VERIFIED", mode="vod", episode="99999", target="vod:99999:main:best", verified_bytes=data)
        self._seed_ledger_row(
            bad_alias,
            "ALREADY_COMPLETE",
            mode="vod",
            episode=self.ep.gid,
            target=same_target,
            verified_bytes=None,
            report={"status": "ALREADY_COMPLETE", "reused_run": other_rid, "product": str(other_vfile), "product_bytes": len(data), "product_sha256": sha},
        )
        self._seed_crashed_plan(bad_alias, phase="vod")
        p_bad = Planner(self.plan_path)
        p_bad.reconcile_recovered(self.media)
        self.assertEqual(p_bad.tasks["18326"].phase, "review")
        self.assertNotIn(str(other_vfile), p_bad.tasks["18326"].files)

    def test_cancel_clears_pending_and_reconcile_never_resurrects_cancelled_task(self):
        rid = "8" * 32
        self._seed_ledger_row(rid, "VERIFIED", verified_bytes=b"V" * 4096)
        self._seed_crashed_plan(rid, phase="live")

        p = Planner(self.plan_path)
        self.assertEqual(p.tasks["18326"].pending_check_run, rid)
        self.assertTrue(p.cancel("18326"))
        self.assertEqual(p.tasks["18326"].phase, "cancelled")
        self.assertEqual(p.tasks["18326"].pending_check_run, "")

        # Even if a stale plan somehow had cancelled + pending_check_run, reconcile_recovered skips it!
        p.tasks["18326"].pending_check_run = rid
        p.tasks["18326"].pending_check_mode = "live"
        p.reconcile_recovered(self.media)
        self.assertEqual(p.tasks["18326"].phase, "cancelled")
        self.assertEqual(p.tasks["18326"].pending_check_run, "")

    def test_malformed_plan_types_trigger_recovery_needed_instead_of_crashing(self):
        rid = "9" * 32
        self._seed_crashed_plan(rid, phase="live")
        raw = json.loads(self.plan_path.read_text(encoding="utf-8"))
        raw["tasks"]["18326"]["files"] = [123]
        self.plan_path.write_text(json.dumps(raw), encoding="utf-8")

        p = Planner(self.plan_path)
        self.assertTrue(p.recovery_needed)
        self.assertIn("strings", p.plan_error)

        # Also verify malformed non-string stopping (e.g. 123) triggers recovery_needed cleanly
        self.plan_path.unlink(missing_ok=True)
        self._seed_crashed_plan(rid, phase="live")
        raw2 = json.loads(self.plan_path.read_text(encoding="utf-8"))
        raw2["tasks"]["18326"]["stopping"] = 123
        self.plan_path.write_text(json.dumps(raw2), encoding="utf-8")
        p2 = Planner(self.plan_path)
        self.assertTrue(p2.recovery_needed)
        self.assertIn("strings", p2.plan_error)


if __name__ == "__main__":
    unittest.main()
