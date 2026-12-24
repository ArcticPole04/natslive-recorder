"""Batch 3 offline tests for F-01: local auth setup, status, lock mutex, CAS reload, and UI recovery."""
from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from recorder import cli
from recorder.credential import (
    CredentialError,
    CredentialErrorKind,
    TokenManager,
    inspect_auth_file,
    parse_auth_input,
    setup_auth_state,
)
from recorder.naming import _FileLock
from desktop.core import Episode, Planner
from tests._qt_helpers import destroy_window
from desktop.runtime import Runtime, background


def _fake_jwt(exp: float, iat: float) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(
        json.dumps({"aud": "cookpad-tv", "exp": int(exp), "iat": int(iat)}).encode()
    ).decode().rstrip("=")
    return f"{hdr}.{body}.sig"


class AuthHelpersTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.auth_path = self.root / "private_inputs" / "auth_state.json"
        self.url = "https://securetoken.googleapis.com/v1/token"

    def test_parse_auth_input_formats_and_limits(self):
        # 1) Firebase IndexedDB nested object (stsTokenManager + apiKey)
        fb_obj = {
            "apiKey": "AIzaSyFakePublicKey12345",
            "stsTokenManager": {"refreshToken": "AMf-vB-fake-refresh-token-123456"},
            "displayName": "should-be-dropped",
            "uid": "u123",
        }
        rt, ak = parse_auth_input(json.dumps(fb_obj))
        self.assertEqual(rt, "AMf-vB-fake-refresh-token-123456")
        self.assertEqual(ak, "AIzaSyFakePublicKey12345")

        # 2) Wrapped under "value"
        wrapped = {"fbase_key": "x", "value": fb_obj}
        self.assertEqual(parse_auth_input(json.dumps(wrapped)), (rt, ak))

        # 3) Flat auth_state.json format
        flat = {"refresh_token": "rt_flat_001", "api_key": "ak_flat_001"}
        self.assertEqual(parse_auth_input(json.dumps(flat)), ("rt_flat_001", "ak_flat_001"))

        # 4) Reject > 64 KB
        oversized = "{" + " " * 66000 + "}"
        with self.assertRaises(CredentialError) as ctx:
            parse_auth_input(oversized)
        self.assertEqual(ctx.exception.kind, CredentialErrorKind.INVALID_STATE)

        # 5) Reject placeholders / control chars and never echo secret value
        bad_secret = "SECRET_SHOULD_NOT_ECHO\nLINE2"
        with self.assertRaises(CredentialError) as ctx2:
            parse_auth_input(json.dumps({"refresh_token": bad_secret, "api_key": "ak_valid_123"}))
        self.assertEqual(ctx2.exception.kind, CredentialErrorKind.INVALID_STATE)
        self.assertNotIn("SECRET_SHOULD_NOT_ECHO", str(ctx2.exception))

        with self.assertRaises(CredentialError) as ctx3:
            parse_auth_input(json.dumps({"refresh_token": "<REDACTED>", "api_key": "ak_valid_123"}))
        self.assertEqual(ctx3.exception.kind, CredentialErrorKind.INVALID_STATE)

    def test_inspect_auth_file_states_and_zero_echo(self):
        # missing
        info = inspect_auth_file(self.auth_path)
        self.assertEqual(info["status"], "missing")
        self.assertFalse(info["has_refresh_token"])

        # invalid_json
        self.auth_path.parent.mkdir(parents=True, exist_ok=True)
        self.auth_path.write_text("{bad json", encoding="utf-8")
        self.assertEqual(inspect_auth_file(self.auth_path)["status"], "invalid_json")

        # incomplete
        self.auth_path.write_text("{}", encoding="utf-8")
        self.assertEqual(inspect_auth_file(self.auth_path)["status"], "incomplete")

        # ready (and no token values leaked)
        now = time.time()
        tok = _fake_jwt(now + 3600, now)
        self.auth_path.write_text(
            json.dumps({
                "refresh_token": "RT_SECRET_VALUE",
                "api_key": "AK_SECRET_VALUE",
                "id_token": tok,
                "id_token_exp": now + 3600,
                "obtained_at": now,
            }),
            encoding="utf-8",
        )
        ready = inspect_auth_file(self.auth_path, now=now)
        self.assertEqual(ready["status"], "ready")
        self.assertTrue(ready["has_refresh_token"] and ready["has_api_key"] and ready["has_id_token"])
        self.assertGreater(ready["seconds_remaining"], 3000)
        dumped = json.dumps(ready)
        self.assertNotIn("RT_SECRET_VALUE", dumped)
        self.assertNotIn("AK_SECRET_VALUE", dumped)
        self.assertNotIn(tok, dumped)

        # expired
        expired = inspect_auth_file(self.auth_path, now=now + 4000)
        self.assertEqual(expired["status"], "expired")

    def test_setup_auth_state_persists_rotated_refresh_token_and_preserves_existing_on_failure(self):
        now = 1_700_000_000.0
        rotated_jwt = _fake_jwt(now + 3600, now)

        def ok_transport(_url, _form):
            return 200, {
                "id_token": rotated_jwt,
                "refresh_token": "RT_ROTATED_BY_SERVER",
                "expires_in": "3600",
            }

        summary = setup_auth_state(
            self.auth_path,
            self.url,
            refresh_token="RT_INPUT_OLD",
            api_key="AK_PUBLIC_1",
            verify=True,
            transport=ok_transport,
            clock=lambda: now,
        )
        self.assertEqual(summary["status"], "saved")
        self.assertTrue(summary["verified"])
        self.assertNotIn("RT_ROTATED_BY_SERVER", json.dumps(summary))
        self.assertNotIn(rotated_jwt, json.dumps(summary))

        saved = json.loads(self.auth_path.read_text(encoding="utf-8"))
        # Must persist rotated refresh_token, NOT input old value
        self.assertEqual(saved["refresh_token"], "RT_ROTATED_BY_SERVER")
        self.assertEqual(saved["id_token"], rotated_jwt)
        self.assertEqual(saved["api_key"], "AK_PUBLIC_1")

        # Failed verification MUST NOT overwrite existing valid auth_state.json
        for status_code, body, expected_kind in [
            (400, {"error": "INVALID_GRANT"}, CredentialErrorKind.NEEDS_REAUTH),
            (403, {"error": "PERMISSION_DENIED"}, CredentialErrorKind.PERMISSION_DENIED),
            (503, {"error": "unavailable"}, CredentialErrorKind.TRANSIENT),
        ]:
            with self.assertRaises(CredentialError) as ctx:
                setup_auth_state(
                    self.auth_path,
                    self.url,
                    refresh_token="RT_BAD_NEW",
                    api_key="AK_BAD",
                    verify=True,
                    transport=lambda _u, _f, sc=status_code, b=body: (sc, b),
                    clock=lambda: now,
                )
            self.assertEqual(ctx.exception.kind, expected_kind)
            still = json.loads(self.auth_path.read_text(encoding="utf-8"))
            self.assertEqual(still["refresh_token"], "RT_ROTATED_BY_SERVER")

    def test_setup_no_verify_requires_force_to_overwrite_ready_auth(self):
        now = 1_700_000_000.0
        self.auth_path.parent.mkdir(parents=True, exist_ok=True)
        self.auth_path.write_text(
            json.dumps({
                "refresh_token": "RT_EXISTING",
                "api_key": "AK_EXISTING",
                "id_token": _fake_jwt(now + 3600, now),
                "id_token_exp": now + 3600,
                "obtained_at": now,
            }),
            encoding="utf-8",
        )
        # Without force -> refused
        with self.assertRaises(CredentialError) as ctx:
            setup_auth_state(
                self.auth_path, self.url,
                refresh_token="RT_NEW", api_key="AK_NEW",
                verify=False, force=False, clock=lambda: now,
            )
        self.assertEqual(ctx.exception.kind, CredentialErrorKind.INVALID_STATE)
        self.assertEqual(json.loads(self.auth_path.read_text(encoding="utf-8"))["refresh_token"], "RT_EXISTING")

        # With force=True -> allowed, id_token cleared
        setup_auth_state(
            self.auth_path, self.url,
            refresh_token="RT_NEW", api_key="AK_NEW",
            verify=False, force=True, clock=lambda: now + 10,
        )
        data = json.loads(self.auth_path.read_text(encoding="utf-8"))
        self.assertEqual(data["refresh_token"], "RT_NEW")
        self.assertEqual(data["id_token"], "")
        self.assertEqual(data["id_token_exp"], 0.0)

    def test_setup_auth_state_respects_refresh_file_lock(self):
        now = 1_700_000_000.0
        self.auth_path.parent.mkdir(parents=True, exist_ok=True)
        self.auth_path.write_text(json.dumps({"refresh_token": "RT_KEEP", "api_key": "AK_KEEP"}), encoding="utf-8")
        lock_path = self.auth_path.with_suffix(self.auth_path.suffix + ".refresh.lock")
        with _FileLock(lock_path, timeout=5.0):
            with self.assertRaises(CredentialError) as ctx:
                setup_auth_state(
                    self.auth_path, self.url,
                    refresh_token="RT_LOCKED", api_key="AK_LOCKED",
                    verify=False, force=True, clock=lambda: now, lock_timeout=0.1,
                )
            self.assertEqual(ctx.exception.kind, CredentialErrorKind.TRANSIENT)
        self.assertEqual(json.loads(self.auth_path.read_text(encoding="utf-8"))["refresh_token"], "RT_KEEP")

    def test_zero_network_cas_reload_after_external_setup(self):
        now = time.time()
        old_jwt = _fake_jwt(now + 3600, now)
        new_jwt = _fake_jwt(now + 7200, now + 10)
        self.auth_path.parent.mkdir(parents=True, exist_ok=True)
        self.auth_path.write_text(
            json.dumps({
                "refresh_token": "RT_OLD",
                "api_key": "AK_1",
                "id_token": old_jwt,
                "id_token_exp": now + 3600,
                "obtained_at": now,
            }),
            encoding="utf-8",
        )
        calls = []

        def fail_if_called(u, f):
            calls.append((u, f))
            raise AssertionError("transport must not be called when disk already has valid newer token")

        tm = TokenManager.from_file(self.auth_path, self.url, transport=fail_if_called)
        self.assertEqual(tm.get_valid_id_token(), old_jwt)

        # External re-auth writes fresh verified token to disk
        setup_auth_state(
            self.auth_path,
            self.url,
            refresh_token="RT_NEW",
            api_key="AK_1",
            verify=True,
            transport=lambda _u, _f: (200, {"id_token": new_jwt, "refresh_token": "RT_NEW2", "expires_in": "7200"}),
            clock=lambda: now + 10,
        )
        # Simulate 401 -> force_refresh(stale_token=old_jwt)
        got = tm.force_refresh(stale_token=old_jwt)
        self.assertEqual(got, new_jwt)
        self.assertEqual(calls, [])


class CliAuthTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cfg_path = self.root / "config.toml"
        self.auth_path = self.root / "auth_state.json"
        self.cfg_path.write_text(
            f'[paths]\nmedia_root = "{(self.root / "media").as_posix()}"\n'
            f'auth_state = "{self.auth_path.as_posix()}"\n'
            '[credential]\nsecuretoken_url = "https://securetoken.googleapis.com/v1/token"\n',
            encoding="utf-8",
        )

    def test_cli_auth_status_and_setup_from_file(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--config", str(self.cfg_path), "auth-status", "--json"])
        self.assertEqual(rc, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "missing")

        src = self.root / "import.json"
        src.write_text(json.dumps({"apiKey": "AK_CLI_1", "stsTokenManager": {"refreshToken": "RT_CLI_1"}}), encoding="utf-8")

        out2 = io.StringIO()
        with redirect_stdout(out2):
            rc2 = cli.main(["--config", str(self.cfg_path), "auth-setup", "--from-file", str(src), "--no-verify"])
        self.assertEqual(rc2, 0, out2.getvalue())
        self.assertNotIn("RT_CLI_1", out2.getvalue())

        # auth-status now exits 0
        out3 = io.StringIO()
        with redirect_stdout(out3):
            rc3 = cli.main(["--config", str(self.cfg_path), "auth-status", "--json"])
        self.assertEqual(rc3, 0)

        # Second --no-verify without --force fails
        err = io.StringIO()
        with redirect_stderr(err):
            rc4 = cli.main(["--config", str(self.cfg_path), "auth-setup", "--from-file", str(src), "--no-verify"])
        self.assertNotEqual(rc4, 0)

        # With --force succeeds
        out5 = io.StringIO()
        with redirect_stdout(out5):
            rc5 = cli.main(["--config", str(self.cfg_path), "auth-setup", "--from-file", str(src), "--no-verify", "--force"])
        self.assertEqual(rc5, 0)

    def test_cli_parser_rejects_secret_cli_flags(self):
        parser = cli.build_parser()
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["auth-setup", "--refresh-token", "secret"])


class RuntimeAuthErrorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.auth_path = self.root / "auth_state.json"
        self.p = Planner(self.root / "plan.json")
        self.cfg = {"paths": {"auth_state": str(self.auth_path), "media_root": str(self.root / "media")}}

    def test_background_preserves_credential_error_kind(self):
        import queue
        q = queue.Queue()

        def boom():
            raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, "secret_detail_not_shown")

        background(q, "schedule", "", boom)
        topic, key, val = q.get(timeout=5)
        self.assertEqual(topic, "schedule_error")
        self.assertEqual(val, "CredentialError:NEEDS_REAUTH")
        self.assertNotIn("secret_detail_not_shown", val)

    def test_stale_schedule_error_does_not_re_latch_auth_error(self):
        meter = Mock()
        meter.measure.return_value = (2, "空闲")
        rt = Runtime(self.p, self.cfg, None, Mock(), meter)
        now = 1_700_000_500

        # Case 1: Fresh error (auth file older than request_at) -> latches auth_error and backs off 600s
        self.auth_path.write_text(
            json.dumps({"refresh_token": "RT1", "api_key": "AK1", "obtained_at": now - 200}),
            encoding="utf-8",
        )
        os.utime(self.auth_path, (now - 200, now - 200))
        rt.request_at = now - 10
        rt.pending = True
        rt._handle_event("schedule_error", "", "CredentialError:NEEDS_REAUTH", now)
        self.assertEqual(rt.auth_error, "NEEDS_REAUTH")
        self.assertEqual(rt.next_fetch, now + 600)

        # Case 2: User re-auths after request_at; stale error arrives -> does NOT re-latch
        rt.auth_error = ""
        rt.request_at = now - 10
        self.auth_path.write_text(
            json.dumps({"refresh_token": "RT2", "api_key": "AK1", "obtained_at": now + 5}),
            encoding="utf-8",
        )
        os.utime(self.auth_path, (now + 5, now + 5))
        rt._handle_event("schedule_error", "", "CredentialError:NEEDS_REAUTH", now + 6)
        self.assertEqual(rt.auth_error, "")
        self.assertLessEqual(rt.next_fetch, (now + 6) + 30)

        # Case 3: Schedule success clears auth_error
        rt.auth_error = "NEEDS_REAUTH"
        rt.request_at = now + 20
        rt._handle_event("schedule", "", [Episode("e1", "t", "s", "", "", now + 100, now + 200)], now + 25)
        self.assertEqual(rt.auth_error, "")


class WindowAuthRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W
        cls._app = W.QApplication.instance() or W.QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_apply_auth_saved_idle_vs_active_recording(self):
        from desktop.window import Window
        p = Planner(self.root / "plan.json")
        win = Window(p, offline=True)
        self.addCleanup(destroy_window, win)
        # Switch to non-offline to test reload paths without starting real production()
        win.offline = False

        # 1) Active recording: must NOT shut down runtime, clears auth_error & resets next_fetch
        active_rt = Mock()
        active_rt.running = {"ep1": object()}
        active_rt.auth_error = "NEEDS_REAUTH"
        active_rt.next_fetch = 999999
        win.runtime = active_rt
        win._apply_auth_saved()
        active_rt.shutdown.assert_not_called()
        self.assertEqual(active_rt.auth_error, "")
        self.assertEqual(active_rt.next_fetch, 0)
        self.assertIs(win.runtime, active_rt)

        # 2) Idle runtime: shuts down old runtime idempotently (H-05) and triggers reload()
        idle_rt = Mock()
        idle_rt.running = {}
        win.runtime = idle_rt
        win._shutdown_runtime = None
        with patch.object(win, "reload") as mock_reload:
            win._apply_auth_saved()
        idle_rt.shutdown.assert_called_once()
        self.assertIsNone(win.runtime)
        mock_reload.assert_called_once()

    def test_reload_handles_credential_error_with_guidance(self):
        from desktop.window import Window
        p = Planner(self.root / "plan.json")
        win = Window(p, offline=True)
        self.addCleanup(destroy_window, win)
        win.offline = False
        with patch("desktop.window.production", side_effect=CredentialError(CredentialErrorKind.INVALID_STATE, "missing")):
            win.reload()
        self.assertIn("账号接入", win.status.text())
        self.assertEqual(win.auth_btn.objectName(), "primary")


if __name__ == "__main__":
    unittest.main()
