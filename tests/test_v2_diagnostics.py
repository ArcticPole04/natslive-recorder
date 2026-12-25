"""Offline unit tests for V2 streamlined 3-item diagnostics module."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from recorder.auth import AuthManager
from recorder.diagnostics import (
    LOW_DISK_FAIL_BYTES,
    LOW_DISK_WARN_BYTES,
    CheckItem,
    DiagnosticReport,
    format_diagnostic_bundle,
    run_diagnostics,
)
from recorder.remux import FfmpegTools
from recorder.util import redact

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _write_valid_auth(data_dir: Path, *, refresh_token: str, api_key: str, id_token: str = "") -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    auth_path = data_dir / "auth.json"
    payload = {
        "refresh_token": refresh_token,
        "api_key": api_key,
        "id_token": id_token,
        "id_token_exp": 0,
        "id_token_iat": 0,
        "obtained_at": 0,
    }
    auth_path.write_text(json.dumps(payload), encoding="utf-8")
    return auth_path


class DiagnosticsTests(unittest.TestCase):
    def _ready_tools(self, root: Path) -> FfmpegTools:
        ffmpeg = root / "ffmpeg.exe"
        ffprobe = root / "ffprobe.exe"
        ffmpeg.write_bytes(b"")
        ffprobe.write_bytes(b"")
        return FfmpegTools(ffmpeg=ffmpeg, ffprobe=ffprobe, source="tools")

    def test_all_ready_returns_ok_and_no_legacy_engines(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_dir = root / "recordings"
            out_dir.mkdir()
            secret_refresh = "REFRESH_SECRET_VALUE_ABC123456789"
            secret_key = "AIzaSyFAKEKEY_SECRET_987654321"
            secret_id = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.sig_secret_value"
            _write_valid_auth(
                data_dir,
                refresh_token=secret_refresh,
                api_key=secret_key,
                id_token=secret_id,
            )
            manager = AuthManager(data_dir=data_dir)
            tools = self._ready_tools(root)

            with (
                patch.object(
                    manager,
                    "acl_status",
                    return_value={"exists": True, "file_broad": False, "dir_broad": False, "principals": []},
                ),
                patch("recorder.diagnostics.shutil.disk_usage", return_value=_DiskUsage(100 * 1024**3, 10 * 1024**3, 90 * 1024**3)),
            ):
                report = run_diagnostics(
                    data_dir,
                    out_dir,
                    repo_root=root,
                    auth_manager=manager,
                    ffmpeg_tools=tools,
                )

            self.assertTrue(report.ok)
            self.assertEqual(report.summary, "ready")
            keys = [c.key for c in report.checks]
            self.assertEqual(keys, ["auth", "ffmpeg", "output_dir", "database"])
            self.assertTrue(all(c.status == "ok" for c in report.checks))

            serialized = json.dumps(report.to_dict(), ensure_ascii=False)
            bundle = format_diagnostic_bundle(report)
            for text in (serialized, bundle):
                lower = text.lower()
                self.assertNotIn("streamlink", lower)
                self.assertNotIn("nm3u8dl", lower)
                self.assertNotIn("n_m3u8dl", lower)
                self.assertNotIn(secret_refresh, text)
                self.assertNotIn(secret_key, text)
                self.assertNotIn(secret_id, text)

    def test_auth_broad_acl_warns_limited(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_dir = root / "recordings"
            out_dir.mkdir()
            _write_valid_auth(data_dir, refresh_token="tok_broad_123456", api_key="key_broad_123456")
            manager = AuthManager(data_dir=data_dir)
            tools = self._ready_tools(root)

            with (
                patch.object(
                    manager,
                    "acl_status",
                    return_value={"exists": True, "file_broad": True, "dir_broad": False, "principals": ["S-1-5-32-545"]},
                ),
                patch("recorder.diagnostics.shutil.disk_usage", return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3)),
            ):
                report = run_diagnostics(
                    data_dir,
                    out_dir,
                    repo_root=root,
                    auth_manager=manager,
                    ffmpeg_tools=tools,
                )

            self.assertTrue(report.ok)
            self.assertEqual(report.summary, "limited")
            auth_check = report.checks[0]
            self.assertEqual(auth_check.key, "auth")
            self.assertEqual(auth_check.status, "warn")

    def test_missing_and_corrupt_auth_fail_without_leaking_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_dir = root / "recordings"
            out_dir.mkdir()
            tools = self._ready_tools(root)

            with patch("recorder.diagnostics.shutil.disk_usage", return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3)):
                missing_report = run_diagnostics(data_dir, out_dir, repo_root=root, ffmpeg_tools=tools)

            self.assertFalse(missing_report.ok)
            self.assertEqual(missing_report.summary, "blocked")
            self.assertEqual(missing_report.checks[0].status, "fail")

            # Corrupt auth.json containing secret-like strings
            data_dir.mkdir(parents=True, exist_ok=True)
            secret_tok = "LEAK_ME_REFRESH_TOKEN_XYZ99999"
            secret_api = "LEAK_ME_API_KEY_XYZ99999"
            (data_dir / "auth.json").write_text(
                f'{{"refresh_token": "{secret_tok}", "api_key": "{secret_api}"',
                encoding="utf-8",
            )
            with patch("recorder.diagnostics.shutil.disk_usage", return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3)):
                corrupt_report = run_diagnostics(data_dir, out_dir, repo_root=root, ffmpeg_tools=tools)

            self.assertFalse(corrupt_report.ok)
            self.assertEqual(corrupt_report.summary, "blocked")
            self.assertEqual(corrupt_report.checks[0].status, "fail")

            dump = json.dumps(corrupt_report.to_dict(), ensure_ascii=False)
            bundle = format_diagnostic_bundle(corrupt_report)
            for text in (dump, bundle):
                self.assertNotIn(secret_tok, text)
                self.assertNotIn(secret_api, text)
                self.assertNotIn("refresh_token", text)
                self.assertNotIn("api_key", text)

    def test_missing_ffmpeg_or_ffprobe_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_dir = root / "recordings"
            out_dir.mkdir()
            _write_valid_auth(data_dir, refresh_token="tok_1234567890", api_key="key_1234567890")
            manager = AuthManager(data_dir=data_dir)
            ffmpeg = root / "ffmpeg.exe"
            ffmpeg.write_bytes(b"")

            for tools in (
                FfmpegTools(ffmpeg=None, ffprobe=None, source="missing"),
                FfmpegTools(ffmpeg=ffmpeg, ffprobe=None, source="tools"),
                FfmpegTools(ffmpeg=None, ffprobe=ffmpeg, source="tools"),
            ):
                with (
                    patch.object(
                        manager,
                        "acl_status",
                        return_value={"exists": True, "file_broad": False, "dir_broad": False, "principals": []},
                    ),
                    patch("recorder.diagnostics.shutil.disk_usage", return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3)),
                ):
                    report = run_diagnostics(
                        data_dir,
                        out_dir,
                        repo_root=root,
                        auth_manager=manager,
                        ffmpeg_tools=tools,
                    )
                self.assertFalse(report.ok)
                self.assertEqual(report.summary, "blocked")
                self.assertEqual(report.checks[1].key, "ffmpeg")
                self.assertEqual(report.checks[1].status, "fail")

    def test_output_dir_probe_write_and_disk_thresholds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_dir = root / "recordings"
            out_dir.mkdir()
            _write_valid_auth(data_dir, refresh_token="tok_1234567890", api_key="key_1234567890")
            manager = AuthManager(data_dir=data_dir)
            tools = self._ready_tools(root)

            # 1. probe_write=False never touches the filesystem
            with (
                patch.object(
                    manager,
                    "acl_status",
                    return_value={"exists": True, "file_broad": False, "dir_broad": False, "principals": []},
                ),
                patch("recorder.diagnostics.shutil.disk_usage", return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3)),
                patch("recorder.diagnostics._probe_dir_writable", side_effect=AssertionError("must not probe")),
            ):
                ro_report = run_diagnostics(
                    data_dir,
                    out_dir,
                    repo_root=root,
                    probe_write=False,
                    auth_manager=manager,
                    ffmpeg_tools=tools,
                )
            self.assertTrue(ro_report.ok)
            self.assertEqual(list(out_dir.iterdir()), [])
            self.assertFalse(ro_report.technical["output_write_probed"])

            # 2. PermissionError during probe_write -> fail
            with (
                patch.object(
                    manager,
                    "acl_status",
                    return_value={"exists": True, "file_broad": False, "dir_broad": False, "principals": []},
                ),
                patch("recorder.diagnostics.shutil.disk_usage", return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3)),
                patch("pathlib.Path.open", side_effect=PermissionError("denied")),
            ):
                perm_report = run_diagnostics(
                    data_dir,
                    out_dir,
                    repo_root=root,
                    probe_write=True,
                    auth_manager=manager,
                    ffmpeg_tools=tools,
                )
            self.assertFalse(perm_report.ok)
            self.assertEqual(perm_report.checks[2].status, "fail")
            self.assertIn("PermissionError", perm_report.checks[2].detail)

            # 3. Low disk (< 2 GB) -> warn / limited
            with (
                patch.object(
                    manager,
                    "acl_status",
                    return_value={"exists": True, "file_broad": False, "dir_broad": False, "principals": []},
                ),
                patch(
                    "recorder.diagnostics.shutil.disk_usage",
                    return_value=_DiskUsage(10 * 1024**3, 9 * 1024**3, LOW_DISK_WARN_BYTES - 1),
                ),
            ):
                warn_report = run_diagnostics(
                    data_dir,
                    out_dir,
                    repo_root=root,
                    probe_write=False,
                    auth_manager=manager,
                    ffmpeg_tools=tools,
                )
            self.assertTrue(warn_report.ok)
            self.assertEqual(warn_report.summary, "limited")
            self.assertEqual(warn_report.checks[2].status, "warn")

            # 4. Critical low disk (< 0.5 GB) -> fail / blocked
            with (
                patch.object(
                    manager,
                    "acl_status",
                    return_value={"exists": True, "file_broad": False, "dir_broad": False, "principals": []},
                ),
                patch(
                    "recorder.diagnostics.shutil.disk_usage",
                    return_value=_DiskUsage(10 * 1024**3, 10 * 1024**3, LOW_DISK_FAIL_BYTES - 1),
                ),
            ):
                fail_report = run_diagnostics(
                    data_dir,
                    out_dir,
                    repo_root=root,
                    probe_write=False,
                    auth_manager=manager,
                    ffmpeg_tools=tools,
                )
            self.assertFalse(fail_report.ok)
            self.assertEqual(fail_report.summary, "blocked")
            self.assertEqual(fail_report.checks[2].status, "fail")

    def test_to_dict_json_serializable_and_bundle_formatted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_dir = root / "recordings"
            out_dir.mkdir()
            _write_valid_auth(data_dir, refresh_token="tok_json_123456", api_key="key_json_123456")
            manager = AuthManager(data_dir=data_dir)
            tools = self._ready_tools(root)

            with (
                patch.object(
                    manager,
                    "acl_status",
                    return_value={"exists": True, "file_broad": False, "dir_broad": False, "principals": []},
                ),
                patch("recorder.diagnostics.shutil.disk_usage", return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3)),
            ):
                report = run_diagnostics(
                    data_dir,
                    out_dir,
                    repo_root=root,
                    auth_manager=manager,
                    ffmpeg_tools=tools,
                )

            payload = report.to_dict()
            roundtrip = json.loads(json.dumps(payload, ensure_ascii=False))
            self.assertEqual(roundtrip["summary"], "ready")
            self.assertEqual(len(roundtrip["checks"]), 4)

            bundle = format_diagnostic_bundle(report)
            self.assertIn("综合结论: ready (ok=True)", bundle)
            self.assertIn("账号凭据", bundle)
            self.assertIn("FFmpeg 封装工具", bundle)
            self.assertIn("成片输出目录", bundle)
            self.assertIn("节目表与本地记录", bundle)
            self.assertIn("[技术信息]", bundle)

    @unittest.skipUnless(os.name == "nt", "Windows ACL test")
    def test_probe_write_false_does_not_rewrite_broad_auth_acl(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_dir = root / "recordings"
            out_dir.mkdir()
            auth_path = _write_valid_auth(
                data_dir,
                refresh_token="tok_acl_ro_1234567890",
                api_key="key_acl_ro_1234567890",
            )
            manager = AuthManager(data_dir=data_dir)
            tools = self._ready_tools(root)

            # Explicitly grant BUILTIN\Users read access so ACL is broad.
            grant = subprocess.run(
                ["icacls", str(auth_path), "/grant", "*S-1-5-32-545:(R)"],
                capture_output=True,
                encoding="mbcs",
                errors="replace",
                check=False,
            )
            if grant.returncode != 0:
                self.skipTest(f"icacls /grant unavailable: {grant.stderr or grant.stdout}")
            try:
                before_acl = manager.acl_status()
                self.assertTrue(before_acl["file_broad"])

                with patch(
                    "recorder.diagnostics.shutil.disk_usage",
                    return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3),
                ):
                    report = run_diagnostics(
                        data_dir,
                        out_dir,
                        repo_root=root,
                        probe_write=False,
                        auth_manager=manager,
                        ffmpeg_tools=tools,
                    )

                auth_check = report.checks[0]
                self.assertEqual(auth_check.key, "auth")
                self.assertEqual(auth_check.status, "warn")
                self.assertTrue(report.ok)

                after_acl = manager.acl_status()
                self.assertTrue(after_acl["file_broad"])
            finally:
                subprocess.run(
                    ["icacls", str(auth_path), "/remove:g", "*S-1-5-32-545"],
                    capture_output=True,
                    encoding="mbcs",
                    errors="replace",
                    check=False,
                )

    def test_redact_json_quoted_secrets(self):
        raw = '{"refresh_token": "AbCdEf1234567890", "api_key": "AIzaSyFakeKey123456789"}'
        redacted = redact(raw)
        self.assertNotIn("AbCdEf1234567890", redacted)
        self.assertNotIn("AIzaSyFakeKey123456789", redacted)

    def test_format_diagnostic_bundle_redacts_absolute_paths_and_usernames(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / ".natslive-data"
            out_dir = root / "recordings"
            out_dir.mkdir()
            _write_valid_auth(data_dir, refresh_token="tok_path_123456", api_key="key_path_123456")
            manager = AuthManager(data_dir=data_dir)
            tools = self._ready_tools(root)

            with (
                patch.object(
                    manager,
                    "acl_status",
                    return_value={"exists": True, "file_broad": False, "dir_broad": False, "principals": []},
                ),
                patch(
                    "recorder.diagnostics.shutil.disk_usage",
                    return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3),
                ),
            ):
                report = run_diagnostics(
                    data_dir,
                    out_dir,
                    repo_root=root,
                    auth_manager=manager,
                    ffmpeg_tools=tools,
                )

            # Technical dict must still keep raw paths for --json consumers.
            self.assertEqual(report.technical["data_dir"], str(data_dir))
            self.assertEqual(report.technical["output_dir"], str(out_dir))

            # Inject synthetic paths containing usernames, UNC, forward-slash drive, POSIX user path, and URL.
            report.technical["extra_win_path"] = r"C:\Users\alice\secret\ffmpeg.exe"
            report.technical["extra_win_sample"] = r"C:\Users\alice\secret\ffmpeg.exe"
            report.technical["extra_win_slash"] = "D:/Users/alice/archive/notes.txt"
            report.technical["extra_win_user_root"] = r"C:\Users\alice"
            report.technical["extra_unc"] = r"\\server01\share\alice\output"
            report.technical["extra_posix_user"] = "/home/alice/secret/config.json"
            report.technical["extra_posix_root"] = "/Users/alice"
            report.technical["extra_url"] = "https://api.natslive.jp/api/graphql"

            bundle = format_diagnostic_bundle(report)
            # No raw paths, no usernames, no drive-letter absolute paths.
            self.assertNotIn(str(data_dir), bundle)
            self.assertNotIn(str(out_dir), bundle)
            self.assertNotIn("alice", bundle)
            self.assertNotIn("C:\\", bundle)
            self.assertNotIn("D:/", bundle)
            self.assertNotIn("\\\\server01", bundle)
            self.assertNotIn("/home/", bundle)
            self.assertNotIn("/Users/", bundle)
            self.assertNotRegex(bundle, r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]")

            # Readable basenames and check conclusions must remain.
            self.assertIn("<local>/.natslive-data", bundle)
            self.assertIn("<local>/recordings", bundle)
            self.assertIn("<local>/ffmpeg.exe", bundle)
            self.assertIn("<redacted_path>/ffmpeg.exe", bundle)
            self.assertIn("<redacted_path>/notes.txt", bundle)
            self.assertIn("<redacted_path>/output", bundle)
            self.assertIn("<redacted_path>/config.json", bundle)
            self.assertIn("https://api.natslive.jp/", bundle)
            self.assertIn("[URL_REDACTED]", bundle)
            self.assertIn("综合结论: ready (ok=True)", bundle)
            self.assertIn("账号凭据", bundle)
            self.assertIn("FFmpeg 封装工具", bundle)
            self.assertIn("成片输出目录", bundle)

    def test_database_write_probe_and_recent_sync_error(self):
        import sqlite3
        from recorder.db import AppDB

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_dir = root / "recordings"
            out_dir.mkdir()
            db = AppDB(data_dir)
            db.close()
            _write_valid_auth(data_dir, refresh_token="tok_db_123456", api_key="key_db_123456")
            manager = AuthManager(data_dir=data_dir)
            tools = self._ready_tools(root)

            # 1. Real WAL write probe succeeds and leaves no stray probe table.
            with (
                patch.object(
                    manager,
                    "acl_status",
                    return_value={"exists": True, "file_broad": False, "dir_broad": False, "principals": []},
                ),
                patch("recorder.diagnostics.shutil.disk_usage", return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3)),
            ):
                ok_report = run_diagnostics(
                    data_dir,
                    out_dir,
                    repo_root=root,
                    probe_write=True,
                    auth_manager=manager,
                    ffmpeg_tools=tools,
                )
            self.assertTrue(ok_report.ok)
            self.assertEqual(ok_report.summary, "ready")
            self.assertTrue(ok_report.technical["db_writable"])
            with db.connection() as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("_diag_write_probe", tables)

            # 2. recent_sync_error prevents green "ready" and reports warn/limited (redacted).
            with (
                patch.object(
                    manager,
                    "acl_status",
                    return_value={"exists": True, "file_broad": False, "dir_broad": False, "principals": []},
                ),
                patch("recorder.diagnostics.shutil.disk_usage", return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3)),
            ):
                warn_report = run_diagnostics(
                    data_dir,
                    out_dir,
                    repo_root=root,
                    probe_write=True,
                    auth_manager=manager,
                    ffmpeg_tools=tools,
                    recent_sync_error="sqlite readonly https://api.natslive.jp/x?token=SECRET1234567890",
                )
            self.assertTrue(warn_report.ok)
            self.assertEqual(warn_report.summary, "limited")
            db_check = next(c for c in warn_report.checks if c.key == "database")
            self.assertEqual(db_check.status, "warn")
            self.assertNotIn("SECRET1234567890", db_check.detail)

            # 3. Simulated sqlite3.OperationalError during write probe reports fail/blocked.
            class _FailingConn:
                in_transaction = False

                def execute(self, *_args, **_kwargs):
                    raise sqlite3.OperationalError("attempt to write a readonly database")

                def close(self) -> None:
                    pass

            with (
                patch.object(
                    manager,
                    "acl_status",
                    return_value={"exists": True, "file_broad": False, "dir_broad": False, "principals": []},
                ),
                patch("recorder.diagnostics.shutil.disk_usage", return_value=_DiskUsage(50 * 1024**3, 10 * 1024**3, 40 * 1024**3)),
                patch("recorder.diagnostics.sqlite3.connect", return_value=_FailingConn()),
            ):
                fail_report = run_diagnostics(
                    data_dir,
                    out_dir,
                    repo_root=root,
                    probe_write=True,
                    auth_manager=manager,
                    ffmpeg_tools=tools,
                )
            self.assertFalse(fail_report.ok)
            self.assertEqual(fail_report.summary, "blocked")
            self.assertEqual(fail_report.technical["db_writable"], False)
            db_fail = next(c for c in fail_report.checks if c.key == "database")
            self.assertEqual(db_fail.status, "fail")

    def test_bundle_redacts_general_posix_paths_and_passwords(self):
        report = DiagnosticReport(
            ok=True,
            summary="ready",
            checks=(
                CheckItem(
                    key="database",
                    label="本地数据库与排期同步",
                    status="warn",
                    summary="同步失败",
                    detail="opened /var/lib/natslive/alice/app.sqlite failed password=SuperSecretPass123 token=short12",
                ),
            ),
            technical={
                "data_dir": "/c/Users/alice/.natslive-data",
                "output_dir": "/srv/natslive/alice/recordings",
                "note": "path /srv/natslive/alice/data and /opt/app/bob/file.log",
            },
        )
        bundle = format_diagnostic_bundle(report)
        self.assertNotIn("alice", bundle)
        self.assertNotIn("bob", bundle)
        self.assertNotIn("/var/lib/", bundle)
        self.assertNotIn("/srv/natslive/", bundle)
        self.assertNotIn("SuperSecretPass123", bundle)
        self.assertNotIn("short12", bundle)
        self.assertIn("<redacted_path>/app.sqlite", bundle)
        self.assertIn("<redacted_path>/data", bundle)
        self.assertIn("<redacted_path>/file.log", bundle)

    def test_read_only_proxy_readers_see_live_wal_and_stay_zero_write_when_closed(self):
        from recorder.commands import _read_proxy_settings
        from recorder.db import AppDB

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_dir = root / "recordings"
            out_dir.mkdir()

            db = AppDB(data_dir)
            db.pin_connection()
            try:
                db.set_settings({"proxy_mode": "custom", "proxy_url": "http://alice:Secret123@127.0.0.1:1111"})
                # Force checkpoint, then write an uncheckpointed WAL update while connection stays pinned
                with db.connection() as conn:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                db.set_settings({"proxy_mode": "none"})
                # Live WAL (-shm present): both read-only readers MUST observe latest "none"
                mode, _url = _read_proxy_settings(data_dir, read_only=True)
                self.assertEqual(mode, "none")
                rep = run_diagnostics(data_dir, out_dir, repo_root=root, probe_write=False)
                self.assertEqual(rep.technical["proxy"], "none")
                self.assertNotIn("Secret123", format_diagnostic_bundle(rep))
            finally:
                db.close()

            # Cleanly closed DB (no -shm): read-only readers must create ZERO -wal/-shm files
            before_files = sorted(p.name for p in data_dir.iterdir())
            mode_closed, _ = _read_proxy_settings(data_dir, read_only=True)
            self.assertEqual(mode_closed, "none")
            rep_closed = run_diagnostics(data_dir, out_dir, repo_root=root, probe_write=False)
            self.assertEqual(rep_closed.technical["proxy"], "none")
            after_files = sorted(p.name for p in data_dir.iterdir())
            self.assertEqual(before_files, after_files)


if __name__ == "__main__":
    unittest.main()
