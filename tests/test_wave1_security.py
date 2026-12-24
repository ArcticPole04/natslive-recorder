"""Wave 1 P0 security & integrity regression tests (R8, R1, R2, storage.shell.undo)."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from recorder.credential import TokenManager, setup_auth_state
from recorder.doctor import run_doctor
from recorder.ledger import Ledger
from recorder.storage import _move_to_trash, _query_recycle_bin_supported, inspect_storage, reclaim_runs
from recorder.util import inspect_path_acl_broad_access
from tests._qt_helpers import destroy_window


def _fake_jwt(exp: float, iat: float) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp, "iat": iat}).encode()).decode().rstrip("=")
    return f"{hdr}.{body}.sig"


def _icacls_text(path: Path) -> str:
    flags = 0x08000000 if os.name == "nt" else 0
    cp = subprocess.run(["icacls", str(path)], capture_output=True, creationflags=flags)
    return (cp.stdout or b"").decode("mbcs", errors="replace")


def _reset_acl(path: Path) -> None:
    if os.name != "nt" or not path.exists():
        return
    subprocess.run(
        ["icacls", str(path), "/reset", "/T", "/C", "/Q"],
        capture_output=True,
        creationflags=0x08000000,
    )


class R8CredentialAclTests(unittest.TestCase):
    def setUp(self):
        # Create test root in system temp (never inside the repo root) and explicitly
        # grant inheritable BUILTIN\Users RX via language-neutral SID *S-1-5-32-545 so
        # initial paths are deterministically broad even under restricted %TEMP% ACLs.
        self._tmp = tempfile.TemporaryDirectory(prefix="natslive_r8_acl_")
        self.root = Path(self._tmp.name)
        # addCleanup is LIFO: register TemporaryDirectory cleanup first, then ACL reset.
        self.addCleanup(self._tmp.cleanup)
        if os.name == "nt":
            self.addCleanup(_reset_acl, self.root)
            subprocess.run(
                ["icacls", str(self.root), "/grant", "*S-1-5-32-545:(OI)(CI)(RX)"],
                capture_output=True,
                check=True,
                creationflags=0x08000000,
            )

    def test_setup_refresh_and_lock_restrict_acl_with_icacls_crosscheck(self):
        priv_dir = self.root / "private_inputs"
        auth = priv_dir / "auth_state.json"
        lock = auth.with_suffix(".json.refresh.lock")
        now = time.time()
        tok1 = _fake_jwt(now + 3600, now - 10)
        tok2 = _fake_jwt(now + 7200, now)

        def fake_transport(_url, form):
            if form["refresh_token"] == "rt_valid_1111111111111111":
                return 200, {"id_token": tok1, "refresh_token": "rt_rot_2222222222222222", "expires_in": "3600"}
            return 200, {"id_token": tok2, "refresh_token": "rt_rot_3333333333333333", "expires_in": "7200"}

        # 1. Initial verified setup
        res = setup_auth_state(
            auth,
            "https://securetoken.invalid/v1/token",
            refresh_token="rt_valid_1111111111111111",
            api_key="AIzaSyFakeAclTestKey00001",
            verify=True,
            transport=fake_transport,
        )
        self.assertEqual(res["status"], "saved")
        for target in (priv_dir, auth, lock):
            self.assertTrue(target.exists(), f"missing {target}")
            broad, principals = inspect_path_acl_broad_access(target)
            self.assertFalse(broad, f"{target} still broad: {principals}")
            if os.name == "nt":
                ic = _icacls_text(target)
                self.assertNotIn("BUILTIN\\Users", ic)
                self.assertNotIn("Authenticated Users", ic)

        # 2. Auto-refresh via TokenManager preserves restricted ACL after atomic replace
        mgr = TokenManager.from_file(
            auth,
            "https://securetoken.invalid/v1/token",
            refresh_margin_s=600,
            transport=fake_transport,
        )
        new_tok = mgr.force_refresh(stale_token=tok1)
        self.assertEqual(new_tok, tok2)
        broad_after, p_after = inspect_path_acl_broad_access(auth)
        self.assertFalse(broad_after, f"auth_state.json lost restricted ACL on refresh: {p_after}")

        # 3. Forced offline overwrite also keeps restricted ACL
        setup_auth_state(
            auth,
            "https://securetoken.invalid/v1/token",
            refresh_token="rt_off_4444444444444444",
            api_key="AIzaSyFakeAclTestKey00002",
            verify=False,
            force=True,
        )
        broad_off, p_off = inspect_path_acl_broad_access(auth)
        self.assertFalse(broad_off, f"auth_state.json lost restricted ACL on offline save: {p_off}")

        # 4. Owner can still read and parse
        data = json.loads(auth.read_text(encoding="utf-8"))
        self.assertEqual(data["refresh_token"], "rt_off_4444444444444444")

    def test_existing_permissive_auth_self_heals_on_from_file(self):
        priv_dir = self.root / "private_inputs"
        priv_dir.mkdir()
        auth = priv_dir / "auth_state.json"
        lock = auth.with_suffix(".json.refresh.lock")
        now = time.time()
        auth.write_text(
            json.dumps({
                "refresh_token": "rt_legacy_111111111111",
                "api_key": "AIzaSyFakeLegacyKey00001",
                "id_token": _fake_jwt(now + 3600, now - 10),
                "id_token_exp": now + 3600,
                "id_token_iat": now - 10,
                "obtained_at": now - 10,
            }),
            encoding="utf-8",
        )
        lock.write_text("0", encoding="utf-8")
        if os.name == "nt":
            # Confirm it started permissive under C:\Dev inheritance
            before_broad, _ = inspect_path_acl_broad_access(auth)
            self.assertTrue(before_broad)

        # Loading via TokenManager.from_file self-heals dir, auth file, and lock file
        TokenManager.from_file(auth, "https://securetoken.invalid/v1/token")
        for target in (priv_dir, auth, lock):
            broad, principals = inspect_path_acl_broad_access(target)
            self.assertFalse(broad, f"{target} did not self-heal: {principals}")

    def test_shared_non_dedicated_parent_is_not_locked_down_but_auth_file_is(self):
        shared_dir = self.root / "existing_shared_dir"
        shared_dir.mkdir()
        if os.name == "nt":
            before_dir_broad, _ = inspect_path_acl_broad_access(shared_dir)
            self.assertTrue(before_dir_broad)

        auth = shared_dir / "custom_auth.json"
        setup_auth_state(
            auth,
            "https://securetoken.invalid/v1/token",
            refresh_token="rt_custom_111111111111",
            api_key="AIzaSyFakeCustomKey00001",
            verify=False,
        )
        # File itself MUST be restricted
        file_broad, file_p = inspect_path_acl_broad_access(auth)
        self.assertFalse(file_broad, f"custom auth file still broad: {file_p}")
        # Existing non-dedicated parent directory MUST NOT have its ACL stripped
        if os.name == "nt":
            after_dir_broad, _ = inspect_path_acl_broad_access(shared_dir)
            self.assertTrue(after_dir_broad, "shared non-dedicated parent dir should not be locked down")

    def test_doctor_reports_file_and_dir_acl_ok_and_warn(self):
        priv_dir = self.root / "private_inputs"
        auth = priv_dir / "auth_state.json"
        setup_auth_state(
            auth,
            "https://securetoken.invalid/v1/token",
            refresh_token="rt_doc_5555555555555555",
            api_key="AIzaSyFakeAclTestKey00003",
            verify=False,
        )
        sl = self.root / "streamlink-8.6.3"
        sl.mkdir()
        nm_dir = self.root / "nm3u8dl-0.6.0"
        nm_dir.mkdir()
        (nm_dir / "N_m3u8DL-RE.exe").write_bytes(b"MZ")
        cfg = {
            "paths": {"auth_state": str(auth), "media_root": str(self.root / "media")},
            "supervisor": {
                "streamlink_pythonpath": str(sl),
                "n_m3u8dl_exe": str(nm_dir / "N_m3u8DL-RE.exe"),
            },
        }
        with patch("recorder.doctor._which", return_value=True):
            res_ok = run_doctor(cfg, deep=False)
        by_name = {c["name"]: c for c in res_ok["checks"]}
        self.assertEqual(by_name["auth_state_acl"]["status"], "OK")
        self.assertEqual(by_name["auth_state_dir_acl"]["status"], "OK")

        with patch("recorder.doctor._which", return_value=True), \
             patch("recorder.doctor.inspect_path_acl_broad_access", return_value=(True, ["S-1-5-32-545"])):
            res_warn = run_doctor(cfg, deep=False)
        by_name_w = {c["name"]: c for c in res_warn["checks"]}
        self.assertEqual(by_name_w["auth_state_acl"]["status"], "WARN")
        self.assertIn("本机其他用户", by_name_w["auth_state_acl"]["hint"])
        self.assertEqual(by_name_w["auth_state_dir_acl"]["status"], "WARN")
        self.assertIn("目录替换", by_name_w["auth_state_dir_acl"]["hint"])


class R1SafeReclaimIntegrityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.media = self.root / "media"
        self.ledger = Ledger(self.media)

    def _seed(self, rid: str, state: str, raw_bytes: bytes, verified_bytes: bytes | None, report: dict, *, extra_attempt: bool = False):
        req = {"episode": "200", "mode": "live", "camera": "main", "quality": "best"}
        work = self.media / "runs" / rid
        a0 = work / "a000"
        a0.mkdir(parents=True, exist_ok=True)
        (a0 / "capture.ts").write_bytes(raw_bytes)
        if extra_attempt:
            a1 = work / "a001"
            a1.mkdir(parents=True, exist_ok=True)
            (a1 / "capture.ts").write_bytes(raw_bytes)
        (work / "verify.json").write_text("{}", encoding="utf-8")
        if verified_bytes is not None:
            vdir = self.media / "verified"
            vdir.mkdir(parents=True, exist_ok=True)
            (vdir / f"{rid}.ts").write_bytes(verified_bytes)
        with self.ledger.connection() as db:
            db.execute(
                "INSERT INTO runs(run_id,target,mode,request,started,state,report,changed,dirty) VALUES(?,?,?,?,?,?,?,?,?)",
                (rid, f"live:{rid[:6]}", "live", json.dumps(req), "2026-12-21T00:00:00Z", state, json.dumps(report), "2026-12-21T00:00:00Z", 0),
            )

    def test_lost_zero_byte_tampered_empty_report_and_a001_hardlink_are_excluded(self):
        good_data = b"A" * 4096
        good_sha = hashlib.sha256(good_data).hexdigest()

        # 1. LOST state must NEVER be reclaimable
        rid_lost = "a" * 32
        self._seed(rid_lost, "LOST", b"raw" * 1000, None, {"status": "LOST"})

        # 2. VERIFIED with 0-byte truncated verified/<rid>.ts
        rid_zero = "b" * 32
        self._seed(rid_zero, "VERIFIED", b"raw" * 1000, b"", {"product_bytes": 4096, "product_sha256": good_sha})

        # 3. VERIFIED with same-length tampered content (SHA-256 mismatch)
        rid_tamper = "c" * 32
        self._seed(rid_tamper, "VERIFIED", b"raw" * 1000, b"B" * 4096, {"product_bytes": 4096, "product_sha256": good_sha})

        # 4. VERIFIED with empty report {}
        rid_empty_rep = "d" * 32
        self._seed(rid_empty_rep, "VERIFIED", b"raw" * 1000, good_data, {})

        # 5. VERIFIED sharing the same inode with a001/capture.ts (multi-attempt hardlink)
        rid_same_inode = "e" * 32
        self._seed(rid_same_inode, "VERIFIED", good_data, None, {"product_bytes": 4096, "product_sha256": good_sha}, extra_attempt=True)
        vdir = self.media / "verified"
        vdir.mkdir(parents=True, exist_ok=True)
        os.link(self.media / "runs" / rid_same_inode / "a001" / "capture.ts", vdir / f"{rid_same_inode}.ts")

        info = inspect_storage(self.media)
        cand_ids = {c["run_id"] for c in info["candidates"]}
        for rid in (rid_lost, rid_zero, rid_tamper, rid_empty_rep, rid_same_inode):
            self.assertNotIn(rid, cand_ids, f"{rid} must NOT be a safe candidate")

        res = reclaim_runs(
            self.media,
            [rid_lost, rid_zero, rid_tamper, rid_empty_rep, rid_same_inode],
            confirm=True,
            trash_fn=lambda p: self.fail(f"must not trash {p}"),
        )
        self.assertEqual(res["reclaimed_ids"], [])
        self.assertEqual(len(res["skipped"]), 5)

    def test_pre_exec_recheck_catches_hash_corruption_and_state_change_to_lost(self):
        rid_corrupt = "f" * 32
        rid_became_lost = "9" * 32
        good_data = b"G" * 4096
        good_sha = hashlib.sha256(good_data).hexdigest()
        self._seed(rid_corrupt, "VERIFIED", b"R" * 4096, good_data, {"product_bytes": 4096, "product_sha256": good_sha})
        self._seed(rid_became_lost, "VERIFIED", b"R" * 4096, good_data, {"product_bytes": 4096, "product_sha256": good_sha})

        # Preview succeeds while both are intact
        preview = inspect_storage(self.media)
        self.assertEqual({c["run_id"] for c in preview["candidates"]}, {rid_corrupt, rid_became_lost})

        # Simulate concurrent corruption / ledger reconcile -> LOST between preview and execution
        orig_read = __import__("recorder.storage", fromlist=["read_ledger"]).read_ledger

        def mutate_on_targeted_recheck(root, run_ids=None):
            if run_ids == [rid_corrupt]:
                (self.media / "verified" / f"{rid_corrupt}.ts").write_bytes(b"Z" * 4096)
            elif run_ids == [rid_became_lost]:
                with self.ledger.connection() as db:
                    db.execute("UPDATE runs SET state='LOST' WHERE run_id=?", (rid_became_lost,))
            return orig_read(root, run_ids=run_ids)

        with patch("recorder.storage.read_ledger", side_effect=mutate_on_targeted_recheck):
            res = reclaim_runs(
                self.media,
                [rid_corrupt, rid_became_lost],
                confirm=True,
                trash_fn=lambda p: self.fail(f"must not trash {p}"),
            )
        self.assertEqual(res["reclaimed_ids"], [])
        self.assertEqual(res["skipped"][rid_corrupt], "verified_recheck_failed:verified_hash_mismatch")
        self.assertEqual(res["skipped"][rid_became_lost], "state_changed:LOST")
        self.assertTrue((self.media / "runs" / rid_corrupt / "a000" / "capture.ts").is_file())
        self.assertTrue((self.media / "runs" / rid_became_lost / "a000" / "capture.ts").is_file())

    def test_verified_symlink_is_rejected(self):
        rid = "8" * 32
        good_data = b"S" * 4096
        good_sha = hashlib.sha256(good_data).hexdigest()
        self._seed(rid, "VERIFIED", b"R" * 4096, good_data, {"product_bytes": 4096, "product_sha256": good_sha})
        vfile = self.media / "verified" / f"{rid}.ts"
        orig_is_link = __import__("recorder.storage", fromlist=["_is_link_or_junction"])._is_link_or_junction

        with patch("recorder.storage._is_link_or_junction", side_effect=lambda p: p == vfile or orig_is_link(p)):
            info = inspect_storage(self.media)
        self.assertNotIn(rid, {c["run_id"] for c in info["candidates"]})

    def test_recycle_bin_probe_and_refusal_when_unavailable(self):
        target = self.root / "dummy_dir"
        target.mkdir()
        if os.name == "nt":
            supported, count = _query_recycle_bin_supported(target)
            self.assertTrue(supported)
            self.assertIsInstance(count, int)
        with patch("recorder.storage._query_recycle_bin_supported", return_value=(False, None)):
            with self.assertRaises(OSError):
                _move_to_trash(target)
        self.assertTrue(target.is_dir())


class R2OfflinePreviewIsolationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_preview_disables_and_blocks_all_real_entries_including_settings_outputs_reacquire(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtGui as G, QtWidgets as W
        from desktop.core import Planner
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        p = Planner(self.root / "plan.json")
        win = Window(p, offline=True)
        self.addCleanup(destroy_window, win)

        self.assertFalse(win.auth_btn.isEnabled())
        self.assertFalse(win.doctor_btn.isEnabled())
        self.assertFalse(win.refresh.isEnabled())
        self.assertIsNone(win.tray)

        # Inspect settings() dialog's "存储与清理…" button without blocking
        storage_btn_enabled = []

        def fake_exec(dlg):
            for btn in dlg.findChildren(W.QPushButton):
                if "存储与清理" in btn.text():
                    storage_btn_enabled.append(btn.isEnabled())
            return 0

        with patch.object(W.QDialog, "exec", fake_exec):
            win.settings()
        self.assertEqual(storage_btn_enabled, [False])

        # Direct programmatic calls must all be blocked with zero real config/network/disk/desktop calls
        with patch.object(W.QMessageBox, "information") as info_box, \
             patch.object(G.QDesktopServices, "openUrl", side_effect=AssertionError("must not open url/file")), \
             patch("desktop.services.setup_auth_state", side_effect=AssertionError("must not save auth")), \
             patch("desktop.services.run_doctor", side_effect=AssertionError("must not run doctor")), \
             patch("desktop.services.inspect_storage", side_effect=AssertionError("must not inspect storage")), \
             patch("desktop.services.reclaim_runs", side_effect=AssertionError("must not reclaim")), \
             patch.object(win, "_load_p1_config", side_effect=AssertionError("must not load real config")):
            win.auth_setup()
            win.doctor_dialog()
            win.storage_dialog()
            win.outputs()
            win.reacquire()
            win.reload()
            self.assertEqual(info_box.call_count, 3)

    def test_production_mode_keeps_auth_and_doctor_buttons_enabled(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W
        from desktop.core import Planner
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        p = Planner(self.root / "plan.json")
        win = Window(p, offline=False)
        self.addCleanup(destroy_window, win)
        self.assertTrue(win.auth_btn.isEnabled())
        self.assertTrue(win.doctor_btn.isEnabled())


if __name__ == "__main__":
    unittest.main()
