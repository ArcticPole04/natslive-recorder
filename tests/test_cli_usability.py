"""Offline tests for CLI usability, fail-fast verify guards, auth error detail, and storage formatting."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from recorder import cli, service, storage as storage_mod
from recorder.credential import CredentialError, CredentialErrorKind, describe_credential_error, parse_auth_file
from recorder.ledger import Ledger


class CliUsabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cfg_path = self.tmp / "config.toml"
        self.media_root = self.tmp / "media"
        self.auth_path = self.tmp / "auth_state.json"
        self.cfg_path.write_text(
            f'[paths]\nmedia_root = "{self.media_root.as_posix()}"\n'
            f'auth_state = "{self.auth_path.as_posix()}"\n'
            f'work_dir = "state"\nlog_dir = "logs"\n',
            encoding="utf-8",
        )

    def test_verify_fail_fast_missing_product_creates_no_dirs(self) -> None:
        work = self.tmp / "should_not_exist"
        pl = self.tmp / "ok.m3u8"
        pl.write_text("#EXTM3U\n#EXT-X-ENDLIST\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main([
                "--config", str(self.cfg_path), "verify",
                "--task", "t1", "--product", str(self.tmp / "nope.ts"),
                "--playlist", str(pl), "--work", str(work),
            ])
        self.assertEqual(rc, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "FATAL")
        self.assertEqual(payload["reasons"], ["NO_PRODUCT"])
        self.assertTrue(payload["diagnostic_only"])
        self.assertIn("未创建", payload["note"])
        self.assertFalse(work.exists())

    def test_verify_fail_fast_missing_playlist_creates_no_dirs(self) -> None:
        work = self.tmp / "should_not_exist_pl"
        prod = self.tmp / "a.ts"
        prod.write_bytes(b"1234")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main([
                "--config", str(self.cfg_path), "verify",
                "--task", "t2", "--product", str(prod),
                "--playlist", str(self.tmp / "missing.m3u8"), "--work", str(work),
            ])
        self.assertEqual(rc, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["reasons"], ["PLAYLIST_MISSING"])
        self.assertTrue(payload["diagnostic_only"])
        self.assertFalse(work.exists())

    def test_verify_fail_fast_nonexistent_parent_work_dir(self) -> None:
        prod = self.tmp / "a.ts"
        prod.write_bytes(b"1234")
        pl = self.tmp / "ok.m3u8"
        pl.write_text("#EXTM3U\n#EXT-X-ENDLIST\n", encoding="utf-8")
        bad_work = self.tmp / "missing_parent" / "nested_work"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main([
                "--config", str(self.cfg_path), "verify",
                "--task", "t3", "--product", str(prod),
                "--playlist", str(pl), "--work", str(bad_work),
            ])
        self.assertEqual(rc, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["reasons"], ["INVALID_WORK_DIR"])
        self.assertFalse(bad_work.parent.exists())

    def test_verify_manual_valid_fixture_adds_diagnostic_note(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        prod = repo_root / "tests" / "fixtures" / "sl863" / "ok.ts"
        pl = repo_root / "tests" / "fixtures" / "sl863" / "ok.m3u8"
        work = self.tmp / "vwork"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main([
                "--config", str(self.cfg_path), "verify",
                "--task", "t4", "--product", str(prod),
                "--playlist", str(pl), "--work", str(work),
            ])
        self.assertEqual(rc, 2)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "UNKNOWN")
        self.assertEqual(payload["reasons"], ["UNBOUND_MANUAL_INPUT"])
        self.assertTrue(payload["diagnostic_only"])
        self.assertIn("仅作诊断参考", payload["note"])

    def test_auth_setup_missing_file_gives_clear_redacted_detail(self) -> None:
        missing = self.tmp / "secret_dir_name" / "does_not_exist.json"
        with self.assertRaises(CredentialError) as ctx:
            parse_auth_file(missing)
        self.assertEqual(ctx.exception.kind, CredentialErrorKind.INVALID_STATE)
        self.assertIn("不存在", describe_credential_error(ctx.exception))
        self.assertNotIn("secret_dir_name", describe_credential_error(ctx.exception))

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--config", str(self.cfg_path), "auth-setup", "--from-file", str(missing)])
        self.assertEqual(rc, 1)
        self.assertIn("credential error: INVALID_STATE", err.getvalue())
        self.assertIn("导入文件不存在", err.getvalue())
        self.assertNotIn("secret_dir_name", err.getvalue())

    def test_list_empty_prints_valid_json_and_stderr_hint(self) -> None:
        class _FakeClient:
            def list_on_air(self):
                return []

        out, err = io.StringIO(), io.StringIO()
        with patch.object(service, "make_tokens", return_value=object()), \
             patch.object(service, "make_source", return_value=_FakeClient()), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--config", str(self.cfg_path), "list"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue()), [])
        self.assertIn("当前无在播节目", err.getvalue())

    def test_storage_formats_kb_and_sorts_candidates_descending(self) -> None:
        self.assertEqual(cli._fmt_bytes(0), "0 B")
        self.assertEqual(cli._fmt_bytes(512), "512 B")
        self.assertEqual(cli._fmt_bytes(4096), "4.0 KB")
        self.assertEqual(cli._fmt_bytes(2 * 1048576), "2.0 MB")

        ledger = Ledger(self.media_root)
        with ledger.lease({"mode": "live", "camera": "main", "quality": "best", "episode": "101"}, 4) as (rid_small, work_small):
            (work_small / "a000").mkdir(parents=True, exist_ok=True)
            (work_small / "a000" / "tiny.log").write_bytes(b"x" * 2048)
            ledger.finish(rid_small, {"status": "FATAL", "exit_code": 1, "reasons": ["FAIL"]})
        with ledger.lease({"mode": "live", "camera": "main", "quality": "best", "episode": "102"}, 4) as (rid_big, work_big):
            (work_big / "a000").mkdir(parents=True, exist_ok=True)
            (work_big / "a000" / "capture.ts").write_bytes(b"y" * (2 * 1048576))
            ledger.finish(rid_big, {"status": "FATAL", "exit_code": 1, "reasons": ["STOP"]})

        info = storage_mod.inspect_storage(self.media_root)
        self.assertEqual([c["run_id"] for c in info["candidates"]], [rid_big, rid_small])

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["--config", str(self.cfg_path), "storage"])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("2.0 MB", text)
        self.assertIn("2.0 KB", text)
        self.assertLess(text.index(rid_big), text.index(rid_small))

    def test_configure_utf8_stdio_handles_stringio_safely(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            cli._configure_utf8_stdio()
