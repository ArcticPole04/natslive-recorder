"""V2 offline regression tests for credential ACL hardening, TokenManager, RetryPolicy, FileLock, and atomic writes."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from recorder.credential import (
    CredentialError,
    CredentialErrorKind,
    TokenManager,
    TokenState,
    setup_auth_state,
)
from recorder.retry import RetryError, RetryPolicy, request_json
from recorder.util import (
    FileLock,
    StorageError,
    _file_lock_key,
    inspect_path_acl_broad_access,
    write_json_atomic,
)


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


class CredentialAclHardeningTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="natslive_v2_acl_")
        self.root = Path(self._tmp.name)
        # addCleanup is LIFO: register cleanup first, then ACL reset so reset runs before deletion.
        self.addCleanup(self._tmp.cleanup)
        if os.name == "nt":
            self.addCleanup(_reset_acl, self.root)
            subprocess.run(
                ["icacls", str(self.root), "/grant", "*S-1-5-32-545:(OI)(CI)(RX)"],
                capture_output=True,
                check=True,
                creationflags=0x08000000,
            )

    def test_setup_auth_state_hardens_dedicated_data_dir_and_file(self):
        data_dir = self.root / ".natslive-data"
        auth = data_dir / "auth.json"
        lock = auth.with_suffix(".json.refresh.lock")
        now = time.time()
        tok1 = _fake_jwt(now + 3600, now - 10)
        tok2 = _fake_jwt(now + 7200, now)

        def fake_transport(_url: str, form: dict[str, str]):
            if form["refresh_token"] == "rt_valid_1111111111111111":
                return 200, {"id_token": tok1, "refresh_token": "rt_rot_2222222222222222", "expires_in": "3600"}
            return 200, {"id_token": tok2, "refresh_token": "rt_rot_3333333333333333", "expires_in": "7200"}

        res = setup_auth_state(
            auth,
            "https://securetoken.invalid/v1/token",
            refresh_token="rt_valid_1111111111111111",
            api_key="AIzaSyFakeAclTestKey00001",
            verify=True,
            transport=fake_transport,
        )
        self.assertEqual(res["status"], "saved")
        for target in (data_dir, auth, lock):
            self.assertTrue(target.exists(), f"missing {target}")
            broad, principals = inspect_path_acl_broad_access(target)
            self.assertFalse(broad, f"{target} still broad: {principals}")
            if os.name == "nt":
                ic = _icacls_text(target)
                self.assertNotIn("BUILTIN\\Users", ic)
                self.assertNotIn("Authenticated Users", ic)

        # TokenManager refresh preserves restricted ACL after atomic replace
        mgr = TokenManager.from_file(
            auth,
            "https://securetoken.invalid/v1/token",
            refresh_margin_s=600,
            transport=fake_transport,
        )
        self.assertEqual(mgr.force_refresh(stale_token=tok1), tok2)
        broad_after, p_after = inspect_path_acl_broad_access(auth)
        self.assertFalse(broad_after, f"auth.json lost restricted ACL on refresh: {p_after}")

    def test_from_file_harden_acl_self_heals_only_when_enabled(self):
        data_dir = self.root / ".natslive-data"
        data_dir.mkdir()
        auth = data_dir / "auth.json"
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
            before_broad, _ = inspect_path_acl_broad_access(auth)
            self.assertTrue(before_broad)

        # harden_acl=False must NOT rewrite ACL
        TokenManager.from_file(auth, "https://securetoken.invalid/v1/token", harden_acl=False)
        if os.name == "nt":
            still_broad, _ = inspect_path_acl_broad_access(auth)
            self.assertTrue(still_broad)

        # harden_acl=True (default) self-heals dir, auth file, and lock file
        TokenManager.from_file(auth, "https://securetoken.invalid/v1/token", harden_acl=True)
        for target in (data_dir, auth, lock):
            broad, principals = inspect_path_acl_broad_access(target)
            self.assertFalse(broad, f"{target} did not self-heal: {principals}")

    def test_shared_non_dedicated_parent_is_not_locked_but_auth_file_is(self):
        shared_dir = self.root / "existing_shared_dir"
        shared_dir.mkdir()
        if os.name == "nt":
            before_dir_broad, _ = inspect_path_acl_broad_access(shared_dir)
            self.assertTrue(before_dir_broad)

        auth = shared_dir / "auth.json"
        setup_auth_state(
            auth,
            "https://securetoken.invalid/v1/token",
            refresh_token="rt_custom_111111111111",
            api_key="AIzaSyFakeCustomKey00001",
            verify=False,
        )
        file_broad, file_p = inspect_path_acl_broad_access(auth)
        self.assertFalse(file_broad, f"auth file still broad: {file_p}")
        if os.name == "nt":
            after_dir_broad, _ = inspect_path_acl_broad_access(shared_dir)
            self.assertTrue(after_dir_broad, "shared non-dedicated parent dir must not be locked down")


class TokenManagerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="natslive_v2_tok_")
        self.addCleanup(self._tmp.cleanup)
        self.auth_path = Path(self._tmp.name) / ".natslive-data" / "auth.json"
        self.url = "https://securetoken.invalid/v1/token"

    def test_margin_auto_refresh_and_rotated_refresh_token(self):
        now = 1_700_000_000.0
        expiring_jwt = _fake_jwt(now + 500, now - 3100)  # inside 600s margin
        fresh_jwt = _fake_jwt(now + 3600, now)
        seen_rt: list[str] = []

        def fake_transport(_url: str, form: dict[str, str]):
            seen_rt.append(form["refresh_token"])
            return 200, {
                "id_token": fresh_jwt,
                "refresh_token": "rt_rotated_9999",
                "expires_in": "3600",
            }

        state = TokenState(
            refresh_token="rt_initial_1111",
            api_key="ak_test_1111",
            id_token=expiring_jwt,
            id_token_exp=now + 500,
            id_token_iat=now - 3100,
            obtained_at=now - 3100,
        )
        mgr = TokenManager(
            state,
            self.auth_path,
            self.url,
            refresh_margin_s=600,
            transport=fake_transport,
            clock=lambda: now,
        )
        got = mgr.get_valid_id_token()
        self.assertEqual(got, fresh_jwt)
        self.assertEqual(seen_rt, ["rt_initial_1111"])
        self.assertEqual(mgr.state.refresh_token, "rt_rotated_9999")
        saved = json.loads(self.auth_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["refresh_token"], "rt_rotated_9999")
        self.assertEqual(saved["id_token"], fresh_jwt)

    def test_eight_thread_single_flight_and_cas_stale_token(self):
        now = 1_700_000_000.0
        old_jwt = _fake_jwt(now + 3600, now - 10)
        new_jwt = _fake_jwt(now + 7200, now)
        calls = 0
        calls_lock = threading.Lock()
        barrier = threading.Barrier(8)
        results: list[str] = []
        errors: list[BaseException] = []

        def fake_transport(_url: str, _form: dict[str, str]):
            nonlocal calls
            with calls_lock:
                calls += 1
            time.sleep(0.05)
            return 200, {"id_token": new_jwt, "refresh_token": "rt_new", "expires_in": "3600"}

        state = TokenState(
            refresh_token="rt_old",
            api_key="ak_test",
            id_token=old_jwt,
            id_token_exp=now + 3600,
            id_token_iat=now - 10,
            obtained_at=now - 10,
        )
        mgr = TokenManager(
            state,
            self.auth_path,
            self.url,
            refresh_margin_s=600,
            transport=fake_transport,
            clock=lambda: now,
        )

        def worker():
            try:
                barrier.wait(timeout=5)
                tok = mgr.get_valid_id_token(stale_token=old_jwt)
                with calls_lock:
                    results.append(tok)
            except BaseException as exc:
                with calls_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertTrue(all(tok == new_jwt for tok in results))
        self.assertEqual(calls, 1)
        self.assertEqual(mgr.refresh_count, 1)

        # Calling again with the already-superseded stale_token must not refresh again (CAS).
        self.assertEqual(mgr.get_valid_id_token(stale_token=old_jwt), new_jwt)
        self.assertEqual(calls, 1)

    def test_refresh_error_classification_and_bounded_500_retry(self):
        now = 1_700_000_000.0
        cases = [
            (400, {"error": "INVALID_GRANT"}, CredentialErrorKind.NEEDS_REAUTH, 1),
            (401, {"error": "unauthorized"}, CredentialErrorKind.NEEDS_REAUTH, 1),
            (403, {"error": "forbidden"}, CredentialErrorKind.PERMISSION_DENIED, 1),
            (500, {"error": "server_error"}, CredentialErrorKind.TRANSIENT, 3),
        ]
        for status, body, expected_kind, expected_attempts in cases:
            with self.subTest(status=status):
                attempts = 0

                def fake_transport(_u, _f, sc=status, b=body):
                    nonlocal attempts
                    attempts += 1
                    return sc, b

                mgr = TokenManager(
                    TokenState(refresh_token="rt_x", api_key="ak_x"),
                    self.auth_path,
                    self.url,
                    transport=fake_transport,
                    clock=lambda: now,
                    max_refresh_attempts=3,
                    backoff_base_s=0.0,
                    backoff_cap_s=0.0,
                )
                with self.assertRaises(CredentialError) as ctx:
                    mgr.get_valid_id_token()
                self.assertEqual(ctx.exception.kind, expected_kind)
                self.assertEqual(attempts, expected_attempts)


class RetryPolicyTests(unittest.TestCase):
    def test_429_honors_retry_after_and_caps(self):
        sleeps: list[float] = []
        seq = iter([
            (429, {}, {"Retry-After": "120"}),
            (200, {"ok": True}, {}),
        ])
        policy = RetryPolicy(max_attempts=3, base_s=0.5, cap_s=8.0, max_retry_after_s=15.0)
        res, attempts, intervals = request_json(
            lambda _u, _h, _b: next(seq),
            "https://api.invalid/x",
            {},
            policy=policy,
            sleep=sleeps.append,
        )
        self.assertEqual(res.status, 200)
        self.assertEqual(res.payload, {"ok": True})
        self.assertEqual(attempts, 2)
        self.assertEqual(intervals, [15.0])
        self.assertEqual(sleeps, [15.0])

    def test_5xx_backoff_eventually_succeeds(self):
        sleeps: list[float] = []
        seq = iter([
            (502, {}, {}),
            (503, {}, {}),
            (200, {"data": 42}, {}),
        ])
        policy = RetryPolicy(max_attempts=4, base_s=0.5, factor=2.0, cap_s=8.0)
        res, attempts, intervals = request_json(
            lambda _u, _h, _b: next(seq),
            "https://api.invalid/x",
            {},
            policy=policy,
            sleep=sleeps.append,
        )
        self.assertEqual(res.payload, {"data": 42})
        self.assertEqual(attempts, 3)
        self.assertEqual(intervals, [0.5, 1.0])
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_404_and_401_do_not_retry(self):
        for status, expected_kind in [(404, "NOT_RETRYABLE"), (401, "AUTH_EXPIRED")]:
            with self.subTest(status=status):
                calls = 0

                def transport(_u, _h, _b, sc=status):
                    nonlocal calls
                    calls += 1
                    return sc, {}, {}

                with self.assertRaises(RetryError) as ctx:
                    request_json(
                        transport,
                        "https://api.invalid/x",
                        {},
                        policy=RetryPolicy(max_attempts=4, base_s=0.1),
                        sleep=lambda _s: self.fail("must not sleep"),
                    )
                self.assertEqual(ctx.exception.kind, expected_kind)
                self.assertEqual(ctx.exception.attempts, 1)
                self.assertEqual(calls, 1)

    def test_connection_error_bounded_retry(self):
        sleeps: list[float] = []
        calls = 0

        def transport(_u, _h, _b):
            nonlocal calls
            calls += 1
            raise ConnectionResetError("boom")

        policy = RetryPolicy(max_attempts=3, base_s=0.25, factor=2.0, cap_s=4.0)
        with self.assertRaises(RetryError) as ctx:
            request_json(transport, "https://api.invalid/x", {}, policy=policy, sleep=sleeps.append)
        self.assertEqual(ctx.exception.kind, "TRANSIENT")
        self.assertEqual(ctx.exception.attempts, 3)
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [0.25, 0.5])


class FileLockAndAtomicWriteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="natslive_v2_lock_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_file_lock_key_normalization_across_prefix_case_and_existence(self):
        target = self.root / "CaseDir" / "state.lock"
        key_before = _file_lock_key(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("0", encoding="utf-8")
        key_after = _file_lock_key(target)
        self.assertEqual(key_before, key_after)

        if os.name == "nt":
            prefixed = Path("\\\\?\\" + str(target.resolve()))
            mixed_case = Path(str(target).upper())
            self.assertEqual(_file_lock_key(prefixed), key_after)
            self.assertEqual(_file_lock_key(mixed_case), key_after)

    def test_file_lock_eight_thread_barrier_mutual_exclusion(self):
        lock_path = self.root / "mutex.lock"
        barrier = threading.Barrier(8)
        inside = 0
        max_inside = 0
        completed = 0
        guard = threading.Lock()
        errors: list[BaseException] = []

        def worker():
            nonlocal inside, max_inside, completed
            try:
                barrier.wait(timeout=5)
                with FileLock(lock_path, timeout=10.0):
                    with guard:
                        inside += 1
                        if inside > max_inside:
                            max_inside = inside
                    time.sleep(0.015)
                    with guard:
                        inside -= 1
                        completed += 1
            except BaseException as exc:
                with guard:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [])
        self.assertEqual(completed, 8)
        self.assertEqual(max_inside, 1)

    def test_write_json_atomic_preserves_old_file_and_cleans_tmp_on_fault(self):
        target = self.root / "config.json"
        write_json_atomic(target, {"version": 1, "keep": True})
        original = target.read_text(encoding="utf-8")

        with patch.dict(os.environ, {"P1_FAULT_INJECT": "WRITE_FAIL"}):
            with self.assertRaises(StorageError) as ctx:
                write_json_atomic(target, {"version": 2, "corrupt": True})
        self.assertEqual(ctx.exception.kind, "WRITE_FAILED")
        self.assertEqual(target.read_text(encoding="utf-8"), original)
        leftovers = list(self.root.glob("config.json.tmp*"))
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
