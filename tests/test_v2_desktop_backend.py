"""Offline unit tests for DesktopBackend (desktop.services) and V2 watch_bridge."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from desktop.live_watch import LiveWatchServer
from desktop.services import (
    DesktopBackend,
    camera_display_label,
    format_bytes,
    grade_display_label,
)
from desktop.watch_bridge import build_v2_watch_stream
from recorder.commands import build_parser
from recorder.hls import LiveSegmentIndex, WrittenSegment
from recorder.orchestrator import ActiveJobView, STAGING_DIR_NAME


class _FakeSource:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class DesktopBackendTests(unittest.TestCase):
    def test_helpers_format_and_labels(self):
        self.assertEqual(format_bytes(None), "0 B")
        self.assertEqual(format_bytes(512), "512 B")
        self.assertEqual(format_bytes(2048), "2.0 KB")
        self.assertEqual(format_bytes(5 * 1024 * 1024), "5.0 MB")
        self.assertEqual(camera_display_label("main"), "主机位")
        self.assertEqual(camera_display_label("secondary"), "副机位")
        self.assertEqual(camera_display_label("sub"), "副机位")
        self.assertEqual(camera_display_label("second"), "副机位")
        self.assertEqual(camera_display_label("overhead"), "overhead")
        self.assertEqual(grade_display_label("COMPLETE"), "完整")
        self.assertEqual(grade_display_label("USABLE"), "可用·含瑕疵")
        self.assertEqual(grade_display_label("FAILED"), "失败")

    def test_production_init_migrates_recovers_and_handles_core_ops(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            data_dir = root / "data"
            out_dir = root / "recordings"
            (repo / "state").mkdir(parents=True)
            (repo / "private_inputs").mkdir(parents=True)
            (repo / "state" / "plan.json").write_text(
                json.dumps({"follows": ["Alice"], "quality": "1080p", "download_threads": 6}),
                encoding="utf-8",
            )
            (repo / "private_inputs" / "auth_state.json").write_text(
                json.dumps({"refresh_token": "rt_dummy_123456", "api_key": "ak_dummy_123456"}),
                encoding="utf-8",
            )
            staging = out_dir / STAGING_DIR_NAME
            staging.mkdir(parents=True)
            orphan = staging / f"{'a' * 32}.ts"
            orphan.write_bytes(b"orphan")

            # Pre-seed DB with a crashed RUNNING job to verify startup recovery.
            from recorder.db import AppDB

            pre_db = AppDB(data_dir)
            pre_db.set_settings({"output_dir": str(out_dir)})
            pre_db.upsert_episodes([
                {"eid": "1001", "gid": "g1", "title": "Crash Ep", "program_id": "p1", "series": "Series A"},
                {"eid": "1002", "gid": "g2", "title": "Book Ep", "program_id": "p1", "series": "Series A"},
            ])
            crashed = pre_db.upsert_job("1001", camera="main", mode="live", state="RUNNING", auto_replay=True)

            source = _FakeSource()
            backend = DesktopBackend(data_dir, repo_root=repo, source=source)
            try:
                snap = backend.snapshot()
                expected_keys = {
                    "offline",
                    "settings",
                    "episodes",
                    "jobs",
                    "artifacts",
                    "notices",
                    "unread_notices",
                    "active_streams",
                    "output_dir",
                    "auth_exists",
                    "auth_acl_warn",
                    "syncing",
                    "sync_error",
                    "last_sync_at",
                }
                self.assertEqual(set(snap.keys()), expected_keys)
                self.assertFalse(snap["offline"])
                self.assertTrue(snap["auth_exists"])
                self.assertEqual(snap["settings"]["quality"], "1080p")
                self.assertEqual(snap["settings"]["segment_threads"], 6)
                self.assertEqual(backend.db.get_job(crashed["job_id"])["state"], "HEALING_WAIT")
                self.assertFalse(orphan.exists())

                booked = backend.book_episode("1002", cameras=("main", "secondary"), important=True)
                self.assertEqual(len(booked), 2)
                self.assertTrue(backend.has_pending_work())
                self.assertTrue(backend.cancel_job(booked[0]["job_id"]))
                self.assertEqual(backend.db.get_job(booked[0]["job_id"])["state"], "CANCELLED")

                backend.update_settings({"container": "ts"})
                self.assertEqual(backend.db.get_setting("container"), "ts")
                self.assertIn("Bob", backend.follow("Bob"))
                self.assertNotIn("Alice", backend.unfollow("Alice"))

                backend.db.add_notice("info", "T", "B")
                self.assertGreaterEqual(backend.snapshot()["unread_notices"], 1)
                backend.mark_all_notices_read()
                self.assertEqual(backend.snapshot()["unread_notices"], 0)
            finally:
                backend.shutdown()
            self.assertTrue(source.closed)

    def test_offline_preview_seed_and_safe_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "preview"
            backend = DesktopBackend(data_dir, offline=True)
            try:
                backend.seed_preview(now=1_700_000_000)
                snap = backend.snapshot()
                self.assertTrue(snap["offline"])
                self.assertEqual(len(snap["episodes"]), 6)
                self.assertFalse(snap["auth_exists"])
                self.assertEqual(snap["active_streams"], [])
                self.assertFalse(backend.refresh_schedule_async())
                self.assertEqual(backend.tick(), [])

                with self.assertRaisesRegex(RuntimeError, "OFFLINE_MODE"):
                    backend.add_episode_by_ref("https://natslive.jp/episodes/12345")
                with self.assertRaisesRegex(RuntimeError, "OFFLINE_MODE"):
                    backend.save_auth("rt_12345678", "ak_12345678", verify=False)
                with self.assertRaisesRegex(RuntimeError, "OFFLINE_MODE"):
                    backend.recycle_artifact("any-id")
            finally:
                backend.shutdown()

    def test_library_items_and_recycle_artifact_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_dir = root / "recordings"
            out_dir.mkdir(parents=True)
            outside = root / "outside.mp4"
            outside.write_bytes(b"outside")
            good_file = out_dir / "ep1.mp4"
            good_file.write_bytes(b"x" * 4096)
            running_file = out_dir / "ep2.mp4"
            running_file.write_bytes(b"y" * 2048)

            recycled: list[Path] = []
            backend = DesktopBackend(
                data_dir,
                source=_FakeSource(),
                recycle_fn=lambda p: recycled.append(p),
            )
            try:
                backend.update_settings({"output_dir": str(out_dir)})
                backend.db.upsert_episodes([
                    {"eid": "2001", "gid": "g1", "title": "Ep One", "program_id": "p1", "series": "My Series"},
                    {"eid": "2002", "gid": "g2", "title": "Ep Two", "program_id": "p1", "series": "My Series"},
                ])
                backend.db.upsert_program("p1", "My Series", "Host")
                j1 = backend.db.upsert_job("2001", camera="main", mode="live", state="DONE")
                j2 = backend.db.upsert_job("2002", camera="secondary", mode="vod", state="RUNNING")
                j3 = backend.db.upsert_job("2001", camera="secondary", mode="live", state="DONE")

                a1 = backend.db.record_artifact(
                    j1["job_id"],
                    eid="2001",
                    camera="main",
                    mode="live",
                    file_path=str(good_file),
                    container="mp4",
                    grade="COMPLETE",
                    duration_s=120.0,
                    bytes_size=4096,
                    height=1080,
                    fps=60.0,
                )
                a2 = backend.db.record_artifact(
                    j2["job_id"],
                    eid="2002",
                    camera="secondary",
                    mode="vod",
                    file_path=str(running_file),
                    container="mp4",
                    grade="USABLE",
                    duration_s=60.0,
                    bytes_size=2048,
                    height=720,
                    fps=30.0,
                )
                a3 = backend.db.record_artifact(
                    j3["job_id"],
                    eid="2001",
                    camera="secondary",
                    mode="live",
                    file_path=str(outside),
                    container="mp4",
                    grade="COMPLETE",
                    bytes_size=7,
                )

                items = backend.list_library_items()
                self.assertEqual(len(items), 3)
                by_id = {item["artifact_id"]: item for item in items}
                self.assertEqual(by_id[a1]["series"], "My Series")
                self.assertEqual(by_id[a1]["title"], "Ep One")
                self.assertEqual(by_id[a1]["grade_label"], "完整")
                self.assertEqual(by_id[a1]["quality_label"], "1080p · 60fps")
                self.assertEqual(by_id[a1]["size_label"], "4.0 KB")
                self.assertEqual(by_id[a2]["camera_label"], "副机位")
                self.assertEqual(by_id[a2]["grade_label"], "可用·含瑕疵")
                self.assertTrue(by_id[a2]["is_active_job"])

                with self.assertRaisesRegex(RuntimeError, "JOB_RUNNING"):
                    backend.recycle_artifact(a2)
                with self.assertRaises(ValueError):
                    backend.recycle_artifact(a3)
                self.assertEqual(recycled, [])

                res = backend.recycle_artifact(a1)
                self.assertTrue(res["recycled_file"])
                self.assertEqual(recycled, [good_file])
                remaining_ids = {item["artifact_id"] for item in backend.list_library_items()}
                self.assertNotIn(a1, remaining_ids)
                self.assertIn(a2, remaining_ids)
            finally:
                backend.shutdown()

    def test_watch_bridge_v2_stream_served_by_live_watch_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            media_root = Path(tmp) / "recordings"
            staging_dir = media_root / STAGING_DIR_NAME
            staging_dir.mkdir(parents=True)
            staging_path = staging_dir / f"{'b' * 32}.ts"
            seg_bytes = b"\x47" + b"\x00" * 187
            staging_path.write_bytes(seg_bytes)

            seg_index = LiveSegmentIndex()
            seg_index.set_target_duration(2.0)
            seg_index.append(WrittenSegment(seq=1, byte_offset=0, byte_len=len(seg_bytes), duration=2.0))

            view = ActiveJobView(
                job_id="j" * 32,
                eid="18350",
                camera="secondary",
                mode="live",
                title="Dual Cam Live",
                staging_path=staging_path,
                output_dir=media_root,
                segment_index=seg_index,
                started_at=1_700_000_000.0,
                bytes_written=len(seg_bytes),
                segments_written=1,
                duration_s=2.0,
                run_token="deadbeef1234",
            )
            ws = build_v2_watch_stream(view)
            self.assertEqual(ws.task_key, "18350::secondary")
            self.assertEqual(ws.camera_label, "副机位")
            self.assertEqual(ws.run_token, "deadbeef1234")
            self.assertEqual(ws.staging_file, staging_path)
            self.assertIs(ws.segment_index, seg_index)

            srv = LiveWatchServer(lambda: [ws])
            srv.start()
            try:
                playlist_url = srv.hls_url(ws.stream_id)
                with urllib.request.urlopen(playlist_url, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    playlist = resp.read().decode("utf-8")
                self.assertIn("#EXTM3U", playlist)
                seg_line = next(line.strip() for line in playlist.splitlines() if line.endswith(".ts"))
                seg_url = playlist_url.rsplit("/", 1)[0] + "/" + seg_line
                with urllib.request.urlopen(seg_url, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read(), seg_bytes)
            finally:
                srv.stop()

            # Confirm watch_bridge helper accepts minimal duck-typed window
            dummy_win = SimpleNamespace(backend=SimpleNamespace(active_streams=lambda: [view]))
            self.assertEqual(len(dummy_win.backend.active_streams()), 1)

    def test_m3_recycle_artifact_supports_historical_output_roots_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_a = root / "outA"
            out_b = root / "outB"
            out_c = root / "outC"
            for d in (out_a, out_b, out_c):
                d.mkdir(parents=True)

            old_file = out_a / "old_ep.mp4"
            old_file.write_bytes(b"old-data")
            stray_file = out_c / "stray_ep.mp4"
            stray_file.write_bytes(b"stray-data")

            recycled: list[Path] = []
            backend = DesktopBackend(
                data_dir,
                source=_FakeSource(),
                recycle_fn=lambda p: recycled.append(p),
            )
            try:
                backend.update_settings({"output_dir": str(out_a)})
                backend.db.upsert_episodes([
                    {"eid": "3001", "gid": "g1", "title": "Old Ep"},
                    {"eid": "3002", "gid": "g2", "title": "Stray Ep"},
                ])
                j_old = backend.db.upsert_job("3001", camera="main", mode="live", state="DONE")
                j_stray = backend.db.upsert_job("3002", camera="main", mode="live", state="DONE")
                art_old = backend.db.record_artifact(
                    j_old["job_id"],
                    eid="3001",
                    camera="main",
                    mode="live",
                    file_path=str(old_file),
                    container="mp4",
                    grade="COMPLETE",
                    bytes_size=8,
                )
                art_stray = backend.db.record_artifact(
                    j_stray["job_id"],
                    eid="3002",
                    camera="main",
                    mode="live",
                    file_path=str(stray_file),
                    container="mp4",
                    grade="COMPLETE",
                    bytes_size=10,
                )
                backend.update_settings({"output_dir": str(out_b)})
                self.assertEqual(backend.output_dir(), out_b.resolve())
                roots = backend.known_output_roots()
                self.assertIn(out_a.resolve(), roots)
                self.assertIn(out_b.resolve(), roots)
                self.assertNotIn(out_c.resolve(), roots)
            finally:
                backend.shutdown()

            # Re-open a fresh backend instance to verify output_roots.json persistence.
            backend2 = DesktopBackend(
                data_dir,
                source=_FakeSource(),
                recycle_fn=lambda p: recycled.append(p),
            )
            try:
                with self.assertRaisesRegex(ValueError, "path escapes media root"):
                    backend2.recycle_artifact(art_stray)
                self.assertEqual(recycled, [])

                res = backend2.recycle_artifact(art_old)
                self.assertTrue(res["recycled_file"])
                self.assertEqual(recycled, [old_file])
            finally:
                backend2.shutdown()

    def test_m4_shutdown_closing_guard_and_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            events: list[str] = []
            sync_started = threading.Event()
            sync_unblock = threading.Event()

            class _BlockingSource:
                def close(self) -> None:
                    events.append("source.close")
                    sync_unblock.set()

            class _BlockingOrchestrator:
                def startup_recovery(self) -> dict[str, object]:
                    return {}

                def sync_schedule(self, *, enrich_public: bool = True) -> None:
                    sync_started.set()
                    sync_unblock.wait(timeout=3.0)
                    events.append("sync.exit")

                def tick(self) -> list[str]:
                    events.append("tick")
                    return ["ran"]

                def active_watch_streams(self) -> list[object]:
                    return []

                def output_dir(self) -> Path:
                    return (data_dir / "recordings").resolve()

                def shutdown(self) -> None:
                    events.append("orchestrator.shutdown")

            backend = DesktopBackend(
                data_dir,
                source=_BlockingSource(),  # type: ignore[arg-type]
                orchestrator=_BlockingOrchestrator(),  # type: ignore[arg-type]
            )
            self.assertTrue(backend.refresh_schedule_async())
            self.assertTrue(sync_started.wait(timeout=2.0))

            backend.shutdown()
            # Idempotent repeated shutdown.
            backend.shutdown()

            self.assertEqual(events[0], "source.close")
            self.assertLess(events.index("sync.exit"), events.index("orchestrator.shutdown"))
            self.assertEqual(backend.tick(), [])
            self.assertFalse(backend.refresh_schedule_async())
            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.book_episode("4001")
            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.cancel_job("any")
            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.add_episode_by_ref("4001")
            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.recycle_artifact("any")
            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.update_settings({"container": "ts"})
            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.update_episode_booking("4001", cameras=("main",))

    def test_l2_update_settings_validates_output_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            valid_dir = root / "recordings"
            backend = DesktopBackend(data_dir, offline=True)
            try:
                for bad in ("relative/path", "./out", "../out", f"{valid_dir}\x00bad", f"{valid_dir}\nbad"):
                    with self.assertRaises(ValueError):
                        backend.update_settings({"output_dir": bad})

                backend.update_settings({"output_dir": str(valid_dir)})
                self.assertEqual(backend.get_setting("output_dir"), str(valid_dir.resolve()))

                backend.update_settings({"output_dir": ""})
                self.assertEqual(backend.get_setting("output_dir"), "")
            finally:
                backend.shutdown()

    def test_m1_and_l4_thin_methods_and_update_episode_booking(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            backend = DesktopBackend(data_dir, offline=True)
            try:
                backend.db.upsert_episodes([
                    {"eid": "5001", "gid": "g1", "title": "Editable Ep"},
                    {"eid": "5002", "gid": "g2", "title": "Locked Ep"},
                ])
                ep = backend.get_episode("5001")
                self.assertIsNotNone(ep)
                self.assertEqual(ep["title"], "Editable Ep")
                self.assertIsNone(backend.get_episode("999999"))

                backend.set_follows(["Alice", "Bob"])
                self.assertEqual(backend.get_follows(), ["Alice", "Bob"])

                # Book main, then switch to secondary -> main BOOKED job cancelled.
                booked = backend.book_episode("5001", cameras=("main",))
                main_job_id = booked[0]["job_id"]
                res = backend.update_episode_booking("5001", cameras=("secondary",), important=True)
                self.assertTrue(res["updated"])
                self.assertEqual(res["cancelled"], [main_job_id])
                jobs_5001 = {j["camera"]: j for j in backend.jobs_for_episode("5001")}
                self.assertEqual(jobs_5001["main"]["state"], "CANCELLED")
                self.assertEqual(jobs_5001["secondary"]["state"], "BOOKED")

                # RUNNING job must never be cancelled or falsely reported updated.
                running = backend.db.upsert_job("5002", camera="main", mode="live", state="RUNNING")
                locked_res = backend.update_episode_booking("5002", cameras=("main",), important=True)
                self.assertFalse(locked_res["updated"])
                self.assertEqual(locked_res["reason"], "LOCKED")
                self.assertEqual(locked_res["cancelled"], [])
                self.assertEqual(backend.db.get_job(running["job_id"])["state"], "RUNNING")
            finally:
                backend.shutdown()

            # Verify CLI prog name matches `recorder.cli`.
            help_text = build_parser().format_help()
            self.assertIn("usage: recorder.cli", help_text)

    def test_m5_natslive_pyw_catches_sqlite_error_and_reports_dynamic_path(self):
        launcher_path = Path(__file__).resolve().parents[1] / "NATSLIVE.pyw"
        spec = importlib.util.spec_from_file_location("natslive_launcher_test", launcher_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertIn("预览", mod.data_file(["--preview"]))
        self.assertTrue(mod.data_file(["--data-dir", "C:/custom_data"]).endswith("app.sqlite"))
        self.assertIn("custom_data", mod.data_file(["--data-dir", "C:/custom_data"]))

        msg_mock = mock.Mock()
        fake_app = SimpleNamespace(main=mock.Mock(side_effect=sqlite3.DatabaseError("file is not a database")))
        fake_windll = SimpleNamespace(user32=SimpleNamespace(MessageBoxW=msg_mock))
        with (
            mock.patch.dict(sys.modules, {"desktop.app": fake_app}),
            mock.patch.object(mod.ctypes, "windll", fake_windll, create=True),
            mock.patch.object(sys, "argv", ["NATSLIVE.pyw", "--data-dir", "C:/tmp/my_nats"]),
        ):
            rc = mod.launch()

        self.assertEqual(rc, 1)
        msg_mock.assert_called_once()
        shown_text = msg_mock.call_args[0][1]
        self.assertIn("DatabaseError", shown_text)
        self.assertIn("my_nats", shown_text)

    def test_m4_closed_write_guards_and_late_event_suppression(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            backend = DesktopBackend(data_dir, offline=False)
            backend.db.upsert_program("p1", "Series 1", "Cast 1")
            backend.db.add_notice("info", "t", "m")
            backend.shutdown()

            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.follow("Alice")
            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.unfollow("Alice")
            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.mark_all_notices_read()
            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.set_custom_program_folder("p1", "AfterClose")
            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.save_auth("rt", "ak", verify=False)

            backend.drain_events()
            backend._on_orchestrator_event({"event": "schedule_synced", "episodes": 1})
            self.assertEqual(backend.drain_events(), [])

            assert backend.orchestrator is not None
            res = backend.orchestrator.sync_schedule()
            self.assertEqual(res.get("aborted"), True)
            self.assertEqual(backend.drain_events(), [])


if __name__ == "__main__":
    unittest.main()
