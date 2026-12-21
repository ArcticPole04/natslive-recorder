"""Transient network retry scheme: probe gql/token, CredentialError detail, SourceClient."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import ssl
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from recorder.credential import CredentialError, CredentialErrorKind, default_transport
from recorder.retry import RetryError, RetryPolicy
from recorder.source import SourceClient, SourceConfig

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "scripts" / "live_window_probe.py"


def load_probe():
    spec = importlib.util.spec_from_file_location("lwp_retry_under_test", PROBE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Response:
    status = 200
    def __init__(self, payload):
        self._data = json.dumps(payload).encode()

    def read(self):
        return self._data


class FakeOp:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def open(self, request, timeout=None):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else self.outcomes
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def ssl_eof():
    return urllib.error.URLError(ssl.SSLEOFError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred"))


class RetryNetworkTests(unittest.TestCase):
    def test_recovers_after_transient_errors_and_logs_attempts(self):
        mod = load_probe()
        calls, sleeps = [], []
        clock = [0.0]

        def fn():
            calls.append(1)
            if len(calls) < 3:
                raise ssl_eof()
            return "ok"

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result, attempts = mod.retry_network("graphql", fn, attempts=6, base_s=2, cap_s=16,
                                                 budget_s=90, sleep=lambda d: (sleeps.append(d), clock.__setitem__(0, clock[0] + d)),
                                                 now=lambda: clock[0])
        self.assertEqual((result, attempts), ("ok", 3))
        self.assertEqual(sleeps, [2, 4])
        self.assertIn("recovered stage=graphql attempts=3", err.getvalue())

    def test_all_attempts_bounded_and_non_transient_not_retried(self):
        mod = load_probe()
        calls, sleeps = [], []
        clock = [0.0]

        def always_fail():
            calls.append(1)
            raise ssl_eof()

        with self.assertRaises(mod.ProbeNetworkFailure) as cm:
            mod.retry_network("graphql", always_fail, attempts=6, base_s=2, cap_s=16, budget_s=90,
                              sleep=lambda d: (sleeps.append(d), clock.__setitem__(0, clock[0] + d)),
                              now=lambda: clock[0])
        self.assertEqual((cm.exception.stage, cm.exception.attempts), ("graphql", 6))
        self.assertEqual(len(calls), 6)
        self.assertEqual(sleeps, [2, 4, 8, 16, 16])
        self.assertEqual(sum(sleeps), 46.0)
        self.assertIsInstance(cm.exception.cause, urllib.error.URLError)

        calls2 = []
        with self.assertRaises(mod.ProbeNetworkFailure) as cm2:
            mod.retry_network("graphql", lambda: (_ for _ in ()).throw(ValueError("logic")),
                              attempts=6, base_s=2, sleep=lambda _: None, now=lambda: 0)
        self.assertEqual(cm2.exception.attempts, 1)
        self.assertEqual(calls2, [])

        def transient_credential_error():
            if not calls2:
                calls2.append(1)
                raise CredentialError(CredentialErrorKind.TRANSIENT, "URLError: SSLEOFError")
            return "token"

        res, n = mod.retry_network("token_refresh", transient_credential_error, attempts=3,
                                   base_s=1, cap_s=2, sleep=lambda _: None, now=lambda: 0)
        self.assertEqual((res, n), ("token", 2))

    def test_time_budget_stops_before_sleep_over_budget(self):
        mod = load_probe()
        clock = [0.0]
        calls = []

        def slow_fail():
            calls.append(1)
            clock[0] += 40.0
            raise ssl_eof()

        sleeps = []
        with self.assertRaises(mod.ProbeNetworkFailure) as cm:
            mod.retry_network("graphql", slow_fail, attempts=6, base_s=2, cap_s=16, budget_s=90,
                              sleep=lambda d: (sleeps.append(d), clock.__setitem__(0, clock[0] + d)),
                              now=lambda: clock[0])
        self.assertEqual(cm.exception.attempts, 3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [2, 4])


class ProbeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mod = load_probe()
        self.mod.EVID = str(Path(self.tmp.name) / "live_probe.jsonl")
        self.mod.PROBE_RETRY_ATTEMPTS = 3
        self.mod.PROBE_RETRY_BASE_S = 0.0
        self.mod.PROBE_RETRY_CAP_S = 0.0
        self.mod.PROBE_RETRY_BUDGET_S = 10.0

    def test_gql_recovers_then_normal_classification(self):
        op = FakeOp([ssl_eof(), ssl_eof(), Response({"data": {"onAirEpisodes": {"edges": []},
                                                             "scheduledEpisodes": {"edges": []}}})])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = self.mod.probe_or_record(op, "tok")
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().strip(), "NO_LIVE")
        self.assertIn("recovered stage=graphql attempts=3", err.getvalue())
        self.assertEqual(op.calls, 3)
        self.assertFalse(Path(self.mod.EVID).exists())

    def test_exhausted_gql_returns_probe_error_with_attempts_and_long_term_state(self):
        op = FakeOp([ssl_eof(), ssl_eof(), ssl_eof()])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.mod.probe_or_record(op, "tok")
        self.assertEqual(rc, 1)
        line = out.getvalue().strip()
        self.assertTrue(line.startswith("PROBE_ERROR stage=graphql URLError:"))
        self.assertIn("attempts=3", line)
        self.assertEqual(op.calls, 3)
        rec = json.loads(Path(self.mod.EVID).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((rec["stage"], rec["attempts"], rec["consecutive_failures"]), ("graphql", 3, 1))
        self.assertFalse(rec["long_term_unreachable"])
        first_ts = rec["first_failure_ts"]

        # Two more consecutive failures reach the 3-round long-term threshold.
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()):
                self.mod.record_probe_error("graphql", ssl_eof(), attempts=3)
        rec3 = json.loads(Path(self.mod.EVID).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(rec3["consecutive_failures"], 3)
        self.assertEqual(rec3["first_failure_ts"], first_ts)
        self.assertTrue(rec3["long_term_unreachable"])

        # A successful probe resets the consecutive counter.
        self.mod.note_probe_success()
        state = self.mod.load_probe_state()
        self.assertEqual(state["consecutive_failures"], 0)
        self.assertIsNone(state["first_failure_ts"])

    def test_time_based_long_term_threshold(self):
        state = self.mod.load_probe_state()
        state = {"consecutive_failures": 1,
                 "first_failure_ts": "2026-12-17T00:00:00Z",
                 "last_failure_ts": "2026-12-17T00:00:00Z", "last_success_ts": None}
        self.mod.save_probe_state(state)
        rec = self.mod.record_probe_error("graphql", ssl_eof(), attempts=2)
        self.assertGreaterEqual(rec["consecutive_failures"], 2)
        self.assertTrue(rec["long_term_unreachable"])

    def test_default_transport_preserves_ssl_reason(self):
        with patch("recorder.credential.urllib.request.urlopen", side_effect=ssl_eof()):
            with self.assertRaises(CredentialError) as cm:
                default_transport("https://example.invalid/token", {})
        self.assertEqual(cm.exception.kind, CredentialErrorKind.TRANSIENT)
        self.assertIn("URLError", cm.exception.detail)
        self.assertIn("SSLEOFError", cm.exception.detail)
        self.assertIn("UNEXPECTED_EOF_WHILE_READING", cm.exception.detail)

    def test_default_transport_redacts_url_and_key_in_cause(self):
        cause = ssl.SSLEOFError("TLS EOF at https://securetoken.googleapis.com/v1/token?key=SECRET")
        with patch("recorder.credential.urllib.request.urlopen", side_effect=urllib.error.URLError(cause)):
            with self.assertRaises(CredentialError) as cm:
                default_transport("https://securetoken.googleapis.com/v1/token?key=SECRET", {})
        self.assertNotIn("SECRET", cm.exception.detail)
        self.assertNotIn("key=", cm.exception.detail)
        self.assertIn("SSLEOFError", cm.exception.detail)
        self.assertIn("URLError", cm.exception.detail)


class SourceRetryBudgetTests(unittest.TestCase):
    def test_source_default_policy_is_six_attempts_and_retry_behavior_is_bounded(self):
        cfg = SourceConfig("https://fixture.invalid/graphql", "https://fixture.invalid")
        default_client = SourceClient(cfg, transport=lambda *_: (200, {}))
        self.assertEqual((default_client.retry_policy.max_attempts, default_client.retry_policy.base_s,
                          default_client.retry_policy.cap_s), (6, 2.0, 16.0))

        calls = []

        def flaky(url, headers, body):
            calls.append(1)
            if len(calls) < 3:
                raise urllib.error.URLError("TLS EOF")
            return 200, {"data": {}}, {}

        client = SourceClient(cfg, transport=flaky,
                              retry_policy=RetryPolicy(max_attempts=6, base_s=0, factor=2, cap_s=0))
        self.assertEqual(client._graphql("query X { x }"), (200, {"data": {}}))
        self.assertEqual(len(calls), 3)

        calls2 = []

        def always_tls(url, headers, body):
            calls2.append(1)
            raise urllib.error.URLError("TLS EOF")

        client2 = SourceClient(cfg, transport=always_tls,
                               retry_policy=RetryPolicy(max_attempts=6, base_s=0, factor=2, cap_s=0))
        with self.assertRaises(RetryError) as cm:
            client2._graphql("query X { x }")
        self.assertEqual((cm.exception.kind, cm.exception.attempts, len(calls2)), ("TRANSIENT", 6, 6))

        calls3 = []

        def not_found(url, headers, body):
            calls3.append(1)
            return 404, {}, {}

        client3 = SourceClient(cfg, transport=not_found,
                               retry_policy=RetryPolicy(max_attempts=6, base_s=0, factor=2, cap_s=0))
        with self.assertRaises(RetryError) as cm3:
            client3._graphql("query X { x }")
        self.assertEqual((cm3.exception.kind, cm3.exception.attempts, len(calls3)), ("NOT_RETRYABLE", 1, 1))


if __name__ == "__main__":
    unittest.main()
