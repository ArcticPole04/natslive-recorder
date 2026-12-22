"""Offline audit regressions for CLI admission, passive probes and sampling."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from recorder import cli
from recorder.ledger import Busy, Monitored

if __package__:
    from .test_release_boundaries import load
else:
    from test_release_boundaries import load


class ToolContracts(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.cfg = {"paths": {"media_root": str(self.root)}}
        self.config = self.enterContext(patch.object(cli, "load_config", return_value=self.cfg))
        client = SimpleNamespace(list_on_air=lambda: [{"episode_id": "1"}, {"episode_id": "2"}])
        self.enterContext(patch.object(cli, "make_source", return_value=client))
        self.enterContext(patch.object(cli, "make_tokens", return_value=SimpleNamespace(get_valid_id_token=lambda: "fixture")))

    def probe(self):
        mod = load("live_window_probe")
        mod.EVID = str(self.root / "probe.jsonl")
        mod.DB = str(self.root / "unused.sqlite")
        mod.STATE = str(self.root / "windows.json")
        mod.LOCK = self.root / "windows.lock"
        return mod

    def test_config_is_used_for_both_passive_paths(self) -> None:
        mod = self.probe()
        for args, field in [([], "onAirEpisodes"), (["--coverage"], "episodes")]:
            edges = [] if args else [{"node": {"id": "1", "liveStreamings": []}}]
            payload = {"data": {field: {"edges": edges}, "scheduledEpisodes": {"edges": []}}}
            self.config.reset_mock()
            with (
                self.subTest(field=field),
                patch.object(sys, "argv", ["probe", "--config", "custom.toml", *args]),
                patch.object(mod, "gql", return_value=payload),
                patch.object(mod, "ledger_status", return_value={1: {"active": True}}) as status,
            ):
                self.assertEqual(mod.main(), 0)
                self.config.assert_called_once_with("custom.toml")
                status.assert_called_once_with(self.root / ".natslive" / "recorder.sqlite")

    def test_invalid_graphql_edges_cannot_report_empty(self) -> None:
        mod = self.probe()
        for field, func in [("episodes", mod.coverage), ("onAirEpisodes", mod.probe_or_record)]:
            for edges in (None, {}, [None], [{"node": {"id": "not-a-gid"}}]):
                # Bind the loop variables now: the lambda is called inside the
                # subTest below, but relying on that ordering is fragile.
                mod.gql = lambda *_, field=field, edges=edges: {
                    "data": {field: {"edges": edges}, "scheduledEpisodes": {"edges": []}}}
                with self.subTest(field=field, edges=edges):
                    self.assertEqual(func(object(), "fixture"), 1)
        self.assertNotIn("NO_LIVE", self.out.getvalue())
        self.assertNotIn("COVERAGE_ZERO_EPISODES", self.out.getvalue())

    def test_invalid_manifest_is_not_a_seen_window(self) -> None:
        mod = self.probe()
        node = {"id": "1", "liveStreamings": [{"streamingUrl": "https://example.invalid/manifest"}]}
        mod.gql = lambda *_: {"data": {"onAirEpisodes": {"edges": [{"node": node}]}, "scheduledEpisodes": {"edges": []}}}
        for status, body in ((200, b"<html>bad</html>"), (404, b"#EXTM3U\n")):
            response = SimpleNamespace(status=status, read=lambda body=body: body)
            with self.subTest(status=status):
                # noqa: B023 - response is rebound each iteration and read
                # here, inside the same subTest block.
                self.assertEqual(mod.probe_or_record(SimpleNamespace(open=lambda *a, **k: response), "fixture"), 1)  # noqa: B023
                self.assertFalse(Path(mod.STATE).exists())

    def test_evidence_append_failure_is_reported(self) -> None:
        mod = self.probe()
        mod.EVID = str(self.root / "directory")
        Path(mod.EVID).mkdir()
        mod.gql = lambda *_: {"errors": [{}]}
        with patch.object(sys, "argv", ["probe"]):
            self.assertEqual(mod.main(), 1)
        self.assertIn("PROBE_STORAGE_ERROR", self.out.getvalue())
        self.assertEqual(mod.load_probe_state()["consecutive_failures"], 1)

    def test_driver_admission_and_manual_override(self) -> None:
        import sqlite3

        driver = load("live_acceptance_driver")
        for args, automatic in [(["auto"], True), (["1"], True), (["1", "--manual"], False)]:
            for error, status in (
                (Busy("TARGET_BUSY"), "TARGET_BUSY"),
                (sqlite3.OperationalError("locked fixture"), "DISPATCH_FAILED"),
                (sqlite3.DatabaseError("damaged fixture"), "DISPATCH_FAILED"),
            ):
                with (
                    self.subTest(args=args, error=type(error).__name__),
                    patch.object(sys, "argv", ["driver", *args]),
                    patch.object(cli, "record", side_effect=error) as record,
                    contextlib.redirect_stdout(io.StringIO()) as out,
                ):
                    self.assertEqual(driver.main(), 1)
                    record.assert_called_once()
                    self.assertIs(record.call_args.kwargs["automatic"], automatic)
                    expected = {"status": status, "exit_code": 1}
                    if isinstance(error, sqlite3.Error):
                        expected["error_type"] = type(error).__name__
                    self.assertEqual(json.loads(out.getvalue()), expected)

    def test_dual_summary_preserves_safe_context(self) -> None:
        dual = load("dual_window_runner")
        def fail(cfg, mode, eid, **kwargs):
            if eid == 1:
                raise Monitored("old", "VERIFIED")
            kwargs["on_start"](SimpleNamespace(out_dir=self.root / ("a" * 32), child_pid=None))
            raise RuntimeError("media error https://example.invalid/sensitive-value?key=hidden")
        args = ["dual", "--episode-id", "1", "--episode-id", "2", "--evidence-root", str(self.root)]
        with patch.object(sys, "argv", args), patch.object(cli, "record", side_effect=fail) as record:
            self.assertEqual(dual.main(), 1)
        summary = next(self.root.glob("*/summary.json")).read_text(encoding="utf-8")
        first, second = [r["verify"] for r in json.loads(summary)["results"]]
        self.assertEqual((first["exit_code"], first["previous_run"]), (2, "old"))
        self.assertEqual(second["run_id"], "a" * 32)
        self.assertIn("media error", summary)
        self.assertNotIn("sensitive-value", summary)
        self.assertNotIn("hidden", summary)
        self.assertTrue(all(call.kwargs["automatic"] for call in record.call_args_list))

    def test_failed_sample_differs_from_no_process(self) -> None:
        sampler = load("resource_sampler")
        for rc, err in [(1, ""), (0, "private-detail")]:
            with self.subTest(rc=rc), patch.object(sampler.subprocess, "run", return_value=SimpleNamespace(stdout="", returncode=rc, stderr=err)):
                with self.assertRaisesRegex(RuntimeError, "SAMPLER_FAILED"):
                    sampler.sample()
        with patch.object(sampler.subprocess, "run", return_value=SimpleNamespace(stdout="", returncode=0, stderr="")):
            self.assertEqual(sampler.sample(), [])

    def test_dual_smoke_test_never_calls_real_dispatch(self) -> None:
        if __package__:
            from .test_release_boundaries import TOOLS
        else:
            from test_release_boundaries import TOOLS
        with patch.object(sys, "path", [str(TOOLS), *sys.path]), patch.object(cli, "record", side_effect=AssertionError("unexpected dispatch")) as record:
            self.assertEqual(load("_dual_selftest").main(), 0)
            record.assert_not_called()
            self.config.assert_not_called()
