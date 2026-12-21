"""Offline checks for monitors, isolated diagnostics and recording failures."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from recorder import backend, cli
from recorder.ledger import Ledger, Monitored
from recorder.source import SourceClient, SourceConfig

TOOLS = Path(__file__).resolve().parents[1] / "scripts"


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    if not spec or not spec.loader:
        raise ImportError(name)
    mod = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", [str(TOOLS), *sys.path]):
        spec.loader.exec_module(mod)
    return mod


class BoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.probe = load("live_window_probe")
        self.probe.EVID = str(self.root / "probe.jsonl")
        self.probe.STATE = str(self.root / "windows.json")
        self.probe.LOCK = self.root / "windows.lock"
        self.probe.DB = str(self.root / "recorder.sqlite")

    def test_graphql_error_never_clears_probe_outage(self) -> None:
        mod = self.probe
        self.enterContext(patch.object(cli, "make_tokens", return_value=SimpleNamespace(get_valid_id_token=lambda: "fixture")))
        self.enterContext(patch.object(cli, "load_config", return_value={"paths": {"media_root": str(self.root)}}))
        self.enterContext(patch.object(mod, "gql", return_value={"errors": [{"message": "upstream-detail"}], "data": None}))
        mod.record_probe_error("graphql", RuntimeError("unavailable"))
        for index, args in enumerate(([], ["--coverage"]), 2):
            out = io.StringIO()
            with self.subTest(args=args), patch.object(sys, "argv", ["probe", *args]), contextlib.redirect_stdout(out):
                self.assertEqual(mod.main(), 1)
                self.assertIn("PROBE_ERROR", out.getvalue())
                self.assertNotIn("upstream-detail", out.getvalue())
                self.assertEqual(mod.load_probe_state()["consecutive_failures"], index)
        self.assertTrue(mod.load_probe_state()["long_term_unreachable"])

    def test_missing_or_failed_playlist_cannot_mark_window_seen(self) -> None:
        node = {"id": "18302", "liveStreamings": []}
        payload = {"data": {"onAirEpisodes": {"edges": [{"node":node}]}, "scheduledEpisodes":{"edges":[]}}}
        self.probe.gql = lambda *_: payload
        def fail(*args: object, **kwargs: object) -> None:
            raise TimeoutError("offline")
        for streams in ([], [{"streamingUrl":"https://fixture.invalid/unavailable"}]):
            node["liveStreamings"] = streams
            out = io.StringIO()
            with self.subTest(streams=streams), contextlib.redirect_stdout(out):
                self.assertEqual(self.probe.probe_or_record(SimpleNamespace(open=fail), "fixture"), 1)
                self.assertIn("PROBE_ERROR", out.getvalue())
                self.assertNotIn("NEW_WINDOW", out.getvalue())
                self.assertFalse(Path(self.probe.STATE).exists())

    def test_state_write_errors_are_visible(self) -> None:
        with patch.object(self.probe, "write_json_atomic", side_effect=OSError("fixture")):
            with self.assertRaises((OSError,RuntimeError)):
                self.probe.note_probe_success()

    def test_legacy_acceptance_never_targets_configured_media(self) -> None:
        mod = load("legacy_isolation")
        mod.OUT = self.root / "offline"
        fixture = mod.OUT / "a3_complete" / "attempt_000.ts"
        fixture.parent.mkdir(parents=True)
        fixture.write_bytes(b"fixture")
        cfg = {"paths":{"media_root": str(self.root / "production")}}
        with patch.object(cli, "load_config", return_value=cfg), patch.object(cli, "cmd_record_live", return_value=2) as record:
            mod.case_discontinuity({"revision_checks":{}})
        media = Path(record.call_args.args[0]["paths"]["media_root"]).resolve()
        self.assertTrue(media.is_relative_to(mod.OUT))
        self.assertNotEqual(media,mod.OUT)

    def test_auto_duplicate_returns_previous_run_not_an_exception(self) -> None:
        mod=load("live_acceptance_driver")
        fake=SimpleNamespace(list_on_air=lambda: [{"episode_id":"18302"}])
        out=io.StringIO()
        self.enterContext(patch.object(cli,"make_tokens",return_value=None))
        self.enterContext(patch.object(cli,"make_source",return_value=fake))
        self.enterContext(patch.object(cli,"record",side_effect=Monitored("prior","VERIFIED")))
        with patch.object(sys,"argv",["driver","auto"]),contextlib.redirect_stdout(out):
            try:
                code=mod.main()
            except Monitored:
                self.fail("normal duplicate escaped the CLI")
        self.assertEqual(code,2)
        self.assertEqual(json.loads(out.getvalue())["previous_run"],"prior")

    def test_unreadable_vod_receipts_are_a_classified_failure(self) -> None:
        folder=self.root/"tmp"/"capture"
        folder.mkdir(parents=True)
        plan={"height":None,"rows":[{"duration":2,"exact":"reference","seq":1}]}
        metadata=[{"SegmentsCount":1,"Playlist":{"MediaParts":[{"MediaSegments":[{"Index":0,"Duration":2,"Url":None}]}]}}]
        (folder/"meta_selected.json").write_text(json.dumps(metadata),encoding="utf-8")
        try:
            receipt=backend.save_receipts(self.root,plan)
        except AttributeError:
            self.fail("invalid receipt escaped the capture boundary")
        self.assertFalse(receipt["boundary"])
        self.assertTrue(receipt["issues"])

    def test_conflicting_camera_urls_are_not_chosen_by_order(self) -> None:
        streams=[{"streaming_type":"main","streaming_url":f"https://fixture.invalid/{i}"} for i in (1,2)]
        response={"episode":{"id":18302,"live_streamings":streams}}
        source=SourceClient(SourceConfig("local","local"),get_transport=lambda *_:(200,response))
        with self.assertRaises(RuntimeError):
            source.resolve_live(18302)

    def test_corrupt_report_does_not_abort_other_targets(self) -> None:
        ledger=Ledger(self.root)
        with ledger.lease({"mode":"live","camera":"main","quality":"best","episode":"1"},2) as (rid,_):
            with ledger.connection() as db:
                db.execute("UPDATE runs SET state='VERIFIED',report='{}' WHERE run_id=?",(rid,))
        try:
            result=ledger.reconcile(full=True)
        except KeyError:
            self.fail("one invalid report aborted reconciliation")
        self.assertEqual(len(result["faults"]),1)
        with ledger.lease({"mode":"live","camera":"main","quality":"best","episode":"2"},2) as (new,work):
            self.assertNotEqual(new,rid)
            self.assertTrue(work.is_dir())
