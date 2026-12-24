"""Tests for desktop dual-camera concurrent recording (main + secondary)."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from desktop import engine
from desktop.core import (
    SECONDARY_CAMERA,
    Episode,
    Planner,
    Result,
    capacity,
    task_key,
)
from desktop.runtime import Power, Runtime
from recorder.ledger import Ledger
from recorder.source import SourceClient, SourceConfig
from recorder.util import sha256_file
from tests._qt_helpers import destroy_window


class DualCameraSourceTests(unittest.TestCase):
    def _client(self, payload: dict, status: int = 200) -> SourceClient:
        return SourceClient(
            SourceConfig("https://fixture.invalid/graphql", "https://fixture.invalid"),
            transport=lambda *_: (status, payload),
            get_transport=lambda *_: (status, payload),
        )

    def test_list_live_and_archive_cameras_discovery_and_binding(self):
        rest_payload = {
            "episode": {
                "id": 18350,
                "live_streamings": [
                    {"name": "main", "streaming_url": "https://fixture.invalid/main"},
                    {"name": "STUDIO_VIEW", "streaming_url": "https://fixture.invalid/studio"},
                    {"name": "studio-view", "streaming_url": "https://fixture.invalid/studio2"},
                ],
            }
        }
        client = self._client(rest_payload)
        self.assertEqual(client.list_live_cameras(18350), ["main", "studio-view"])
        with self.assertRaisesRegex(RuntimeError, "UNBOUND_EPISODE"):
            client.list_live_cameras(18351)

        gql_payload = {
            "data": {
                "node": {
                    "id": "ep-18350",
                    "archiveStreamings": [
                        {"streamingType": "MAIN", "streamingUrl": "https://fixture.invalid/vod-main"},
                        {"streamingType": "SUB", "streamingUrl": "https://fixture.invalid/vod-sub"},
                    ],
                }
            }
        }
        gql_client = self._client(gql_payload)
        self.assertEqual(gql_client.list_archive_cameras("ep-18350"), ["main", "sub"])
        with self.assertRaisesRegex(RuntimeError, "UNBOUND_EPISODE"):
            gql_client.list_archive_cameras("ep-other")


class DualCameraPlannerAndRuntimeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.plan_path = self.root / "plan.json"
        self.now = 1_700_000_000
        self.ep1 = Episode(
            "18350", "双机位直播", "料理秀", "出演者A", "简介",
            self.now - 10, self.now + 3600, gid="RXBpc29kZS0xODM1MA==", live=True,
        )
        self.ep2 = Episode(
            "18351", "另一场直播", "脱口秀", "出演者B", "简介2",
            self.now - 10, self.now + 3600, gid="RXBpc29kZS0xODM1MQ==", live=True,
        )

    def test_booking_persistence_mid_broadcast_add_rollback_and_corrupt_plan(self):
        p = Planner(self.plan_path)
        p.update([self.ep1], self.now)

        # Book both cameras and verify persistence
        p.book("18350", True, "yes", cameras="both")
        sec_key = task_key("18350", SECONDARY_CAMERA)
        self.assertEqual(sec_key, "18350::secondary")
        self.assertIn("18350", p.tasks)
        self.assertIn(sec_key, p.tasks)
        self.assertEqual(p.episode_camera_mode("18350"), "both")

        reloaded = Planner(self.plan_path)
        self.assertFalse(reloaded.recovery_needed)
        self.assertEqual(reloaded.episode_camera_mode("18350"), "both")
        self.assertEqual(reloaded.tasks[sec_key].camera, SECONDARY_CAMERA)

        # Switching back to main before start removes unstarted secondary cleanly
        reloaded.book("18350", True, "yes", cameras="main")
        self.assertNotIn(sec_key, reloaded.tasks)
        self.assertEqual(reloaded.episode_camera_mode("18350"), "main")

        # Start main live, then add secondary mid-broadcast without disturbing main
        reloaded.update([self.ep1], self.now)
        actions = reloaded.tick(self.now, slots=2)
        self.assertEqual(actions, [("live", "18350")])
        main_ver = reloaded.tasks["18350"].version

        reloaded.book("18350", True, "yes", cameras="both")
        self.assertEqual(reloaded.tasks["18350"].phase, "live")
        self.assertEqual(reloaded.tasks["18350"].version, main_ver)
        self.assertEqual(reloaded.tasks[sec_key].phase, "wait")

        # Atomic rollback when save fails during camera change
        with patch.object(reloaded, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                reloaded.book("18350", True, "yes", cameras="main")
        self.assertIn(sec_key, reloaded.tasks)
        self.assertEqual(reloaded.tasks[sec_key].phase, "wait")

        # Corrupt plans: key/camera mismatch, secondary->main resolved_camera, unknown camera, bad camera_retries
        base_raw = json.loads(self.plan_path.read_text(encoding="utf-8"))
        corrupt_cases = [
            ("key_mismatch", lambda d: d["tasks"]["18350"].__setitem__("camera", "secondary")),
            ("sec_resolved_main", lambda d: d["tasks"][sec_key].__setitem__("resolved_camera", "main")),
            ("sec_resolved_unknown", lambda d: d["tasks"][sec_key].__setitem__("resolved_camera", "unknown")),
            ("bad_camera_retries", lambda d: d["tasks"][sec_key].__setitem__("camera_retries", True)),
        ]
        for tag, mutate in corrupt_cases:
            raw = json.loads(json.dumps(base_raw))
            mutate(raw)
            bad_path = self.root / f"corrupt_{tag}.json"
            bad_path.write_text(json.dumps(raw), encoding="utf-8")
            corrupt = Planner(bad_path)
            self.assertTrue(corrupt.recovery_needed, f"expected recovery_needed for {tag}")

        # note_camera rejects resolving secondary to main or unknown
        with self.assertRaises(ValueError):
            reloaded.note_camera(sec_key, "main")
        with self.assertRaises(ValueError):
            reloaded.note_camera(sec_key, "unknown")

    def test_concurrent_dispatch_priority_preemption_same_episode_protection_and_truncated(self):
        p = Planner(self.plan_path)
        p.update([self.ep1, self.ep2], self.now)
        p.book("18350", False, "unknown", cameras="both")

        # 1. Single episode dual-camera dispatches both concurrently when slots=2
        actions = p.tick(self.now, slots=2)
        self.assertEqual(actions, [("live", "18350"), ("live", "18350::secondary")])
        self.assertEqual(p.tasks["18350"].phase, "live")
        self.assertEqual(p.tasks["18350::secondary"].phase, "live")

        # 2. Another episode's main camera preempts secondary (not main) when slots=2
        p.book("18351", False, "unknown", cameras="main")
        actions2 = p.tick(self.now, slots=2)
        self.assertEqual(actions2, [("stop", "18350::secondary")])
        self.assertEqual(p.tasks["18350::secondary"].stopping, "preempt")
        self.assertEqual(p.tasks["18350"].stopping, "")

        # 3. Adding main mid-broadcast while secondary is running on slots=1 MUST NOT preempt same-episode secondary
        p_same = Planner(self.root / "plan_same_ep.json")
        p_same.update([self.ep1], self.now)
        p_same.book("18350", False, "unknown", cameras="secondary")
        self.assertEqual(p_same.tick(self.now, slots=1), [("live", "18350::secondary")])
        p_same.book("18350", False, "unknown", cameras="both")
        self.assertEqual(p_same.tick(self.now, slots=1), [])
        self.assertEqual(p_same.tasks["18350::secondary"].phase, "live")
        self.assertEqual(p_same.tasks["18350::secondary"].stopping, "")
        self.assertEqual(p_same.tasks["18350"].phase, "wait")
        # Once slot 2 becomes available, main starts alongside secondary
        self.assertEqual(p_same.tick(self.now + 1, slots=2), [("live", "18350")])
        self.assertEqual(p_same.tasks["18350::secondary"].phase, "live")

        # 4. Priority ordering at fresh start: both main cameras beat secondary
        p2 = Planner(self.root / "plan_prio.json")
        p2.update([self.ep1, self.ep2], self.now)
        p2.book("18350", True, "no", cameras="both")
        p2.book("18351", False, "yes", cameras="main")
        actions3 = p2.tick(self.now, slots=2)
        self.assertEqual(actions3, [("live", "18350"), ("live", "18351")])
        self.assertEqual(p2.tasks["18350::secondary"].phase, "wait")

        # 5. schedule_truncated + confirmed_not_live transitions BOTH cameras on same tick
        p3 = Planner(self.root / "plan_trunc.json")
        past = Episode("18352", "已结束", "", "出演者", "", self.now - 7200, self.now - 3600, live=False)
        p3.update([past], self.now, truncated=True)
        p3.book("18352", False, "yes", cameras="both")
        p3.update([], self.now, truncated=True)
        p3.confirm_not_live("18352", self.now)
        actions4 = p3.tick(self.now, slots=2)
        self.assertEqual(actions4, [("vod", "18352"), ("vod", "18352::secondary")])
        self.assertEqual(p3.tasks["18352"].phase, "vod")
        self.assertEqual(p3.tasks["18352::secondary"].phase, "vod")

    def test_engine_secondary_resolution_and_isolated_no_camera_retries(self):
        cfg = {"paths": {"media_root": str(self.root / "media")}, "supervisor": {"max_concurrent": 2}}
        cancel = Mock()
        cancel.is_set.return_value = False

        # 1. Resolves non-main camera name ("studio-view"), calls on_camera & passes preferred
        client_multi = Mock()
        client_multi.list_live_cameras.return_value = ["main", "studio-view"]
        seen_cam = []
        cli_calls = []

        def fake_cli_record(settings, kind, target, **kwargs):
            cli_calls.append((kind, target, kwargs.get("preferred")))
            return {"verify": {"status": "VERIFIED", "reasons": [], "product": "", "run_id": "a" * 32}}

        with patch("desktop.engine.service.record", side_effect=fake_cli_record):
            res = engine.record(
                self.ep1, "live", 2, cancel, cfg, client=client_multi,
                camera=SECONDARY_CAMERA, on_camera=seen_cam.append,
            )
        self.assertEqual(res.state, "VERIFIED")
        self.assertEqual(seen_cam, ["studio-view"])
        self.assertEqual(cli_calls, [("live", "18350", "studio-view")])

        # 2. Only main camera available -> NO_CAMERA (without invoking cli.record)
        client_main_only = Mock()
        client_main_only.list_live_cameras.return_value = ["main"]
        with patch("desktop.engine.service.record", side_effect=AssertionError("should not invoke service.record")):
            res_none = engine.record(
                self.ep1, "live", 2, cancel, cfg, client=client_main_only, camera=SECONDARY_CAMERA,
            )
        self.assertEqual(res_none.state, "NO_CAMERA")

        # 3. Empty, unrecognized ("unknown"), malformed ("!"), or unsupported client -> FATAL, NOT NO_CAMERA
        for bad_list in ([], ["unknown"], ["!"]):
            bad_client = Mock()
            bad_client.list_live_cameras.return_value = bad_list
            res_bad = engine.record(
                self.ep1, "live", 2, cancel, cfg, client=bad_client, camera=SECONDARY_CAMERA,
            )
            self.assertEqual(res_bad.state, "FATAL", f"expected FATAL for {bad_list!r}")

        res_unsupported = engine.record(
            self.ep1, "live", 2, cancel, cfg, client=object(), camera=SECONDARY_CAMERA,
        )
        self.assertEqual(res_unsupported.state, "FATAL")

        # 4. NO_CAMERA uses independent camera_retries budget: 2 FATALs do NOT consume NO_CAMERA's 2 rechecks
        p = Planner(self.root / "plan_nocam.json")
        p.update([self.ep1], self.now)
        p.book("18350", False, "yes", cameras="both")
        dispatched0 = p.tick(self.now, slots=2)
        self.assertEqual(dispatched0, [("live", "18350"), ("live", "18350::secondary")])
        t_cur = self.now
        for expected_retry in (1, 2):
            p.finish("18350::secondary", Result("FATAL", "net blip"), t_cur)
            self.assertEqual(p.tasks["18350::secondary"].phase, "wait")
            self.assertEqual(p.tasks["18350::secondary"].retries, expected_retry)
            self.assertEqual(p.tasks["18350::secondary"].camera_retries, 0)
            t_cur = p.tasks["18350::secondary"].after
            p.update([self.ep1], t_cur)
            actions = p.tick(t_cur, slots=2)
            self.assertEqual(actions, [("live", "18350::secondary")])
            self.assertEqual(p.tasks["18350::secondary"].phase, "live")

        # Now NO_CAMERA still gets its full 2 rechecks before failing cleanly
        for expected_cam_retry in (1, 2):
            p.finish("18350::secondary", Result("NO_CAMERA", "本场未提供副机位"), t_cur)
            self.assertEqual(p.tasks["18350::secondary"].phase, "wait")
            self.assertEqual(p.tasks["18350::secondary"].camera_retries, expected_cam_retry)
            self.assertEqual(p.tasks["18350::secondary"].retries, 2)
            t_cur = p.tasks["18350::secondary"].after
            p.update([self.ep1], t_cur)
            actions = p.tick(t_cur, slots=2)
            self.assertEqual(actions, [("live", "18350::secondary")])
            self.assertEqual(p.tasks["18350::secondary"].phase, "live")

        p.finish("18350::secondary", Result("NO_CAMERA", "本场未提供副机位"), t_cur)
        self.assertEqual(p.tasks["18350::secondary"].phase, "failed")
        self.assertEqual(p.tasks["18350"].phase, "live")

    def test_runtime_overlapping_incremental_capacity_threaded_ledger_and_legacy_guard(self):
        media = self.root / "media"
        ledger = Ledger(media)
        req_main = {"episode": "18350", "mode": "live", "camera": "main", "quality": "best"}
        req_sub = {"episode": "18350", "mode": "live", "camera": "studio-view", "quality": "best"}

        # 1. Concurrent worker threads acquire main & sub leases simultaneously in real SQLite ledger
        barrier = threading.Barrier(2, timeout=5)

        def hold_lease(req: dict) -> str:
            with ledger.lease(req, 2) as (rid, _):
                barrier.wait()
                return rid

        with ThreadPoolExecutor(max_workers=2) as pool:
            rids = list(pool.map(hold_lease, [req_main, req_sub]))
        self.assertEqual(len(set(rids)), 2)

        # 2. Overlapping live execution with real incremental capacity() scaling (1 -> 2 slots)
        p = Planner(self.root / "plan_rt.json")
        p.update([self.ep1], self.now)
        p.book("18350", False, "yes", cameras="both")

        base_cfg = {"paths": {"media_root": str(media)}, "supervisor": {"max_concurrent": 2}}
        meter = Mock()
        meter.root = media
        meter.measure.side_effect = lambda active: (
            min(2, capacity(active, cpu=20.0, memory=40.0, free_gb=50.0, rx_mbps=6.5 * active, link_mbps=1000.0)),
            "ok",
        )
        rt = Runtime(p, base_cfg, None, Power(), meter)

        deferred: list[tuple[str, object, tuple]] = []
        dispatched: list[tuple[str, str, str]] = []

        def fake_record(ep_arg, rk, sl, st, cf, cl, nt, on_event=None, *, camera="main", on_camera=None):
            dispatched.append((ep_arg.eid, rk, camera))
            if camera == SECONDARY_CAMERA and on_camera is not None:
                on_camera("studio-view")
            return Result("VERIFIED", "ok")

        def defer_bg(events, topic, k, fn, *args):
            if topic == "finish":
                deferred.append((k, fn, args))

        with patch("desktop.runtime.record", side_effect=fake_record), \
             patch("desktop.runtime.background", side_effect=defer_bg):
            # Tick 1: capacity(0) == 1 -> dispatches main only (stays in-flight)
            rt.step(self.now)
            self.assertEqual([k for k, _, _ in deferred], ["18350"])
            self.assertIn("18350", rt.running)

            # Tick 2 (+1s): main still active -> capacity(1) == 2 -> dispatches secondary concurrently!
            rt.step(self.now + 1)
            self.assertEqual([k for k, _, _ in deferred], ["18350", "18350::secondary"])
            self.assertIn("18350::secondary", rt.running)

            # Complete both workers and drain events
            for k, fn, args in deferred:
                rt.events.put(("finish", k, fn(*args)))
            rt.step(self.now + 2)

        self.assertEqual(dispatched, [("18350", "live", "main"), ("18350", "live", "secondary")])
        self.assertEqual(p.tasks["18350"].phase, "done")
        self.assertEqual(p.tasks["18350::secondary"].phase, "done")
        self.assertEqual(p.tasks["18350::secondary"].resolved_camera, "studio-view")

        # 3. Legacy record() without camera or **kwargs MUST NOT silently downgrade secondary to main
        p_leg = Planner(self.root / "plan_legacy_sig.json")
        p_leg.update([self.ep1], self.now)
        p_leg.book("18350", False, "yes", cameras="secondary")
        meter_leg = Mock()
        meter_leg.root = media
        meter_leg.measure.return_value = (2, "ok")
        rt_leg = Runtime(p_leg, base_cfg, None, Power(), meter_leg)
        called_legacy = []
        dispatched_keys = []
        caught_errors: list[str] = []

        def legacy_record(ep_arg, rk, sl, st, cf, cl, nt):
            called_legacy.append(ep_arg.eid)
            return Result("VERIFIED", "wrongly recorded main")

        def sync_bg_capture(events, topic, k, fn, *args):
            if topic == "finish":
                dispatched_keys.append(k)
                try:
                    val = fn(*args)
                except RuntimeError as exc:
                    caught_errors.append(str(exc))
                    events.put(("finish_error", k, type(exc).__name__))
                else:
                    events.put(("finish", k, val))

        with patch("desktop.runtime.record", legacy_record), \
             patch("desktop.runtime.background", side_effect=sync_bg_capture):
            rt_leg.step(self.now)
            rt_leg.step(self.now + 1)

        self.assertEqual(dispatched_keys, ["18350::secondary"])
        self.assertEqual(caught_errors, ["RECORD_BACKEND_NO_CAMERA_SUPPORT"])
        self.assertEqual(called_legacy, [])
        self.assertNotEqual(p_leg.tasks["18350::secondary"].phase, "done")

        # 4. **kwargs-only record() wrapper receives on_event, camera, and on_camera
        p_kw = Planner(self.root / "plan_varkw.json")
        p_kw.update([self.ep1], self.now)
        p_kw.book("18350", False, "yes", cameras="secondary")
        meter_kw = Mock()
        meter_kw.root = media
        meter_kw.measure.return_value = (2, "ok")
        rt_kw = Runtime(p_kw, base_cfg, None, Power(), meter_kw)
        kw_received: list[dict] = []

        def varkw_record(*args, **kwargs):
            kw_received.append(dict(kwargs))
            kwargs["on_camera"]("studio-view")
            return Result("VERIFIED", "ok")

        with patch("desktop.runtime.record", varkw_record), \
             patch("desktop.runtime.background", side_effect=sync_bg_capture):
            rt_kw.step(self.now)
            rt_kw.step(self.now + 1)

        self.assertEqual(len(kw_received), 1)
        self.assertEqual(kw_received[0].get("camera"), SECONDARY_CAMERA)
        self.assertTrue(callable(kw_received[0].get("on_event")))
        self.assertTrue(callable(kw_received[0].get("on_camera")))
        self.assertEqual(p_kw.tasks["18350::secondary"].resolved_camera, "studio-view")

    def test_reconcile_recovered_enforces_strict_camera_and_origin_binding(self):
        media = self.root / "media_rec"
        ledger = Ledger(media)
        req_main = {"episode": "18350", "mode": "live", "camera": "main", "quality": "best"}
        req_sub = {"episode": "18350", "mode": "live", "camera": "studio-view", "quality": "best"}

        def make_verified(req: dict, content: bytes) -> str:
            with ledger.lease(req, 2) as (rid, work):
                raw = work / "a000" / "capture.ts"
                raw.parent.mkdir(parents=True, exist_ok=True)
                raw.write_bytes(content)
                sha = sha256_file(raw)
                ledger.note(rid, {"attempt": 0, "output": str(raw), "sha256": sha, "bytes": len(content)})
                ledger.finish(rid, {
                    "status": "VERIFIED",
                    "coverage": "COMPLETE",
                    "decode": "PASS",
                    "exit_code": 0,
                    "reasons": [],
                    "product": str(raw),
                    "product_sha256": sha,
                    "product_bytes": len(content),
                })
                return rid

        rid_main = make_verified(req_main, b"MAIN" * 1024)
        rid_sub = make_verified(req_sub, b"SUB!" * 1024)

        # 1. main run_id MUST NOT satisfy secondary task
        p_wrong = Planner(self.root / "plan_wrong.json")
        p_wrong.update([self.ep1], self.now)
        p_wrong.book("18350", False, "yes", cameras="secondary")
        p_wrong.tasks["18350::secondary"].phase = "live"
        p_wrong.tasks["18350::secondary"].active_run = rid_main
        p_wrong.save()
        reopened_wrong = Planner(self.root / "plan_wrong.json")
        reopened_wrong.reconcile_recovered(media)
        self.assertEqual(reopened_wrong.tasks["18350::secondary"].phase, "review")

        # 2. Reverse cross-binding: studio-view run_id MUST NOT satisfy main task
        p_rev = Planner(self.root / "plan_rev.json")
        p_rev.update([self.ep1], self.now)
        p_rev.book("18350", False, "yes", cameras="main")
        p_rev.tasks["18350"].phase = "live"
        p_rev.tasks["18350"].active_run = rid_sub
        p_rev.save()
        reopened_rev = Planner(self.root / "plan_rev.json")
        reopened_rev.reconcile_recovered(media)
        self.assertEqual(reopened_rev.tasks["18350"].phase, "review")

        # 3. Malformed ledger camera (None / "unknown") MUST NOT satisfy secondary task
        for bad_cam in (None, "unknown"):
            p_bad = Planner(self.root / f"plan_bad_{bad_cam}.json")
            p_bad.update([self.ep1], self.now)
            p_bad.book("18350", False, "yes", cameras="secondary")
            p_bad.tasks["18350::secondary"].phase = "live"
            p_bad.tasks["18350::secondary"].active_run = rid_sub
            p_bad.save()
            reopened_bad = Planner(self.root / f"plan_bad_{bad_cam}.json")
            fake_snap = {
                "status": "ok",
                "runs": {
                    rid_sub: {
                        "state": "VERIFIED",
                        "mode": "live",
                        "target": "t1",
                        "request": {"episode": "18350", "mode": "live", "camera": bad_cam, "quality": "best"},
                        "report": {"product_sha256": "a" * 64, "product_bytes": 4096},
                    }
                },
            }
            with patch("desktop.core.read_ledger", return_value=fake_snap):
                reopened_bad.reconcile_recovered(media)
            self.assertEqual(reopened_bad.tasks["18350::secondary"].phase, "review", f"bad_cam={bad_cam!r}")

        # 4. ALREADY_COMPLETE with conflicting origin request.camera MUST fail closed -> review
        alias_rid = "b" * 32
        p_alias = Planner(self.root / "plan_alias_bad.json")
        p_alias.update([self.ep1], self.now)
        p_alias.book("18350", False, "yes", cameras="secondary")
        p_alias.tasks["18350::secondary"].phase = "vod"
        p_alias.tasks["18350::secondary"].active_run = alias_rid
        p_alias.save()
        reopened_alias = Planner(self.root / "plan_alias_bad.json")
        vsha = sha256_file(media / "verified" / f"{rid_sub}.ts")
        vbytes = (media / "verified" / f"{rid_sub}.ts").stat().st_size

        def fake_read_ledger(_root, run_ids=None):
            if run_ids == [alias_rid]:
                return {
                    "status": "ok",
                    "runs": {
                        alias_rid: {
                            "state": "ALREADY_COMPLETE",
                            "mode": "vod",
                            "target": "same-target",
                            "reused_run": rid_sub,
                            "request": {"episode": self.ep1.gid, "mode": "vod", "camera": "studio-view", "quality": "best"},
                            "report": {"product_sha256": vsha, "product_bytes": vbytes},
                        }
                    },
                }
            return {
                "status": "ok",
                "runs": {
                    rid_sub: {
                        "state": "VERIFIED",
                        "mode": "vod",
                        "target": "same-target",
                        "request": {"episode": self.ep1.gid, "mode": "vod", "camera": "main", "quality": "best"},
                        "report": {"product_sha256": vsha, "product_bytes": vbytes},
                    }
                },
            }

        with patch("desktop.core.read_ledger", side_effect=fake_read_ledger):
            reopened_alias.reconcile_recovered(media)
        self.assertEqual(reopened_alias.tasks["18350::secondary"].phase, "review")

        # 5. Legitimate studio-view run_id cleanly recovers secondary task & restores resolved_camera
        p_ok = Planner(self.root / "plan_ok.json")
        p_ok.update([self.ep1], self.now)
        p_ok.book("18350", False, "yes", cameras="secondary")
        p_ok.tasks["18350::secondary"].phase = "live"
        p_ok.tasks["18350::secondary"].active_run = rid_sub
        p_ok.save()
        reopened_ok = Planner(self.root / "plan_ok.json")
        reopened_ok.reconcile_recovered(media)
        self.assertEqual(reopened_ok.tasks["18350::secondary"].phase, "done")
        self.assertEqual(reopened_ok.tasks["18350::secondary"].resolved_camera, "studio-view")

    def test_batch_atomic_cancel_retry_and_reacquire(self):
        p = Planner(self.root / "plan_batch.json")
        p.update([self.ep1], self.now)
        p.book("18350", False, "yes", cameras="both")
        v_main = p.tasks["18350"].version
        v_sec = p.tasks["18350::secondary"].version

        # Stale version on 2nd task leaves 1st task completely untouched
        self.assertFalse(p.cancel_many([("18350", v_main, "wait"), ("18350::secondary", v_sec + 99, "wait")]))
        self.assertEqual(p.tasks["18350"].phase, "wait")
        self.assertEqual(p.tasks["18350::secondary"].phase, "wait")

        # OSError during save rolls back BOTH tasks atomically
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.cancel_many([("18350", v_main, "wait"), ("18350::secondary", v_sec, "wait")])
        self.assertEqual(p.tasks["18350"].phase, "wait")
        self.assertEqual(p.tasks["18350::secondary"].phase, "wait")

        # Succeeds atomically when valid
        self.assertTrue(p.cancel_many([("18350", v_main, "wait"), ("18350::secondary", v_sec, "wait")]))
        self.assertEqual(p.tasks["18350"].phase, "cancelled")
        self.assertEqual(p.tasks["18350::secondary"].phase, "cancelled")

        # retry_many: mixed invalid target (failed + done) MUST fail all-or-nothing with zero saves
        p.tasks["18350"].phase = "failed"
        p.tasks["18350::secondary"].phase = "done"
        p.save()
        with patch.object(p, "save", wraps=p.save) as spy_save:
            self.assertFalse(p.retry_many(["18350", "18350::secondary"]))
            spy_save.assert_not_called()
        self.assertEqual(p.tasks["18350"].phase, "failed")
        self.assertEqual(p.tasks["18350::secondary"].phase, "done")

        # retry_many: OSError during save rolls back BOTH tasks atomically
        p.tasks["18350::secondary"].phase = "review"
        p.save()
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.retry_many(["18350", "18350::secondary"])
        self.assertEqual(p.tasks["18350"].phase, "failed")
        self.assertEqual(p.tasks["18350::secondary"].phase, "review")
        self.assertTrue(p.retry_many(["18350", "18350::secondary"]))
        self.assertEqual(p.tasks["18350"].phase, "backup")
        self.assertEqual(p.tasks["18350::secondary"].phase, "backup")

        # reacquire_many: mixed invalid target (done + backup) MUST fail all-or-nothing with zero saves
        p.tasks["18350"].phase = "done"
        p.tasks["18350::secondary"].phase = "backup"
        p.save()
        with patch.object(p, "save", wraps=p.save) as spy_save:
            self.assertFalse(p.reacquire_many(["18350", "18350::secondary"]))
            spy_save.assert_not_called()
        self.assertEqual(p.tasks["18350"].phase, "done")

        # reacquire_many: OSError during save rolls back BOTH tasks atomically
        p.tasks["18350::secondary"].phase = "done"
        p.save()
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.reacquire_many(["18350", "18350::secondary"])
        self.assertEqual(p.tasks["18350"].phase, "done")
        self.assertEqual(p.tasks["18350::secondary"].phase, "done")
        self.assertTrue(p.reacquire_many(["18350", "18350::secondary"]))
        self.assertEqual(p.tasks["18350"].phase, "backup")
        self.assertEqual(p.tasks["18350::secondary"].phase, "backup")

    def test_window_dual_camera_ui_cancelled_history_outputs_cancel_menu_and_reacquire(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        media = self.root / "media_ui"
        rid_m = "1" * 32
        rid_s = "2" * 32
        for rid in (rid_m, rid_s):
            ts = media / "runs" / rid / "a000" / "capture.ts"
            ts.parent.mkdir(parents=True, exist_ok=True)
            ts.write_bytes(b"TS" * 64)

        p = Planner(self.root / "plan_ui.json")
        p.update([self.ep1], self.now)

        win = Window(p, offline=True)
        self.addCleanup(destroy_window, win)
        win.render()
        self.assertEqual(win.table.rowCount(), 1)
        win.select(0)

        # 1. Book dual-camera via combobox -> 1 row with "已预约·双机位"
        win.camera_box.setCurrentIndex(1)
        win.book()
        self.assertEqual(win.table.rowCount(), 1)
        self.assertEqual(win.table.item(0, 2).text(), "已预约·双机位")

        # 1b. Cancel ONLY secondary via cancel menu while keeping row selected, then save settings:
        #     camera_box MUST resync to main (0) and saving MUST NOT resurrect cancelled secondary!
        class FakeCancelWaitSecondaryMenu(W.QMenu):
            def exec(self, *_args):
                act = next(a for a in self.actions() if "仅停止 / 取消 副机位" in a.text())
                act.trigger()
                return act

        with patch("desktop.window.W.QMenu", FakeCancelWaitSecondaryMenu), \
             patch.object(W.QMessageBox, "question", return_value=W.QMessageBox.Yes):
            win.cancel()
        self.assertEqual(p.tasks["18350::secondary"].phase, "cancelled")
        self.assertEqual(p.episode_camera_mode("18350"), "main")
        self.assertEqual(win.camera_box.currentIndex(), 0)
        win.important.setChecked(True)
        win.book()
        self.assertEqual(p.episode_camera_mode("18350"), "main")
        self.assertEqual(p.tasks["18350::secondary"].phase, "cancelled")
        self.assertTrue(p.tasks["18350"].important)

        # Re-book dual-camera for subsequent checks
        win.camera_box.setCurrentIndex(1)
        win.book()
        self.assertEqual(p.tasks["18350::secondary"].phase, "wait")

        # 2. Secondary has preserved history, then user switches to main-only -> cancelled secondary
        #    MUST NOT inflate active state to "已预约·双机位" or "录制中(1/2)"
        p.note_run("18350::secondary", rid_s)
        p.note_camera("18350::secondary", "studio-view")
        win.camera_box.setCurrentIndex(0)
        win.book()
        self.assertEqual(p.tasks["18350::secondary"].phase, "cancelled")
        self.assertEqual(win.table.item(0, 2).text(), "已预约")
        p.tick(self.now, slots=2)
        p.note_run("18350", rid_m)
        win.render()
        self.assertEqual(win.table.item(0, 2).text(), "录制中")
        self.assertEqual(win.book_btn.text(), "追加另一机位")

        # 3. Mid-broadcast add revives secondary without disturbing main
        win.book()
        self.assertEqual(p.tasks["18350"].phase, "live")
        self.assertEqual(p.tasks["18350::secondary"].phase, "wait")
        p.tick(self.now, slots=2)
        p.note_camera("18350::secondary", "studio-view")
        win.render()
        self.assertEqual(win.table.item(0, 2).text(), "录制中·双机位")
        self.assertIn("【主机位", win.report.text())
        self.assertIn("【副机位（studio-view）", win.report.text())

        # 4. _output_entries() prefixes both cameras distinctly
        fake_rt = Mock()
        fake_rt.cfg = {"paths": {"media_root": str(media)}}
        fake_rt.folders = {}
        fake_rt.live_alerts = {}
        win.runtime = fake_rt
        entries = win._output_entries()
        labels = [lbl for lbl, _ in entries]
        self.assertTrue(any(lbl.startswith("[主机位]") for lbl in labels), labels)
        self.assertTrue(any(lbl.startswith("[副机位（studio-view）]") for lbl in labels), labels)

        # 5. Cancel menu stops only secondary while keeping main active
        class FakeMenu(W.QMenu):
            def exec(self, *_args):
                act = next(a for a in self.actions() if "仅停止 / 取消 副机位" in a.text())
                act.trigger()
                return act

        with patch("desktop.window.W.QMenu", FakeMenu), \
             patch.object(W.QMessageBox, "question", return_value=W.QMessageBox.Yes):
            win.cancel()
        self.assertEqual(p.tasks["18350"].stopping, "")
        self.assertEqual(p.tasks["18350::secondary"].stopping, "cancel")

        # 6. Reacquire UI triggers atomic reacquire_many for LOST verified archives
        p.tasks["18350::secondary"].stopping = ""
        p.finish("18350", Result("VERIFIED", "ok", run=rid_m), self.now + 10)
        p.finish("18350::secondary", Result("VERIFIED", "ok", run=rid_s), self.now + 10)
        self.assertEqual(p.tasks["18350"].phase, "done")
        self.assertEqual(p.tasks["18350::secondary"].phase, "done")
        lost_snap = {
            "status": "ok",
            "runs": {
                rid_m: {"state": "LOST", "reasons": ["PUBLISHED_FILE_MISSING_OR_CHANGED"]},
                rid_s: {"state": "LOST", "reasons": ["PUBLISHED_FILE_MISSING_OR_CHANGED"]},
            },
        }
        with patch("desktop.services.read_ledger", return_value=lost_snap):
            win._refresh_ledger(force=True)
            win.render()
            self.assertFalse(win.reacquire_btn.isHidden())
            win.reacquire()
        self.assertEqual(p.tasks["18350"].phase, "backup")
        self.assertEqual(p.tasks["18350::secondary"].phase, "backup")

    def test_window_async_stop_secondary_resyncs_camera_box_without_overwriting_unsaved_edit(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        p = Planner(self.root / "plan_async_stop.json")
        p.update([self.ep1], self.now)

        # Start secondary on slots=1, then add main mid-broadcast (main=wait, secondary=live)
        p.book("18350", False, "unknown", cameras="secondary")
        self.assertEqual(p.tick(self.now, slots=1), [("live", "18350::secondary")])
        p.book("18350", False, "unknown", cameras="both")
        self.assertEqual(p.tasks["18350"].phase, "wait")
        self.assertEqual(p.tasks["18350::secondary"].phase, "live")

        win = Window(p, offline=True)
        self.addCleanup(destroy_window, win)
        win.render()
        win.select(0)
        self.assertEqual(win.camera_box.currentIndex(), 1)

        # 1. Cancel ONLY active secondary via cancel menu -> stopping="cancel", still live/both
        class FakeStopActiveSecondaryMenu(W.QMenu):
            def exec(self, *_args):
                act = next(a for a in self.actions() if "仅停止 / 取消 副机位" in a.text())
                act.trigger()
                return act

        with patch("desktop.window.W.QMenu", FakeStopActiveSecondaryMenu), \
             patch.object(W.QMessageBox, "question", return_value=W.QMessageBox.Yes):
            win.cancel()
        self.assertEqual(p.tasks["18350::secondary"].stopping, "cancel")
        self.assertEqual(p.episode_camera_mode("18350"), "both")

        # 2. Async stop finishes -> secondary becomes cancelled, mode flips both -> main
        #    Rendering the same selected row MUST resync camera_box to main (0)
        p.finish("18350::secondary", Result("INTERRUPTED", "stopped"), self.now + 5)
        self.assertEqual(p.tasks["18350::secondary"].phase, "cancelled")
        self.assertEqual(p.episode_camera_mode("18350"), "main")
        win.render()
        self.assertEqual(win.camera_box.currentIndex(), 0)

        # 3. Editing important and saving MUST NOT resurrect the cancelled secondary camera
        win.important.setChecked(True)
        win.book()
        self.assertEqual(p.episode_camera_mode("18350"), "main")
        self.assertEqual(p.tasks["18350::secondary"].phase, "cancelled")
        self.assertTrue(p.tasks["18350"].important)

        # 4. Normal periodic render() MUST NOT overwrite user's unsaved camera_box selection
        win.camera_box.setCurrentIndex(1)
        win.render()
        self.assertEqual(win.camera_box.currentIndex(), 1)
        self.assertEqual(p.episode_camera_mode("18350"), "main")


if __name__ == "__main__":
    unittest.main()
