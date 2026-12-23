"""WP5: CLI top-level error keeps StorageError.kind without leaking details."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from recorder import cli
from recorder.util import StorageError


class CliErrorKindTests(unittest.TestCase):
    def test_cli_preserves_storage_error_kind_without_leaking_path(self):
        err = io.StringIO()
        failure = StorageError("DISK_FULL", "C:/secret/path", "detail")
        with patch("recorder.service.load_config", side_effect=failure), contextlib.redirect_stderr(err):
            rc = cli.main(["list"])
        self.assertEqual(rc, 1)
        payload = json.loads(err.getvalue().strip())
        self.assertEqual(payload["status"], "FATAL")
        self.assertEqual(payload["error"], "StorageError")
        self.assertEqual(payload["kind"], "DISK_FULL")
        self.assertEqual(payload["exit_code"], 1)
        self.assertNotIn("secret", err.getvalue())


if __name__ == "__main__":
    unittest.main()
