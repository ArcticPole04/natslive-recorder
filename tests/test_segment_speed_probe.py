"""Tests for segment_speed_probe helpers (no network)."""
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(TOOLS))

import segment_speed_probe as S  # noqa: E402


class GidTests(unittest.TestCase):
    def test_numeric_to_gid(self):
        self.assertEqual(S.episode_gid(18280), "RXBpc29kZS0xODI4MA==")
        self.assertEqual(S.episode_gid("RXBpc29kZS0xODI4MA=="), "RXBpc29kZS0xODI4MA==")


class ThroughputTests(unittest.TestCase):
    def test_mbps(self):
        self.assertEqual(S.throughput_mbps(1_048_576, 1.0), 8.389)
        self.assertEqual(S.throughput_mbps(1000, 0), 0.0)


class RedactionTests(unittest.TestCase):
    def test_no_path_or_query_leaked(self):
        out = S.redact("https://cdn.example/natslive/secret-uuid/primary_00001.ts?token=abc")
        self.assertEqual(out["host"], "cdn.example")
        self.assertTrue(out["has_query"])  # presence is recorded, value is not
        self.assertNotIn("token", str(out))
        self.assertNotIn("natslive", str(out))


    def test_no_path_tail_or_exception_text(self):
        from unittest.mock import patch
        url = "https://example.invalid/path/opaque-private-part.ts?x=opaque-private-part"
        with patch.object(S.socket, "create_connection", side_effect=OSError(url)):
            result = S.timed_get(url, mode="direct")
        self.assertNotIn("opaque-private-part", str(result))
        self.assertNotIn("opaque-private-part", str(S.redact(url)))
        self.assertIn("DIRECT_FAILED", result["error"])


class ErrorTests(unittest.TestCase):
    def test_invalid_host_is_error_not_crash(self):
        rec = S.timed_get("https://127.0.0.1:9/x.ts", max_bytes=1024, timeout=2, mode="direct")
        self.assertEqual(rec["mode"], "direct")
        self.assertTrue(rec["error"].startswith("DIRECT_FAILED"))

    def test_direct_does_not_read_proxy(self):
        from unittest import mock
        with mock.patch.object(S, "proxy_from_env", side_effect=AssertionError("proxy read")):
            rec = S.timed_get("https://127.0.0.1:9/x.ts", max_bytes=1024, timeout=1, mode="direct")
        self.assertTrue(rec["error"].startswith("DIRECT_FAILED"))

    def test_proxy_mode_reports_proxy_failure(self):
        from unittest import mock
        fake = {"host": "127.0.0.1", "port": 9, "auth": None}
        with mock.patch.object(S, "proxy_from_env", return_value=fake):
            rec = S.timed_get("https://example.invalid/x.ts", max_bytes=1024, timeout=1, mode="proxy")
        self.assertEqual(rec["mode"], "proxy")
        self.assertTrue(rec["error"].startswith("PROXY_FAILED"))


if __name__ == "__main__":
    unittest.main()
