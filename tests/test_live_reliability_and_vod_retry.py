"""Acceptance tests for live timeout hierarchy, authoritative bounds, and VOD archive-not-ready retry."""
from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop.core import Episode, Planner, Result
from desktop.engine import record as engine_record
from desktop.engine import translate as engine_translate
from recorder import backend, cli, service
from recorder.evidence import live_evidence, verdict
from recorder.source import SourceClient, SourceConfig, StreamDescriptor
from recorder.supervisor import Supervisor, SupervisorConfig, build_streamlink_cmd

NOW = 1_700_000_000


class Fix1TimeoutHierarchyTests(unittest.TestCase):
    def test_config_and_supervisor_timeout_hierarchy_defaults_and_validation(self):
        cfg = cli.load_config(cli.ROOT / "recorder" / "config.toml")
        sc = cli.make_supervisor_cfg(cfg)
        sc.validate()
        self.assertEqual(sc.streamlink_segment_timeout, 6.0)
        self.assertLess(sc.streamlink_segment_timeout, sc.stall_timeout_s)

        cmd = build_streamlink_cmd(sc, "https://cdn.example/live.m3u8", Path("out.ts"))
        self.assertIn("--stream-segment-timeout", cmd)
        seg_idx = cmd.index("--stream-segment-timeout")
        self.assertEqual(float(cmd[seg_idx + 1]), 6.0)
        st_idx = cmd.index("--stream-timeout")
        self.assertEqual(float(cmd[st_idx + 1]), 75.0)

        # M1: build_streamlink_cmd uses exact same effective timeout calculation as backend.capture
        # and preserves precision without rounding 9.999999 up to "10"!
        for stall_s, seg_s, exp_seg, exp_stream in (
            (10.0, 6.0, 5.0, 10.0),
            (0.5, 6.0, 0.25, 0.5),
            (9.999999, 6.0, 4.9999995, 9.999999),
        ):
            sc_short = SupervisorConfig(stall_timeout_s=stall_s, streamlink_segment_timeout=seg_s)
            sc_short.validate()
            cmd_short = build_streamlink_cmd(sc_short, "https://cdn.example/live.m3u8", Path("out.ts"))
            seg_raw = cmd_short[cmd_short.index("--stream-segment-timeout") + 1]
            stream_raw = cmd_short[cmd_short.index("--stream-timeout") + 1]
            self.assertEqual(float(seg_raw), exp_seg)
            self.assertEqual(float(stream_raw), exp_stream)
            self.assertLessEqual(float(seg_raw), float(stream_raw))
            self.assertLessEqual(float(stream_raw), stall_s)

        for bad in (0, -1, 0.5, 61.0, True, False, float("nan"), float("inf"), "6"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    cli.make_supervisor_cfg({"supervisor": {"streamlink_segment_timeout": bad}})
                with self.assertRaises(ValueError):
                    SupervisorConfig(streamlink_segment_timeout=bad).validate()

    def test_backend_capture_sends_aligned_segment_and_stream_timeouts(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "a000"
            folder.mkdir()
            sent_payloads = []
            attached = []

            class FakeJob:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def attach(self, proc):
                    attached.append(proc.pid)

            class FakeStdin:
                closed = False

                def write(self, data):
                    sent_payloads.append(json.loads(data.decode("utf-8")))

                def close(self):
                    self.closed = True

            class FakeProc:
                pid = 12345
                returncode = 0

                def __init__(self):
                    self.stdin = FakeStdin()
                    self.stdout = _EmptyPipe()
                    self.stderr = _EmptyPipe()

                def poll(self):
                    return 0

                def wait(self, timeout=None):
                    return 0

            class _EmptyPipe:
                def readline(self, _n=-1):
                    return b""

                def close(self):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            for stall_s, seg_s, exp_seg, exp_stream in (
                (90.0, 6.0, 6.0, 75.0),
                (10.0, 6.0, 5.0, 10.0),
                (60.0, 8.0, 8.0, 60.0),
                (0.5, 6.0, 0.25, 0.5),
            ):
                sent_payloads.clear()
                attached.clear()
                att_dir = folder / f"s_{int(stall_s * 10)}_{int(seg_s)}"
                att_dir.mkdir()
                cfg = SupervisorConfig(stall_timeout_s=stall_s, streamlink_segment_timeout=seg_s)
                sup = Supervisor(lambda: None, "live", cfg, att_dir.parent, "live_1", request={"episode": "1", "mode": "live", "camera": "main", "quality": "best"})
                desc = StreamDescriptor("https://cdn.example/live.m3u8", "live", "T", "1", "main")
                item = {"attempt": 0}
                with (
                    patch("recorder.backend.ChildJob", FakeJob),
                    patch("recorder.backend.subprocess.Popen", return_value=FakeProc()),
                ):
                    backend.capture(sup, att_dir, desc, item, deadline=10**12)
                self.assertEqual(attached, [12345])
                self.assertEqual(len(sent_payloads), 1)
                opts = sent_payloads[0]["options"]
                self.assertEqual(opts["stream-segment-timeout"], exp_seg)
                self.assertEqual(opts["stream-timeout"], exp_stream)
                self.assertLessEqual(opts["stream-segment-timeout"], opts["stream-timeout"])
                self.assertLessEqual(opts["stream-timeout"], stall_s)

            # H2: Job attach AttributeError must propagate (never silently swallowed).
            class BrokenJob(FakeJob):
                def attach(self, _proc):
                    raise AttributeError("missing _handle")

            att_fail = folder / "job_fail"
            att_fail.mkdir()
            cfg = SupervisorConfig()
            sup = Supervisor(lambda: None, "live", cfg, att_fail.parent, "live_2", request={"episode": "2", "mode": "live", "camera": "main", "quality": "best"})
            desc = StreamDescriptor("https://cdn.example/live.m3u8", "live", "T", "2", "main")
            with (
                patch("recorder.backend.ChildJob", BrokenJob),
                patch("recorder.backend.subprocess.Popen", return_value=FakeProc()),
            ):
                with self.assertRaises(AttributeError):
                    backend.capture(sup, att_fail, desc, {"attempt": 0}, deadline=10**12)


class Fix2AuthoritativeBoundsTests(unittest.TestCase):
    EID = 18326
    GID = base64.b64encode(b"Episode-18326").decode("ascii")

    def test_source_live_bounds_graphql_fallback_and_ambiguity_guard(self):
        # 1. REST has started_at only (ended_at=None) -> GraphQL fills endedAt and preserves REST started_at.
        gql_calls = []

        def fake_post(_url, _headers, body):
            req = json.loads(body.decode("utf-8"))
            gql_calls.append(req)
            return 200, {
                "data": {
                    "node": {
                        "id": self.GID,
                        "startedAt": "2026-12-23T09:58:05+00:00",
                        "endedAt": "2026-12-23T11:02:38+00:00",
                    }
                }
            }, {}

        def fake_get(_url, _headers):
            return 200, {
                "episode": {
                    "id": self.EID,
                    "live_streamings": [],
                    "started_at": "2026-12-23T09:58:04+00:00",
                    "ended_at": None,
                }
            }, {}

        client = SourceClient(
            SourceConfig("https://api.test/gql", "https://api.test"),
            transport=fake_post,
            get_transport=fake_get,
        )
        self.assertEqual(
            client.live_bounds(self.EID),
            ("2026-12-23T09:58:04+00:00", "2026-12-23T11:02:38+00:00"),
        )
        self.assertEqual(len(gql_calls), 1)

        # 2. REST returns 404 after live ends -> GraphQL provides both startedAt & endedAt.
        client_404 = SourceClient(
            SourceConfig("https://api.test/gql", "https://api.test"),
            transport=fake_post,
            get_transport=lambda _u, _h: (404, {}, {}),
        )
        self.assertEqual(
            client_404.live_bounds(self.EID),
            ("2026-12-23T09:58:05+00:00", "2026-12-23T11:02:38+00:00"),
        )

        # 3. GraphQL returns mismatched node.id -> strictly ignored (never trusts wrong episode).
        client_bad_id = SourceClient(
            SourceConfig("https://api.test/gql", "https://api.test"),
            transport=lambda _u, _h, _b: (
                200,
                {
                    "data": {
                        "node": {
                            "id": "RXBpc29kZS05OTk5OQ==",
                            "startedAt": "2026-12-23T09:58:05+00:00",
                            "endedAt": "2026-12-23T11:02:38+00:00",
                        }
                    }
                },
                {},
            ),
            get_transport=fake_get,
        )
        self.assertEqual(
            client_bad_id.live_bounds(self.EID),
            ("2026-12-23T09:58:04+00:00", None),
        )

        # 4. REST returns ambiguous owners (2 matching nodes) -> must NOT fall back to GraphQL.
        gql_ambig = []
        client_ambig = SourceClient(
            SourceConfig("https://api.test/gql", "https://api.test"),
            transport=lambda *a: gql_ambig.append(a) or (200, {}, {}),
            get_transport=lambda _u, _h: (
                200,
                {
                    "episodes": [
                        {"id": self.EID, "live_streamings": [], "started_at": "2026-12-23T09:58:04Z", "ended_at": None},
                        {"id": self.EID, "live_streamings": [], "started_at": "2026-12-23T09:58:05Z", "ended_at": None},
                    ]
                },
                {},
            ),
        )
        self.assertEqual(client_ambig.live_bounds(self.EID), (None, None))
        self.assertEqual(gql_ambig, [])

        # M2: Non-ISO, overflow timezone minutes, bad separators, integer, or naive timestamps are rejected.
        for bad_start, bad_end in (
            ("not-a-date", "2026-12-23T11:02:38"),
            ("2026-12-23T09:58:04+00:60", "2026-12-23T11:02:38+08:99"),
            ("2026-12-23X09:58:04Z", "2026-12-23 11:02:38Z"),
        ):
            with self.subTest(bad_start=bad_start, bad_end=bad_end):
                client_bad_ts = SourceClient(
                    SourceConfig("https://api.test/gql", "https://api.test"),
                    transport=lambda _u, _h, _b, bs=bad_start, be=bad_end: (
                        200,
                        {"data": {"node": {"id": self.GID, "startedAt": bs, "endedAt": be}}},
                        {},
                    ),
                    get_transport=lambda _u, _h: (
                        200,
                        {"episode": {"id": self.EID, "live_streamings": [], "started_at": 42, "ended_at": "https://secret"}},
                        {},
                    ),
                )
                self.assertEqual(client_bad_ts.live_bounds(self.EID), (None, None))

        # M3: GraphQL CredentialError MUST propagate; REST error MUST re-raise if GraphQL only returns partial bounds.
        from recorder.credential import CredentialError, CredentialErrorKind

        client_cred = SourceClient(
            SourceConfig("https://api.test/gql", "https://api.test"),
            transport=lambda _u, _h, _b: (_ for _ in ()).throw(
                CredentialError(CredentialErrorKind.NEEDS_REAUTH, "revoked")
            ),
            get_transport=fake_get,
        )
        with self.assertRaises(CredentialError):
            client_cred.live_bounds(self.EID)

        from recorder.retry import RetryError, RetryPolicy

        client_rest_fail_partial_gql = SourceClient(
            SourceConfig("https://api.test/gql", "https://api.test"),
            transport=lambda _u, _h, _b: (
                200,
                {"data": {"node": {"id": self.GID, "startedAt": "2026-12-23T09:58:05+00:00", "endedAt": None}}},
                {},
            ),
            get_transport=lambda _u, _h: (_ for _ in ()).throw(OSError("rest unreachable")),
            retry_policy=RetryPolicy(max_attempts=1, base_s=0.0, factor=1, cap_s=0.0),
        )
        with self.assertRaises(RetryError):
            client_rest_fail_partial_gql.live_bounds(self.EID)

        client_rest_fail_full_gql = SourceClient(
            SourceConfig("https://api.test/gql", "https://api.test"),
            transport=fake_post,
            get_transport=lambda _u, _h: (_ for _ in ()).throw(OSError("rest unreachable")),
            retry_policy=RetryPolicy(max_attempts=1, base_s=0.0, factor=1, cap_s=0.0),
        )
        self.assertEqual(
            client_rest_fail_full_gql.live_bounds(self.EID),
            ("2026-12-23T09:58:05+00:00", "2026-12-23T11:02:38+00:00"),
        )

        # L2: Malformed GraphQL URL like "https://" without host must NOT trigger transport even with custom transport.
        bad_url_calls = []
        client_empty_host_custom = SourceClient(
            SourceConfig("https://", "https://api.test"),
            transport=lambda *a: bad_url_calls.append(a) or (200, {}, {}),
            get_transport=fake_get,
        )
        self.assertEqual(
            client_empty_host_custom.live_bounds(self.EID),
            ("2026-12-23T09:58:04+00:00", None),
        )
        self.assertEqual(bad_url_calls, [])

        client_empty_host = SourceClient(
            SourceConfig("https://", "https://api.test"),
            get_transport=fake_get,
        )
        with patch("recorder.source.default_json_transport", side_effect=AssertionError("must not call bad URL")):
            self.assertEqual(
                client_empty_host.live_bounds(self.EID),
                ("2026-12-23T09:58:04+00:00", None),
            )

    def test_evidence_boundary_quantization_accepts_sub_segment_and_rejects_real_loss(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "a000"
            folder.mkdir()
            seg0 = b"A" * 188
            seg1 = b"B" * 188
            seg2 = b"C" * 188
            (folder / "capture.ts").write_bytes(seg0 + seg1 + seg2)
            # First segment PDT is 09:58:04.900Z (0.90s after integer-second startedAt 09:58:04Z);
            # End clock is 09:58:10.900Z (0.10s before integer-second endedAt 09:58:11Z -> within 1.25s).
            events = [
                {"event": "SOURCE", "ts": 1.0, "height": 1080, "variant": "v1", "target_duration_s": 2.0},
                {"event": "OBSERVED", "ts": 1.0, "seq": 299, "epoch": 0, "duration": 2.0, "uri_id": "u0", "pdt": "2026-12-23T09:58:04.900000+00:00"},
                {"event": "OBSERVED", "ts": 3.0, "seq": 300, "epoch": 0, "duration": 2.0, "uri_id": "u1", "pdt": None},
                {"event": "OBSERVED", "ts": 5.0, "seq": 301, "epoch": 0, "duration": 2.0, "uri_id": "u2", "pdt": None},
                {"event": "ENDLIST", "ts": 5.0, "last": 301},
                {"event": "BUFFERED", "ts": 1.5, "seq": 299, "size": 188, "sha256": sha256_file_bytes(seg0)},
                {"event": "BUFFERED", "ts": 3.5, "seq": 300, "size": 188, "sha256": sha256_file_bytes(seg1)},
                {"event": "BUFFERED", "ts": 5.5, "seq": 301, "size": 188, "sha256": sha256_file_bytes(seg2)},
            ]
            (folder / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

            # Integer-second API bounds matching tonight's 0.90s offset -> boundary=True, no gaps, bounds recorded.
            ev_ok = live_evidence(folder, ("2026-12-23T09:58:04+00:00", "2026-12-23T09:58:11+00:00"))
            self.assertTrue(ev_ok["boundary"], ev_ok)
            self.assertEqual(ev_ok["gaps"], [])
            self.assertEqual(ev_ok["boundary_tolerance_s"], 1.25)
            self.assertEqual(
                ev_ok["bounds"],
                {"started_at": "2026-12-23T09:58:04+00:00", "ended_at": "2026-12-23T09:58:11+00:00"},
            )

            # H1: Missing even ONE full 2.0s segment (diff == 2.0s) MUST fail with LATE_START / EARLY_END!
            ev_one_seg_late = live_evidence(folder, ("2026-12-23T09:58:02.900000+00:00", "2026-12-23T09:58:11+00:00"))
            self.assertFalse(ev_one_seg_late["boundary"])
            self.assertEqual(ev_one_seg_late["gaps"][0]["kind"], "LATE_START")

            ev_one_seg_early = live_evidence(folder, ("2026-12-23T09:58:04+00:00", "2026-12-23T09:58:12.900000+00:00"))
            self.assertFalse(ev_one_seg_early["boundary"])
            self.assertEqual(ev_one_seg_early["gaps"][0]["kind"], "EARLY_END")

            # H1: Combined deficit budget rejects integer-second start offset (0.90s) + missing 2s tail (1.10s)!
            # 3 segments cover [09:58:04.900, 09:58:10.900] = 6.0s; bounds [09:58:04, 09:58:12] = 8.0s -> total deficit 2.00s >= 1.25s.
            ev_combo_tail = live_evidence(folder, ("2026-12-23T09:58:04+00:00", "2026-12-23T09:58:12+00:00"))
            self.assertFalse(ev_combo_tail["boundary"])
            self.assertEqual(ev_combo_tail["gaps"][0]["kind"], "EARLY_END")

            # Symmetric combo: 1.10s start deficit + 0.90s end deficit -> total deficit 2.00s >= 1.25s -> LATE_START.
            ev_combo_head = live_evidence(folder, ("2026-12-23T09:58:03.800000+00:00", "2026-12-23T09:58:11.800000+00:00"))
            self.assertFalse(ev_combo_head["boundary"])
            self.assertEqual(ev_combo_head["gaps"][0]["kind"], "LATE_START")

            # H1: Malicious EXT-X-TARGETDURATION:3600 MUST NOT expand tolerance beyond 0.25s!
            bad_events = list(events)
            bad_events[0] = dict(events[0], target_duration_s=3600.0)
            (folder / "events.jsonl").write_text("\n".join(json.dumps(e) for e in bad_events) + "\n", encoding="utf-8")
            ev_huge_td = live_evidence(folder, ("2026-12-23T09:00:00+00:00", "2026-12-23T09:58:11+00:00"))
            self.assertFalse(ev_huge_td["boundary"])
            self.assertEqual(ev_huge_td["boundary_tolerance_s"], 0.25)
            self.assertEqual(ev_huge_td["gaps"][0]["kind"], "LATE_START")

            # M2: Bad bounds & malformed PDT strings (overflow tz / bad separator) are rejected cleanly.
            ev_bad_bounds = live_evidence(folder, ("2026-12-23T09:58:04+00:60", "2026-12-23X09:58:11Z"))
            self.assertFalse(ev_bad_bounds["boundary"])
            self.assertEqual(ev_bad_bounds["bounds"], {"started_at": None, "ended_at": None})

            bad_pdt_events = list(events)
            bad_pdt_events[1] = dict(events[1], pdt="2026-12-23X09:58:04.900000+00:60")
            (folder / "events.jsonl").write_text("\n".join(json.dumps(e) for e in bad_pdt_events) + "\n", encoding="utf-8")
            ev_bad_pdt = live_evidence(folder, ("2026-12-23T09:58:04+00:00", "2026-12-23T09:58:11+00:00"))
            self.assertIsNone(ev_bad_pdt["first_utc_s"])
            self.assertFalse(ev_bad_pdt["boundary"])

    def test_cli_retries_incomplete_bounds_with_backoff_until_ended_at_arrives(self):
        with tempfile.TemporaryDirectory() as td:
            media = Path(td) / "media"
            cfg = {"paths": {"media_root": str(media)}, "supervisor": {"max_concurrent": 2}}
            bounds_seq = [
                ("2026-12-23T09:58:04+00:00", None),
                ("2026-12-23T09:58:04+00:00", "2026-12-23T11:02:38+00:00"),
            ]
            seen_bounds = []

            class FakeSource:
                def resolve_live(self, episode, camera):
                    return StreamDescriptor(
                        "https://cdn.example/live.m3u8", "live", "T", str(episode), camera,
                        started_at="2026-12-23T09:58:04+00:00", ended_at=None,
                    )

                def live_bounds(self, episode):
                    val = bounds_seq.pop(0)
                    seen_bounds.append(val)
                    return val

            def fake_sup_run(self_sup, max_runtime_s=None):
                self_sup.bounds = ("2026-12-23T09:58:04+00:00", None)
                return {
                    "task": "live_18326",
                    "mode": "live",
                    "attempts": [],
                    "reason": "END",
                    "restarts": 0,
                    "stopped": False,
                    "timed_out": False,
                    "seconds": 1.0,
                    "work_dir": str(self_sup.out_dir),
                    "previous": None,
                }

            captured_verdict_bounds = []

            def fake_verdict(rid, request, result, work, bounds=(None, None), bounds_error=None):
                captured_verdict_bounds.append((bounds, bounds_error))
                return verdict(rid, request, result, work, bounds, bounds_error=bounds_error)

            with (
                patch.object(service, "BOUNDS_RETRY_DELAYS", (0.0, 0.0)),
                patch.object(Supervisor, "run", fake_sup_run),
                patch("recorder.service.verdict", side_effect=fake_verdict),
            ):
                cli.record(cfg, "live", 18326, "main", client=FakeSource())

            self.assertEqual(len(seen_bounds), 2)
            self.assertEqual(
                captured_verdict_bounds,
                [(("2026-12-23T09:58:04+00:00", "2026-12-23T11:02:38+00:00"), None)],
            )

            # M4 + M5: Mixed failure respects unified total cap (<=3), preserves bounds_error,
            # and malformed live_bounds return (None / 1-tuple) never bypasses verdict().
            for tag, seq, exp_calls in (
                ("mixed_cap", [("2026-12-23T09:58:04+00:00", None), ("2026-12-23T09:58:04+00:00", None), RuntimeError("boom")], 3),
                ("malformed_none", [None, None], 2),
                ("malformed_short", [("only_one",), ("only_one",)], 2),
            ):
                with self.subTest(tag=tag):
                    call_n = []
                    v_seen = []

                    class BadBoundsSource:
                        def __init__(self, responses, counter):
                            self._responses = responses
                            self._counter = counter

                        def resolve_live(self, ep, cam):
                            return StreamDescriptor("https://cdn.example/l.m3u8", "live", "T", str(ep), cam)

                        def live_bounds(self, _ep):
                            idx = len(self._counter)
                            self._counter.append(idx)
                            nxt = self._responses[idx] if idx < len(self._responses) else RuntimeError("overflow")
                            if isinstance(nxt, Exception):
                                raise nxt
                            return nxt

                    def cap_v(rid, request, result, work, bounds=(None, None), bounds_error=None, _out=v_seen):
                        _out.append((bounds, bounds_error))
                        return verdict(rid, request, result, work, bounds, bounds_error=bounds_error)

                    cfg_sub = {"paths": {"media_root": str(Path(td) / f"media_{tag}")}, "supervisor": {"max_concurrent": 2}}
                    with (
                        patch.object(service, "BOUNDS_RETRY_DELAYS", (0.0, 0.0)),
                        patch.object(Supervisor, "run", fake_sup_run),
                        patch("recorder.service.verdict", side_effect=cap_v),
                    ):
                        cli.record(cfg_sub, "live", 18326, "main", client=BadBoundsSource(seq, call_n))
                    self.assertEqual(len(call_n), exp_calls)
                    self.assertEqual(len(v_seen), 1)
                    self.assertIsNotNone(v_seen[0][1])
                    self.assertEqual(v_seen[0][0][0], "2026-12-23T09:58:04+00:00")


class Fix3VodNotReadyAndRetryTests(unittest.TestCase):
    def test_supervisor_preserves_known_source_error_codes_and_redacts_arbitrary_runtime_error(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = SupervisorConfig(restart_max=0)
            for code in ("ARCHIVE_NOT_READY", "STREAM_TARGET_NOT_FOUND", "UNBOUND_EPISODE", "AMBIGUOUS_STREAM_TARGET"):
                with self.subTest(code=code):
                    sup = Supervisor(
                        lambda c=code: (_ for _ in ()).throw(RuntimeError(c)),
                        "vod",
                        cfg,
                        Path(td) / code,
                        "vod_1",
                        request={"episode": "RXBpc29kZS0x", "mode": "vod", "camera": "main", "quality": "best"},
                    )
                    res = sup.run()
                    self.assertEqual(res["reason"], code)
                    self.assertEqual(res["attempts"][0]["reason"], code)

            # L1: Whitespace-padded or extra-text RuntimeError still maps to FAILED_RuntimeError.
            for raw_msg in (" STREAM_TARGET_NOT_FOUND ", "STREAM_TARGET_NOT_FOUND https://secret"):
                with self.subTest(raw_msg=raw_msg):
                    sup_other = Supervisor(
                        lambda m=raw_msg: (_ for _ in ()).throw(RuntimeError(m)),
                        "vod",
                        cfg,
                        Path(td) / f"other_{len(raw_msg)}",
                        "vod_2",
                        request={"episode": "RXBpc29kZS0x", "mode": "vod", "camera": "main", "quality": "best"},
                    )
                    res_other = sup_other.run()
                    self.assertEqual(res_other["reason"], "FAILED_RuntimeError")

    def test_engine_classifies_unpublished_vod_archive_as_archive_not_ready(self):
        ep = Episode("18326", "T", "", "", "", NOW - 7200, NOW - 3600, "RXBpc29kZS0xODMyNg==", live=False)
        cancel = threading.Event()
        cfg = {"supervisor": {"max_concurrent": 2}}

        # 1. SourceClient distinguishes empty archiveStreamings (ARCHIVE_NOT_READY) vs missing camera (STREAM_TARGET_NOT_FOUND).
        gid = "RXBpc29kZS0xODMyNg=="
        empty_src = SourceClient(
            SourceConfig("https://api.test/gql", "https://api.test"),
            transport=lambda *_: (200, {"data": {"node": {"id": gid, "title": "T", "archiveStreamings": []}}}, {}),
        )
        with self.assertRaisesRegex(RuntimeError, "^ARCHIVE_NOT_READY$"):
            empty_src.resolve_archive(gid, "main")

        main_only_src = SourceClient(
            SourceConfig("https://api.test/gql", "https://api.test"),
            transport=lambda *_: (
                200,
                {"data": {"node": {"id": gid, "title": "T", "archiveStreamings": [{"streamingType": "main", "streamingUrl": "https://cdn/m.m3u8"}]}}},
                {},
            ),
        )
        with self.assertRaisesRegex(RuntimeError, "^STREAM_TARGET_NOT_FOUND$"):
            main_only_src.resolve_archive(gid, "sub")

        # M6b: Non-empty archiveStreamings with null streamingUrl is a broken stream target, NOT ARCHIVE_NOT_READY.
        null_url_src = SourceClient(
            SourceConfig("https://api.test/gql", "https://api.test"),
            transport=lambda *_: (
                200,
                {"data": {"node": {"id": gid, "title": "T", "archiveStreamings": [{"streamingType": "main", "streamingUrl": None}]}}},
                {},
            ),
        )
        with self.assertRaisesRegex(RuntimeError, "^STREAM_TARGET_NOT_FOUND$"):
            null_url_src.resolve_archive(gid, "main")
        with self.assertRaisesRegex(RuntimeError, "^STREAM_TARGET_NOT_FOUND$"):
            null_url_src.list_archive_cameras(gid)
        res_null_sub = engine_record(ep, "vod", 2, cancel, cfg, client=null_url_src, camera="secondary")
        self.assertEqual(res_null_sub.state, "FATAL")

        # M6a: Real cli.record() -> engine_record() chain with explicit camera="sub" on main-only VOD returns NO_CAMERA.
        with tempfile.TemporaryDirectory() as td:
            real_cfg = {
                "paths": {"media_root": str(Path(td) / "media")},
                "supervisor": {"max_concurrent": 2, "restart_max": 0},
            }
            res_real_sub = engine_record(ep, "vod", 2, cancel, real_cfg, client=main_only_src, camera="sub")
            self.assertEqual(res_real_sub.state, "NO_CAMERA")
            self.assertEqual(res_real_sub.detail, "本场未提供副机位")
            res_real_empty = engine_record(ep, "vod", 2, cancel, real_cfg, client=empty_src, camera="main")
            self.assertEqual(res_real_empty.state, "ARCHIVE_NOT_READY")

        # 2. Secondary VOD when archiveStreamings is empty -> ARCHIVE_NOT_READY (NOT FATAL/NO_CAMERA).
        class EmptyArchiveClient:
            def list_archive_cameras(self, _gid):
                return []

        res_sub = engine_record(ep, "vod", 2, cancel, cfg, client=EmptyArchiveClient(), camera="secondary")
        self.assertEqual(res_sub.state, "ARCHIVE_NOT_READY")
        self.assertIn("回放暂未上架", res_sub.detail)

        # 3. Secondary VOD when archive IS published with only ["main"] -> NO_CAMERA (not ARCHIVE_NOT_READY).
        class MainOnlyArchiveClient:
            def list_archive_cameras(self, _gid):
                return ["main"]

        res_no_cam = engine_record(ep, "vod", 2, cancel, cfg, client=MainOnlyArchiveClient(), camera="secondary")
        self.assertEqual(res_no_cam.state, "NO_CAMERA")

        # 4. M6: translate() converts ONLY pure ARCHIVE_NOT_READY (with optional NO_PRODUCT) to ARCHIVE_NOT_READY;
        #    missing specific camera on published archive -> NO_CAMERA for non-main, FATAL for composite failures!
        res_main = engine_translate(
            {"status": "FATAL", "mode": "vod", "reasons": ["ARCHIVE_NOT_READY", "NO_PRODUCT"], "run_id": "a" * 32},
            cancelled=False,
        )
        self.assertEqual(res_main.state, "ARCHIVE_NOT_READY")
        self.assertIn("回放暂未上架", res_main.detail)

        res_sub_missing = engine_translate(
            {
                "status": "FATAL",
                "mode": "vod",
                "request": {"camera": "sub"},
                "reasons": ["STREAM_TARGET_NOT_FOUND", "NO_PRODUCT"],
                "run_id": "c" * 32,
            },
            cancelled=False,
        )
        self.assertEqual(res_sub_missing.state, "NO_CAMERA")

        res_composite = engine_translate(
            {
                "status": "FATAL",
                "mode": "vod",
                "reasons": ["ARCHIVE_NOT_READY", "PRODUCT_CHANGED", "NO_PRODUCT"],
                "run_id": "d" * 32,
            },
            cancelled=False,
        )
        self.assertEqual(res_composite.state, "FATAL")

        # Live STREAM_TARGET_NOT_FOUND stays FATAL.
        res_live = engine_translate(
            {"status": "FATAL", "mode": "live", "reasons": ["STREAM_TARGET_NOT_FOUND", "NO_PRODUCT"], "run_id": "b" * 32},
            cancelled=False,
        )
        self.assertEqual(res_live.state, "FATAL")

    def test_planner_manual_vod_retries_archive_not_ready_but_not_generic_fatal(self):
        with tempfile.TemporaryDirectory() as td:
            p = Planner(Path(td) / "plan.json")
            ep = Episode("18326", "T", "", "", "", NOW - 7200, NOW - 3600, "RXBpc29kZS0xODMyNg==", live=False)
            p.update([ep], NOW)
            p.book("18326", replay="unknown")
            p.update([], NOW + 1)
            p.tasks["18326"].phase = "review"
            p.retry("18326")
            self.assertTrue(p.tasks["18326"].manual_replay)
            self.assertEqual(p.tasks["18326"].replay, "unknown")

            # Dispatch VOD, receive ARCHIVE_NOT_READY -> backs off into backup with retry count 1/5!
            self.assertEqual(p.tick(NOW + 2, 2), [("vod", "18326")])
            p.finish("18326", Result("ARCHIVE_NOT_READY", "回放暂未上架，稍后将自动重试"), NOW + 10)
            t = p.tasks["18326"]
            self.assertEqual(t.phase, "backup")
            self.assertEqual(t.retries, 1)
            self.assertEqual(t.after, NOW + 10 + 300)
            self.assertTrue(t.manual_replay)

            # After 5 retries exhausted, enters failed and clears manual_replay.
            t.retries = 5
            t.phase = "vod"
            p.finish("18326", Result("ARCHIVE_NOT_READY", "回放暂未上架"), NOW + 500)
            self.assertEqual(p.tasks["18326"].phase, "failed")
            self.assertFalse(p.tasks["18326"].manual_replay)


def sha256_file_bytes(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


if __name__ == "__main__":
    unittest.main()
