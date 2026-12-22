"""Release invariants: uncertain evidence must not give a success receipt."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._tiers import slow_integration

from recorder import cli, evidence
from recorder.ledger import Ledger
from recorder.source import SourceClient, SourceConfig

if __package__:
    from . import test_incident_guards as cases
    from . import test_recording as fixture
else:
    import test_incident_guards as cases
    import test_recording as fixture


class ReleaseInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self.media = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.db = Ledger(self.media)

    def test_broken_list_cannot_be_no_match(self) -> None:
        broken_payloads = (
            {"data": None, "errors": [{"message": "temporarily unavailable"}]},
            {"data": {"onAirEpisodes": None}},
            {"data": {"onAirEpisodes": {"edges": [None]}}},
        )
        for payload in broken_payloads:
            with self.subTest(payload=payload):
                client = SourceClient(
                    SourceConfig("local", "local"),
                    transport=lambda *_args, data=payload: (200, data),
                )
                with self.assertRaises(RuntimeError):
                    cli.monitor_once({}, [18302], client=client)
        valid_empty = SourceClient(
            SourceConfig("local", "local"),
            transport=lambda *_args: (
                200,
                {"data": {"onAirEpisodes": {"edges": []}}},
            ),
        )
        self.assertEqual(
            cli.monitor_once({}, [18302], client=valid_empty),
            ({"status": "NO_MATCH", "results": []}, 2),
        )

    def test_display_metadata_cannot_dispatch_an_episode(self) -> None:
        payload = {
            "data": {"onAirEpisodes": {"edges": []}},
            "extensions": {
                "id": "18302",
                "liveStreamings": [
                    {"streamingUrl": "https://example.invalid/placeholder"}
                ],
            },
        }
        client = SourceClient(
            SourceConfig("local", "local"), transport=lambda *_args: (200, payload)
        )
        self.assertEqual(client.list_on_air(), [])

    def test_ambiguous_bounds_never_prove_completion(self) -> None:
        rows = [
            {
                "id": 18302,
                "live_streamings": [],
                "started_at": start,
                "ended_at": fixture.FINISH,
            }
            for start in (fixture.START, "2026-12-09T07:00:00Z")
        ]
        source = SourceClient(
            SourceConfig("local", "local"),
            get_transport=lambda *_: (200, {"episodes": rows}),
        )
        self.assertEqual(source.live_bounds(18302), (None, None))

    @slow_integration("5 real loopback capture cycles with journal faults")
    def test_journal_damage_never_earns_verified(self) -> None:
        reader = evidence.live_evidence
        for fault in ("duplicate", "nan", "zero", "no_source", "end_changed"):
            with self.subTest(fault=fault):

                def damaged(folder: Path, bounds: tuple, case: str = fault) -> dict:
                    path = folder / "events.jsonl"
                    rows = [
                        json.loads(line)
                        for line in path.read_text(encoding="utf-8").splitlines()
                    ]
                    observed = next(row for row in rows if row.get("seq") == 2009)
                    if case == "duplicate":
                        rows.insert(1, {**observed, "uri_id": "other-content"})
                    elif case == "no_source":
                        rows = rows[1:]
                    elif case == "end_changed":
                        rows.insert(-1, {"event": "ENDLIST", "last": 2009})
                    else:
                        observed["duration"] = float("nan") if case == "nan" else 0
                    path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
                    return reader(folder, bounds)

                with patch("recorder.evidence.live_evidence", new=damaged):
                    report = cases._live_run(self.media)
                self.assertEqual(
                    (report["status"], report["exit_code"]), ("PARTIAL", 2)
                )
                self.assertFalse(self.db.paths(report["run_id"])[1].exists())
                json.dumps(report, allow_nan=False)

    def test_identical_hard_link_is_not_an_independent_archive(self) -> None:
        result = cases._live_run(self.media)
        raw, final = Path(result["raw_product"]), Path(result["product"])
        self.assertFalse(raw.samefile(final))
        alternate = final.with_name("alias.ts")
        os.link(raw, alternate)
        os.replace(alternate, final)
        self.assertTrue(raw.samefile(final))
        self.assertEqual(self.db.reconcile(full=True)["states"], {"LOST": 1})
        self.assertEqual(cases._digest(raw), cases._digest(fixture.FIXTURE / "ok.ts"))

    def test_lost_archive_invalidates_all_reuse_receipts(self) -> None:
        request = {**cases.LIVE, "mode": "vod"}
        with self.db.lease(request, 1) as (rid, work):
            raw = work / "a000" / "capture.ts"
            raw.parent.mkdir()
            raw.write_bytes(b"fixture")
            digest = hashlib.sha256(b"fixture").hexdigest()
            self.db.note(
                rid,
                {"attempt": 0, "output": str(raw), "sha256": digest, "bytes": 7},
            )
            initial = self.db.finish(
                rid,
                {
                    "status": "VERIFIED",
                    "exit_code": 0,
                    "coverage": "COMPLETE",
                    "decode": "PASS",
                    "reasons": [],
                    "product": str(raw),
                    "product_sha256": digest,
                    "product_bytes": 7,
                    "plan_sha256": "plan",
                },
            )
        aliases = []
        for _ in range(2):
            with self.db.lease(request, 1) as (alias, folder):
                self.assertIsNotNone(self.db.previous(request, "plan"))
                self.db.finish(
                    alias,
                    {
                        "status": "ALREADY_COMPLETE",
                        "exit_code": 0,
                        "reasons": [],
                        "reused_run": rid,
                        "product": initial["product"],
                        "plan_sha256": "plan",
                        "product_sha256": digest,
                    },
                )
                aliases.append(folder)
        cases._flip_one_bit(Path(initial["product"]))
        self.assertIsNone(self.db.previous(request, "plan"))
        for full in (False, True, True):
            result = Ledger(self.media).reconcile(full=full)
            self.assertEqual(result["faults"], [])
            self.assertEqual(result["run_states"], {"LOST": 3})
            self.assertEqual(result["states"], {"LOST": 1, "REUSE_INVALIDATED": 2})
            for folder in aliases:
                for filename in ("manifest.json", "verify.json", "index.jsonl"):
                    receipt = json.loads(
                        (folder / filename).read_text(encoding="utf-8")
                    )
                    self.assertEqual(
                        (
                            receipt["status"],
                            receipt["exit_code"],
                            receipt["reused_run"],
                        ),
                        ("LOST", 1, rid),
                    )

    def test_unbound_reuse_cannot_mint_a_success(self) -> None:
        with self.db.lease({**cases.LIVE, "mode": "vod"}, 1) as (rid, work):
            with self.assertRaises(ValueError):
                self.db.finish(
                    rid,
                    {
                        "status": "ALREADY_COMPLETE",
                        "reused_run": "nonexistent",
                        "exit_code": 0,
                        "product": "none",
                        "product_sha256": "none",
                    },
                )
            self.assertFalse((work / "verify.json").exists())
