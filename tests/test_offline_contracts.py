"""R3a offline contract tests: A5 refresh, A9 disk faults, A10 retry policy, A11 naming."""
from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from recorder.credential import CredentialError, CredentialErrorKind, TokenManager, TokenState
from recorder.ledger import Ledger
from recorder.naming import TitleMap, build_media_dir, ensure_within, sanitize_component, unique_name
from recorder.retry import RetryPolicy, request_json
from recorder.source import SourceClient, SourceConfig
from recorder.util import FileLock, StorageError, _file_lock_key, append_jsonl, write_json_atomic

ROOT = Path(__file__).resolve().parents[1]


def _jwt(exp, iat):
    def part(obj):
        data = json.dumps(obj, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
    return f"{part({'alg': 'none'})}.{part({'exp': exp, 'iat': iat})}.sig"


def _tempdir(test):
    scratch = ROOT / ".scratch"
    scratch.mkdir(exist_ok=True)
    tmp = tempfile.TemporaryDirectory(dir=scratch)
    test.addCleanup(tmp.cleanup)
    return Path(tmp.name)


class CredentialRefreshTests(unittest.TestCase):
    def test_refresh_margin_rotates_refresh_token_and_saves_state(self):
        root = _tempdir(self)
        now = 2_000_000_000.0
        old_token = _jwt(now + 500, now - 100)  # inside 600s margin
        new_token = _jwt(now + 3600, now)
        auth = root / "auth.json"
        auth.write_text(json.dumps({
            "refresh_token": "old-refresh", "api_key": "fixture-key",
            "id_token": old_token, "id_token_exp": now + 500, "id_token_iat": now - 100,
            "obtained_at": now - 100}), encoding="utf-8")
        calls = []

        def transport(url, form):
            calls.append((url, form))  # noqa: B023
            return 200, {"id_token": new_token, "refresh_token": "new-refresh"}

        manager = TokenManager.from_file(auth, "https://example.invalid/token", 600, transport=transport)
        manager._clock = lambda: now
        self.assertEqual(manager.get_valid_id_token(), new_token)
        self.assertEqual(len(calls), 1)
        self.assertIn("key=fixture-key", calls[0][0])
        self.assertEqual(calls[0][1]["refresh_token"], "old-refresh")
        self.assertEqual(manager.state.refresh_token, "new-refresh")
        self.assertEqual(manager.refresh_count, 1)
        saved = json.loads(auth.read_text(encoding="utf-8"))
        self.assertEqual(saved["refresh_token"], "new-refresh")
        self.assertEqual(saved["id_token"], new_token)
        # A valid token inside margin is not valid; a token outside margin is returned without refresh.
        self.assertEqual(manager.get_valid_id_token(), new_token)
        self.assertEqual(len(calls), 1)

    def test_concurrent_refresh_is_single_flight(self):
        root = _tempdir(self)
        now = 2_000_000_000.0
        new_token = _jwt(now + 3600, now)
        calls = []
        lock = threading.Lock()

        def transport(url, form):
            with lock:
                calls.append(form)  # noqa: B023
            time.sleep(0.05)
            return 200, {"id_token": new_token}

        manager = TokenManager(TokenState("refresh", "key"), root / "auth.json",
                               "https://example.invalid/token", transport=transport, clock=lambda: now)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: manager.get_valid_id_token(), range(8)))
        self.assertEqual(set(results), {new_token})
        self.assertEqual(len(calls), 1)
        self.assertEqual(manager.refresh_count, 1)
        self.assertFalse(manager._inflight)

    def test_stale_token_cas_refreshes_once_then_reuses_current(self):
        root = _tempdir(self)
        now = 2_000_000_000.0
        new_token = _jwt(now + 3600, now)
        calls = []
        state = TokenState("refresh", "key", id_token="tok-old", id_token_exp=now + 3600,
                           id_token_iat=now - 10, obtained_at=now - 10)

        def transport(url, form):
            calls.append(1)  # noqa: B023
            return 200, {"id_token": new_token}

        manager = TokenManager(state, root / "auth.json", "https://example.invalid/token",
                               transport=transport, clock=lambda: now)
        self.assertEqual(manager.get_valid_id_token(stale_token="tok-old"), new_token)
        self.assertEqual(manager.get_valid_id_token(stale_token="tok-old"), new_token)
        self.assertEqual(len(calls), 1)
        self.assertEqual(manager.refresh_count, 1)

    def test_refresh_error_classification_and_bounded_retries(self):
        root = _tempdir(self)
        now = 2_000_000_000.0
        cases = [
            ("invalid_grant", (400, {"error": "invalid_grant"}), CredentialErrorKind.NEEDS_REAUTH, 1),
            ("http401", (401, {}), CredentialErrorKind.NEEDS_REAUTH, 1),
            ("http403", (403, {}), CredentialErrorKind.PERMISSION_DENIED, 1),
            ("http500", (500, {}), CredentialErrorKind.TRANSIENT, 3),
            ("bad400", (400, {"error": "bad_request"}), CredentialErrorKind.INVALID_STATE, 1),
        ]
        for name, response, kind, expected_calls in cases:
            with self.subTest(name=name):
                calls = []

                # noqa: B023 - calls is rebound each iteration and consumed
                # inside this same subTest block, so late binding cannot leak.
                def transport(url, form, response=response):  # noqa: B023
                    calls.append(1)  # noqa: B023
                    return response

                manager = TokenManager(TokenState("refresh", "key"), root / f"{name}.json",
                                       "https://example.invalid/token", transport=transport,
                                       clock=lambda: now, max_refresh_attempts=3, backoff_base_s=0,
                                       backoff_cap_s=0)
                with self.assertRaises(CredentialError) as cm:
                    manager.get_valid_id_token()
                self.assertEqual(cm.exception.kind, kind)
                self.assertEqual(len(calls), expected_calls)
                self.assertFalse(manager._inflight)

        for name, exc, kind, expected_calls in [
            ("timeout", CredentialError(CredentialErrorKind.TRANSIENT, "TimeoutError"),
             CredentialErrorKind.TRANSIENT, 2),
            ("reset", ConnectionResetError("reset"), CredentialErrorKind.TRANSIENT, 2),
        ]:
            with self.subTest(name=name):
                calls = []

                def transport(url, form, exc=exc):  # noqa: B023
                    calls.append(1)  # noqa: B023
                    raise exc

                manager = TokenManager(TokenState("refresh", "key"), root / f"{name}.json",
                                       "https://example.invalid/token", transport=transport,
                                       clock=lambda: now, max_refresh_attempts=2, backoff_base_s=0,
                                       backoff_cap_s=0)
                with self.assertRaises(CredentialError) as cm:
                    manager.get_valid_id_token()
                self.assertEqual(cm.exception.kind, kind)
                self.assertEqual(len(calls), expected_calls)
                self.assertFalse(manager._inflight)


class SourceAuthReplayTests(unittest.TestCase):
    def test_401_forces_one_refresh_and_replays_once(self):
        class Tokens:
            def __init__(self):
                self.forced = []

            def get_valid_id_token(self):
                return "tok-old"

            def force_refresh(self, stale_token=None):
                self.forced.append(stale_token)
                return "tok-new"

        payload = {"episode": {"id": 18286, "live_streamings": [
            {"name": "main", "streaming_url": "https://fixture.invalid/live"}]}}
        tokens = Tokens()
        calls = []

        def get_transport(url, headers):
            calls.append(headers.get("X-Authorization"))  # noqa: B023
            if len(calls) == 1:
                return 401, {}, {}
            return 200, payload, {}

        client = SourceClient(SourceConfig("https://fixture.invalid/graphql", "https://fixture.invalid"),
                              tokens=tokens, transport=lambda *_: (500, {}, {}), get_transport=get_transport)
        stream = client.resolve_live(18286)
        self.assertEqual(stream.url, "https://fixture.invalid/live")
        self.assertEqual(calls, ["Bearer tok-old", "Bearer tok-new"])
        self.assertEqual(tokens.forced, ["tok-old"])

    def test_401_after_refresh_raises_needs_reauth(self):
        class Tokens:
            def __init__(self):
                self.forced = 0

            def get_valid_id_token(self):
                return "tok-old"

            def force_refresh(self, stale_token=None):
                self.forced += 1
                return "tok-new"

        tokens = Tokens()
        calls = []

        def get_transport(url, headers):
            calls.append(headers.get("X-Authorization"))  # noqa: B023
            return 401, {}, {}

        client = SourceClient(SourceConfig("https://fixture.invalid/graphql", "https://fixture.invalid"),
                              tokens=tokens, transport=lambda *_: (500, {}, {}), get_transport=get_transport)
        with self.assertRaises(CredentialError) as cm:
            client.resolve_live(18286)
        self.assertEqual(cm.exception.kind, CredentialErrorKind.NEEDS_REAUTH)
        self.assertEqual(tokens.forced, 1)
        self.assertEqual(calls, ["Bearer tok-old", "Bearer tok-new"])


class RetryPolicyTests(unittest.TestCase):
    def test_429_honours_retry_after_and_returns_attempts(self):
        responses = [(429, {}, {"Retry-After": "1.1"}), (429, {}, {"retry-after": "0.7"}), (200, {"ok": 1}, {})]
        sleeps = []

        def transport(url, headers, body):
            return responses.pop(0)

        result, attempts, intervals = request_json(
            transport, "https://example.invalid/api", {}, b"{}",
            policy=RetryPolicy(max_attempts=3, base_s=0.5), sleep=sleeps.append, logger=type("L", (), {"info": lambda *a, **k: None})())
        self.assertEqual(result.status, 200)
        self.assertEqual(attempts, 3)
        self.assertEqual(intervals, [1.1, 0.7])
        self.assertEqual(sleeps, [1.1, 0.7])

    def test_429_without_retry_after_is_bounded_and_uses_backoff(self):
        sleeps = []
        calls = []

        def transport(url, headers, body):
            calls.append(1)  # noqa: B023
            return 429, {}, {}

        with self.assertRaises(Exception) as cm:
            request_json(transport, "https://example.invalid/api", {}, b"{}",
                         policy=RetryPolicy(max_attempts=3, base_s=0.5, factor=2, cap_s=1.0),
                         sleep=sleeps.append, logger=type("L", (), {"info": lambda *a, **k: None})())
        self.assertEqual(cm.exception.kind, "RATE_LIMITED")
        self.assertEqual(cm.exception.attempts, 3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_5xx_retries_then_succeeds_and_404_401_are_not_retried(self):
        sleeps = []
        responses = [(503, {}, {}), (502, {}, {}), (200, {"ok": 1}, {})]
        result, attempts, intervals = request_json(
            lambda *_: responses.pop(0), "https://example.invalid/api", {}, b"{}",
            policy=RetryPolicy(max_attempts=4, base_s=0.25, factor=2, cap_s=1),
            sleep=sleeps.append, logger=type("L", (), {"info": lambda *a, **k: None})())
        self.assertEqual((result.status, attempts, intervals, sleeps), (200, 3, [0.25, 0.5], [0.25, 0.5]))
        for status, kind in ((404, "NOT_RETRYABLE"), (401, "AUTH_EXPIRED")):
            with self.subTest(status=status):
                calls = []

                def transport(url, headers, body, status=status):  # noqa: B023
                    calls.append(1)  # noqa: B023
                    return status, {}, {}

                with self.assertRaises(Exception) as cm:
                    request_json(transport, "https://example.invalid/api", {}, b"{}",
                                 policy=RetryPolicy(max_attempts=4, base_s=0.25),
                                 sleep=sleeps.append, logger=type("L", (), {"info": lambda *a, **k: None})())
                self.assertEqual(cm.exception.kind, kind)
                self.assertEqual(len(calls), 1)

    def test_connection_error_uses_bounded_transient_retries(self):
        calls = []

        def transport(url, headers, body):
            calls.append(1)  # noqa: B023
            raise ConnectionResetError("reset")

        with self.assertRaises(Exception) as cm:
            request_json(transport, "https://example.invalid/api", {}, b"{}",
                         policy=RetryPolicy(max_attempts=2, base_s=0.1, cap_s=0.1), sleep=lambda _: None,
                         logger=type("L", (), {"info": lambda *a, **k: None})())
        self.assertEqual((cm.exception.kind, cm.exception.attempts), ("TRANSIENT", 2))
        self.assertEqual(len(calls), 2)


class DiskFaultTests(unittest.TestCase):
    def test_write_and_append_faults_keep_existing_file_and_clean_tmp(self):
        root = _tempdir(self)
        target = root / "record.json"
        write_json_atomic(target, {"old": 1})
        before = target.read_bytes()
        for env_value, kind in (("ENOSPC", "DISK_FULL"), ("WRITE_FAIL", "WRITE_FAILED")):
            with self.subTest(env=env_value), patch.dict(os.environ, {"P1_FAULT_INJECT": env_value}):
                with self.assertRaises(StorageError) as cm:
                    write_json_atomic(target, {"new": 2})
                self.assertEqual(cm.exception.kind, kind)
                self.assertEqual(target.read_bytes(), before)
                self.assertEqual(list(root.glob("record.json.tmp*")), [])
        log = root / "events.jsonl"
        append_jsonl(log, {"seq": 0})
        log_before = log.read_bytes()
        for env_value, kind in (("ENOSPC", "DISK_FULL"), ("WRITE_FAIL", "WRITE_FAILED")):
            with self.subTest(kind=kind, env=env_value), patch.dict(os.environ, {"P1_FAULT_INJECT": env_value}):
                with self.assertRaises(StorageError) as cm:
                    append_jsonl(log, {"seq": 1})
                self.assertEqual(cm.exception.kind, kind)
                self.assertEqual(log.read_bytes(), log_before)

    def test_ledger_export_failure_stays_dirty_and_reconcile_recovers(self):
        root = _tempdir(self)
        db = Ledger(root / "media")
        request = {"mode": "live", "episode": "18286", "camera": "main", "quality": "best"}
        report = {"status": "PARTIAL", "exit_code": 2, "reasons": ["TEST_PARTIAL"],
                  "coverage": "PARTIAL", "attempts": []}
        with self.assertRaises(StorageError):
            with db.lease(request, 1) as (rid, work):
                with patch("recorder.ledger.write_json_atomic", side_effect=StorageError("DISK_FULL", "redacted")):
                    db.finish(rid, report)
        with db.connection() as conn:
            state, dirty, stored = conn.execute("SELECT state,dirty,report FROM runs WHERE run_id=?", (rid,)).fetchone()
        self.assertEqual(state, "PARTIAL")
        self.assertEqual(dirty, 1)
        self.assertEqual(json.loads(stored)["status"], "PARTIAL")
        work, _ = db.paths(rid)
        self.assertFalse((work / "verify.json").exists())
        result = db.reconcile()
        self.assertFalse(result["faults"])
        self.assertTrue((work / "verify.json").is_file())
        self.assertEqual(json.loads((work / "verify.json").read_text())["status"], "PARTIAL")
        with db.connection() as conn:
            self.assertEqual(conn.execute("SELECT dirty FROM runs WHERE run_id=?", (rid,)).fetchone()[0], 0)


class WindowsNamingTests(unittest.TestCase):
    def test_sanitize_component_illegal_reserved_trailing_and_length(self):
        cleaned = sanitize_component('a<>:"/\\|?*b')
        self.assertFalse(any(ch in cleaned for ch in '<>:"/\\|?*'))
        self.assertEqual(sanitize_component("CON"), "_CON")
        self.assertEqual(sanitize_component("nul.txt"), "_nul.txt")
        self.assertEqual(sanitize_component("  title.  "), "title")
        self.assertEqual(sanitize_component(".."), "untitled")
        self.assertEqual(sanitize_component("\x00\x01"), "__")
        self.assertEqual(sanitize_component("日本語🎌"), "日本語🎌")
        long = sanitize_component("あ" * 200)
        self.assertLessEqual(len(long), 80)
        self.assertEqual(long, sanitize_component("あ" * 200))

    def test_unique_name_casefold_and_numeric_suffix(self):
        self.assertEqual(unique_name("番組", {"番組"}), "番組_2")
        self.assertEqual(unique_name("Show", {"show", "SHOW_2"}), "Show_3")
        self.assertEqual(unique_name("Fresh", {"Other"}), "Fresh")

    def test_build_media_dir_is_safe_idempotent_and_unique(self):
        root = _tempdir(self)
        media = root / "media"
        first = build_media_dir(media, "CON", "live", "episode-1")
        self.assertEqual(first.parent.name, "直播")
        self.assertEqual(first.name, "_CON")
        again = build_media_dir(media, "CON", "live", "episode-1")
        self.assertEqual(again, first)
        second = build_media_dir(media, "CON", "live", "episode-2")
        self.assertEqual(second.name, "_CON_2")
        escaped = build_media_dir(media, "..", "vod", "episode-3")
        self.assertEqual(escaped.parent.name, "回放")
        self.assertEqual(escaped.name, "untitled")
        self.assertTrue(escaped.resolve().is_relative_to(media.resolve()))
        with self.assertRaises(ValueError):
            ensure_within(root / "media", root / "media_escape" / "x")

    def test_title_map_concurrent_register_is_valid_and_idempotent(self):
        root = _tempdir(self)
        tm = TitleMap(root / "media")

        def register(i):
            return tm.register(f"ep-{i}", "live", f"title-{i}", f"dir-{i}")

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(register, range(6)))
        data = tm.load()
        self.assertEqual(len(data["entries"]), 6)
        self.assertEqual(tm.find("ep-3", "live"), "dir-3")
        tm.register("ep-3", "live", "title-3", "dir-3")
        self.assertEqual(len(tm.load()["entries"]), 6)


class ConcurrencyRegressionTests(unittest.TestCase):
    def test_file_lock_key_normalization_and_missing_vs_existing(self):
        root = _tempdir(self)
        lock_path = root / "fresh" / "target.lock"
        key_missing = _file_lock_key(lock_path)

        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_bytes(b"0")
        key_existing = _file_lock_key(lock_path)
        self.assertEqual(key_missing, key_existing)

        if os.name == "nt":
            abs_str = str(lock_path.resolve())
            extended = Path("\\\\?\\" + abs_str)
            self.assertEqual(_file_lock_key(extended), key_existing)
            self.assertEqual(_file_lock_key(Path(abs_str.upper())), key_existing)
            self.assertEqual(_file_lock_key(Path(abs_str.lower())), key_existing)

    def test_file_lock_concurrent_first_create_is_mutually_exclusive(self):
        root = _tempdir(self)
        lock_path = root / "brand_new_dir" / "mutex.lock"
        state_guard = threading.Lock()
        barrier = threading.Barrier(8)
        active = 0
        max_active = 0

        def worker(_):
            nonlocal active, max_active
            barrier.wait()
            with FileLock(lock_path, timeout=15.0):
                with state_guard:
                    active += 1
                    max_active = max(max_active, active)
                try:
                    time.sleep(0.02)
                finally:
                    with state_guard:
                        active -= 1
            return True

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(worker, range(8)))

        self.assertEqual(results, [True] * 8)
        self.assertEqual(max_active, 1)
        self.assertEqual(active, 0)

    def test_ledger_concurrent_cold_init(self):
        expected_tables = {"runs", "monitored", "monitor_retry", "attempts", "artifacts"}
        for i in range(5):
            media = _tempdir(self) / f"cold_{i}"
            barrier = threading.Barrier(8)

            def init_and_query(worker_id, barrier=barrier, media=media):
                barrier.wait()
                ledger = Ledger(media)
                request = {"mode": "live", "episode": f"{1000 + worker_id}", "camera": "main", "quality": "best"}
                with ledger.lease(request, 8) as (rid, _work):
                    ledger.finish(rid, {"status": "PARTIAL", "exit_code": 2, "reasons": ["TEST"],
                                        "coverage": "PARTIAL", "attempts": []})
                with ledger.connection() as conn:
                    tables = {
                        row[0]
                        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    }
                return tables

            with ThreadPoolExecutor(max_workers=8) as pool:
                table_sets = list(pool.map(init_and_query, range(8)))

            for tables in table_sets:
                self.assertTrue(expected_tables.issubset(tables))
            with Ledger(media).connection() as conn:
                count = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
            self.assertEqual(count, 8)

    def test_ledger_existing_schema_skips_schema_lock(self):
        media = _tempdir(self) / "existing"
        first = Ledger(media)
        lock_file = first.base / ".schema.lock"
        if lock_file.exists():
            lock_file.unlink()
        # Re-opening an already-initialized ledger must not require creating .schema.lock.
        second = Ledger(media)
        self.assertFalse(lock_file.exists())
        with second.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
