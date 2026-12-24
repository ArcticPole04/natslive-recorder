"""Tests for segment_speed_probe helpers (no network)."""
import importlib.util
import sys
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "segment_speed_probe.py"
_SPEC = importlib.util.spec_from_file_location("segment_speed_probe", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
S = importlib.util.module_from_spec(_SPEC)
_ORIG_SYS_PATH = sys.path[:]
try:
    _SPEC.loader.exec_module(S)
finally:
    sys.path[:] = _ORIG_SYS_PATH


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
        import socket
        from unittest import mock
        seen = []

        def fake_connect(addr, timeout=None):
            seen.append(addr)
            raise socket.gaierror("Name or service not known")

        with mock.patch.object(S.socket, "create_connection", side_effect=fake_connect):
            rec = S.timed_get("https://invalid.example.invalid:9/x.ts", max_bytes=1024, timeout=2, mode="direct")
        self.assertEqual(seen, [("invalid.example.invalid", 9)])
        self.assertEqual(rec["mode"], "direct")
        self.assertEqual(rec["error"], "DIRECT_FAILED: gaierror")

    def test_direct_does_not_read_proxy(self):
        import os
        from unittest import mock
        seen = []

        def fake_connect(addr, timeout=None):
            seen.append(addr)
            raise ConnectionRefusedError("direct refused")

        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://10.0.0.1:8888", "HTTP_PROXY": "http://10.0.0.1:8888"}), \
             mock.patch.object(S, "proxy_from_env", side_effect=AssertionError("proxy read")), \
             mock.patch.object(S.socket, "create_connection", side_effect=fake_connect):
            rec = S.timed_get("https://direct.example.invalid:8443/x.ts", max_bytes=1024, timeout=1, mode="direct")
        self.assertEqual(seen, [("direct.example.invalid", 8443)])
        self.assertNotIn(("10.0.0.1", 8888), seen)
        self.assertEqual(rec["mode"], "direct")
        self.assertEqual(rec["error"], "DIRECT_FAILED: ConnectionRefusedError")

    def test_proxy_mode_reports_proxy_failure(self):
        from unittest import mock
        fake = {"host": "127.0.0.1", "port": 18080, "auth": None}
        seen = []

        def fake_connect(addr, timeout=None):
            seen.append(addr)
            raise TimeoutError("proxy timed out")

        with mock.patch.object(S, "proxy_from_env", return_value=fake), \
             mock.patch.object(S.socket, "create_connection", side_effect=fake_connect):
            rec = S.timed_get("https://example.invalid/x.ts", max_bytes=1024, timeout=1, mode="proxy")
        self.assertEqual(seen, [("127.0.0.1", 18080)])
        self.assertEqual(rec["mode"], "proxy")
        self.assertEqual(rec["error"], "PROXY_FAILED: TimeoutError")


if __name__ == "__main__":
    unittest.main()
