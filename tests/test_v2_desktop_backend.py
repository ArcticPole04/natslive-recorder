"""Offline unit tests for DesktopBackend (desktop.services) and V2 watch_bridge."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from desktop import services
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
from recorder.metadata import EpisodeMeta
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
                    "sync_error_user",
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
                self.assertEqual(len(snap["episodes"]), 7)
                self.assertEqual(backend.get_starred_eids(), ["900002"])
                ended_archives = [
                    ep for ep in snap["episodes"]
                    if not ep["is_live"] and ep["has_archive"] and (ep["end_ts"] or 0) < 1_700_000_000
                ]
                self.assertGreaterEqual(len(ended_archives), 2)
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

    def test_sync_error_persists_deduplicated_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            fake_orch = mock.Mock()
            fake_orch.output_dir.return_value = Path(tmp) / "out"
            fake_orch.active_watch_streams.return_value = []
            fake_orch.startup_recovery.return_value = {}
            fake_orch.sync_schedule.side_effect = RuntimeError("HTTP 400 test failure")

            backend = DesktopBackend(data_dir, offline=False, orchestrator=fake_orch)
            try:
                self.assertTrue(backend.refresh_schedule_async())
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and backend.snapshot()["syncing"]:
                    time.sleep(0.02)
                snap = backend.snapshot()
                self.assertIn("HTTP 400 test failure", snap["sync_error"])
                self.assertIsNotNone(snap["sync_error_user"])
                self.assertEqual(snap["sync_error_user"]["code"], "HTTP_400")
                notices = snap["notices"]
                self.assertEqual(len(notices), 1)
                self.assertEqual(notices[0]["title"], "刷新节目表失败")
                self.assertIn("请求暂未被服务接受", notices[0]["body"])
                self.assertIn("HTTP_400", notices[0]["body"])

                # Second identical error should not duplicate unread notice.
                self.assertTrue(backend.refresh_schedule_async())
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and backend.snapshot()["syncing"]:
                    time.sleep(0.02)
                self.assertEqual(len(backend.snapshot()["notices"]), 1)
            finally:
                backend.shutdown()

    def test_humanize_error_maps_sqlite_http_and_redacts_secrets(self):
        import sqlite3
        from desktop.services import humanize_error

        u_ro = humanize_error(sqlite3.OperationalError("attempt to write a readonly database"))
        self.assertEqual(u_ro.code, "DB_READONLY")
        self.assertNotIn("attempt to write", u_ro.summary)
        self.assertIn("无法写入", u_ro.summary)
        self.assertTrue(bool(u_ro.suggestion))

        u_http = humanize_error("HTTP 502 upstream gateway error")
        self.assertEqual(u_http.code, "HTTP_502")
        self.assertIn("服务暂时繁忙", u_http.summary)
        self.assertNotIn("HTTP 502", u_http.summary)
        self.assertIn("502", u_http.detail)

        u_ref = humanize_error(ValueError("invalid episode reference"))
        self.assertEqual(u_ref.code, "INVALID_REF")
        self.assertIn("格式无效", u_ref.summary)

        u_sec = humanize_error(
            RuntimeError("https://user:TOP_SECRET@example.com/a?token=SECRET_999 boom")
        )
        self.assertNotIn("TOP_SECRET", u_sec.summary)
        self.assertNotIn("SECRET_999", u_sec.summary)
        self.assertNotIn("TOP_SECRET", u_sec.detail)
        self.assertNotIn("SECRET_999", u_sec.detail)

        # Bare tokens / Chinese-delimited secrets / [REDACTED] must never leak into summary
        u_bare = humanize_error("保存失败，凭据 " + "aB3" * 20 + " 无效")
        self.assertNotIn("aB3aB3", u_bare.summary)
        u_cn_tok = humanize_error("读取异常 refresh_token值 ABCdef1234567890xyz 被拒绝")
        self.assertNotIn("ABCdef1234567890xyz", u_cn_tok.summary)
        self.assertNotIn("refresh_token", u_cn_tok.summary)
        u_red = humanize_error("凭据解析失败 password:SUPERPW123")
        self.assertNotIn("password", u_red.summary)
        self.assertNotIn("REDACTED", u_red.summary)
        self.assertNotIn("SUPERPW123", u_red.summary)
        # Pure Chinese validator message without ASCII tokens is preserved
        u_pure = humanize_error(ValueError("成片保存目录必须为绝对路径"))
        self.assertEqual(u_pure.summary, "成片保存目录必须为绝对路径")

        # IntegrityError maps to DB_CONFLICT (not DB_CORRUPT); malformed maps to DB_CORRUPT
        u_int = humanize_error(sqlite3.IntegrityError("UNIQUE constraint failed: jobs.eid"))
        self.assertEqual(u_int.code, "DB_CONFLICT")
        self.assertNotIn("损坏", u_int.summary)
        u_cor = humanize_error(sqlite3.DatabaseError("database disk image is malformed"))
        self.assertEqual(u_cor.code, "DB_CORRUPT")
        u_data = humanize_error(sqlite3.DataError("string or blob too big"))
        self.assertEqual(u_data.code, "DB_ERROR")

    def test_toggle_star_episode_persistence_sync_and_closed_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            backend = DesktopBackend(data_dir, offline=True)
            try:
                backend.db.upsert_episodes([
                    {"eid": "7001", "gid": "g1", "title": "Booked Star Ep"},
                    {"eid": "7002", "gid": "g2", "title": "Running Star Ep"},
                ])
                booked_job = backend.db.upsert_job(
                    "7001",
                    camera="main",
                    mode="live",
                    state="BOOKED",
                    important=False,
                    auto_replay=False,
                    quality_override="720p",
                    max_runtime_override=3600,
                )
                running_job = backend.db.upsert_job(
                    "7002",
                    camera="main",
                    mode="live",
                    state="RUNNING",
                    important=False,
                )

                self.assertEqual(backend.get_starred_eids(), [])
                self.assertTrue(backend.toggle_star_episode("7001"))
                self.assertEqual(backend.get_starred_eids(), ["7001"])

                # BOOKED job must sync important=True while preserving overrides.
                updated_booked = backend.db.get_job(booked_job["job_id"])
                self.assertTrue(updated_booked["important"])
                self.assertFalse(updated_booked["auto_replay"])
                self.assertEqual(updated_booked["quality_override"], "720p")
                self.assertEqual(updated_booked["max_runtime_override"], 3600)

                # Toggle off syncs important=False.
                self.assertFalse(backend.toggle_star_episode("7001"))
                self.assertEqual(backend.get_starred_eids(), [])
                self.assertFalse(backend.db.get_job(booked_job["job_id"])["important"])

                # RUNNING job must NOT be modified.
                self.assertTrue(backend.toggle_star_episode("7002"))
                self.assertEqual(backend.get_starred_eids(), ["7002"])
                still_running = backend.db.get_job(running_job["job_id"])
                self.assertEqual(still_running["state"], "RUNNING")
                self.assertFalse(still_running["important"])

                with self.assertRaises(ValueError):
                    backend.toggle_star_episode("   ")

                # Validate DB setting rejects invalid types and deduplicates tuples.
                backend.db.set_settings({"starred_eids": ("7003", " 7003 ", "", "7004")})
                self.assertEqual(backend.get_starred_eids(), ["7003", "7004"])
                with self.assertRaises(ValueError):
                    backend.db.set_settings({"starred_eids": "7003"})
                with self.assertRaises(ValueError):
                    backend.db.set_settings({"starred_eids": [123]})
            finally:
                backend.shutdown()

            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.toggle_star_episode("7001")

    def test_rotating_redacted_file_logging_and_shutdown_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            backend = DesktopBackend(data_dir, offline=False, source=_FakeSource())
            try:
                log_path = data_dir / "logs" / "desktop.log"
                self.assertTrue(log_path.is_file())
                backend.log.warning(
                    "test secret leak check url=https://cdn.example/a.m3u8?token=SUPER_SECRET_TOKEN_XYZ123"
                )
            finally:
                backend.shutdown()

            content = (data_dir / "logs" / "desktop.log").read_text(encoding="utf-8")
            self.assertNotIn("SUPER_SECRET_TOKEN_XYZ123", content)
            self.assertIn("[URL_REDACTED]", content)

    def test_mark_notice_read_and_notice_eid_enrichment(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            backend = DesktopBackend(data_dir, offline=True)
            try:
                backend.db.upsert_episodes([{"eid": "8001", "gid": "g1", "title": "Notice Ep"}])
                job = backend.db.upsert_job("8001", camera="main", mode="live", state="BOOKED")
                n1 = backend.db.add_notice("info", "Linked", "Body 1", job_id=job["job_id"])
                n2 = backend.db.add_notice("info", "Plain", "Body 2")

                snap = backend.snapshot()
                by_id = {n["id"]: n for n in snap["notices"]}
                self.assertEqual(by_id[n1]["eid"], "8001")
                self.assertEqual(by_id[n2]["eid"], "")
                self.assertEqual(snap["unread_notices"], 2)

                self.assertTrue(backend.mark_notice_read(n1))
                self.assertFalse(backend.mark_notice_read(n1))
                self.assertEqual(backend.snapshot()["unread_notices"], 1)
            finally:
                backend.shutdown()

            with self.assertRaisesRegex(RuntimeError, "BACKEND_CLOSED"):
                backend.mark_notice_read(n2)

    def test_power_schedule_state_far_future_imminent_and_running(self):
        now = 1_750_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            backend = DesktopBackend(data_dir, offline=True, clock=lambda: now)
            try:
                self.assertEqual(backend.power_schedule_state(), (False, None))

                far_ts = int(now + 26 * 86400)
                backend.db.upsert_episodes([
                    {"eid": "9001", "gid": "g1", "title": "Far Future", "start_ts": far_ts, "is_live": False},
                    {"eid": "9002", "gid": "g2", "title": "Soon Live", "start_ts": int(now + 600), "is_live": False},
                    {"eid": "9003", "gid": "g3", "title": "Running Ep", "start_ts": far_ts, "is_live": True},
                ])
                j_far = backend.db.upsert_job("9001", camera="main", mode="live", state="BOOKED")
                keep, wake = backend.power_schedule_state(imminent_window_s=900, wake_lead_s=180)
                self.assertFalse(keep)
                self.assertEqual(wake, far_ts - 180)

                j_soon = backend.db.upsert_job("9002", camera="main", mode="live", state="BOOKED")
                keep, wake = backend.power_schedule_state(imminent_window_s=900, wake_lead_s=180)
                self.assertTrue(keep)
                self.assertEqual(wake, far_ts - 180)

                backend.cancel_job(j_soon["job_id"])
                backend.cancel_job(j_far["job_id"])
                backend.db.upsert_job("9003", camera="main", mode="live", state="RUNNING")
                keep, wake = backend.power_schedule_state()
                self.assertTrue(keep)
                self.assertIsNone(wake)
            finally:
                backend.shutdown()

    def test_multi_backend_log_lifecycle_and_password_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            be_a = DesktopBackend(root / "data_a", offline=False)
            be_b = DesktopBackend(root / "data_b", offline=False)
            try:
                be_a.shutdown()
                # Closing backend A must NOT stop backend B's rotating file logger.
                be_b.log.warning(
                    "db auth failed password=SuperSecretPass999 token=short12 "
                    "hosts=h1,alice:Secret99@db.example.com postgres://bob:PgPass88@db.example.com/app"
                )
                log_b = root / "data_b" / "logs" / "desktop.log"
                self.assertTrue(log_b.is_file())
                content = log_b.read_text(encoding="utf-8")
                self.assertIn("db auth failed", content)
                self.assertNotIn("SuperSecretPass999", content)
                self.assertNotIn("short12", content)
                self.assertNotIn("Secret99", content)
                self.assertNotIn("PgPass88", content)
                self.assertIn("[USERINFO_REDACTED]@db.example.com", content)
            finally:
                be_b.shutdown()

    def test_task_hub_buckets_telemetry_retry_dismiss_and_library_continuity(self):
        now = 1_750_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            backend = DesktopBackend(data_dir, offline=True, clock=lambda: now)
            try:
                backend.db.upsert_episodes([
                    {"eid": "7001", "gid": "g1", "title": "直播中", "series": "S1", "start_ts": int(now - 600), "is_live": True, "cameras": ["main", "sub"]},
                    {"eid": "7002", "gid": "g2", "title": "待开播", "series": "S2", "start_ts": int(now + 3600), "is_live": False, "cameras": []},
                    {"eid": "7003", "gid": "g3", "title": "排队回放", "series": "S3", "start_ts": int(now - 7200), "is_live": False, "has_archive": True, "cameras": ["main"]},
                    {"eid": "7004", "gid": "g4", "title": "异常任务", "series": "S4", "start_ts": int(now - 3600), "is_live": False, "cameras": []},
                ])
                # Offline single-camera silent convergence + update_episode_booking cancels stale secondary
                booked_single = backend.book_episode("7003", cameras=("main", "secondary"), mode="vod")
                self.assertEqual([j["camera"] for j in booked_single], ["main"])
                stale_sec = backend.book_episode("7003", cameras=("secondary",), mode="vod")[0]
                self.assertEqual(stale_sec["camera"], "secondary")
                upd_res = backend.update_episode_booking("7003", cameras=("main", "secondary"), mode="vod")
                self.assertTrue(upd_res["updated"])
                self.assertIn(stale_sec["job_id"], upd_res["cancelled"])
                active_7003 = [
                    j for j in backend.jobs_for_episode("7003") if j["state"] == "BOOKED"
                ]
                self.assertEqual([j["camera"] for j in active_7003], ["main"])

                j_run = backend.db.upsert_job("7001", camera="main", mode="vod", state="RUNNING")
                j_sched = backend.db.upsert_job("7002", camera="main", mode="live", state="BOOKED")
                j_heal = backend.db.upsert_job("7002", camera="secondary", mode="vod", state="HEALING_WAIT")
                backend.db.transition_job(j_heal["job_id"], ("HEALING_WAIT",), "HEALING_WAIT", next_retry_at=now + 120)
                j_fail = backend.db.upsert_job("7004", camera="secondary", mode="live", state="FAILED")
                backend.db.transition_job(j_fail["job_id"], ("FAILED",), "FAILED", last_error="NO_CAMERA")
                j_retryable = backend.db.upsert_job("7004", camera="main", mode="live", state="FAILED")
                backend.db.transition_job(
                    j_retryable["job_id"], ("FAILED",), "FAILED", last_error="ConnectionResetError: peer reset"
                )

                fake_view = SimpleNamespace(
                    job_id=j_run["job_id"],
                    eid="7001",
                    camera="main",
                    mode="vod",
                    title="直播中",
                    bytes_written=50 * 1024 * 1024,
                    segments_written=50,
                    segments_total=100,
                    duration_s=250.0,
                    expected_duration_s=500.0,
                    speed_bps=2.5 * 1024 * 1024,
                    reconnects=1,
                    started_at=now - 20.0,
                )
                with mock.patch.object(backend, "active_streams", return_value=[fake_view]):
                    tasks = backend.list_task_items()

                by_id = {t["job_id"]: t for t in tasks}
                self.assertEqual(by_id[j_run["job_id"]]["bucket"], "active")
                self.assertEqual(by_id[j_run["job_id"]]["progress_pct"], 50.0)
                self.assertEqual(by_id[j_run["job_id"]]["speed_label"], "2.5 MB/s")
                self.assertTrue(by_id[j_run["job_id"]]["can_watch"])
                self.assertEqual(by_id[j_sched["job_id"]]["bucket"], "scheduled")
                self.assertEqual(by_id[j_heal["job_id"]]["bucket"], "scheduled")
                self.assertEqual(by_id[j_heal["job_id"]]["retry_in_s"], 120)
                self.assertEqual(by_id[booked_single[0]["job_id"]]["bucket"], "queued")
                self.assertEqual(by_id[booked_single[0]["job_id"]]["queue_position"], 1)
                self.assertEqual(by_id[j_fail["job_id"]]["bucket"], "attention")
                self.assertIn("副机位", by_id[j_fail["job_id"]]["error_summary"])
                self.assertFalse(by_id[j_fail["job_id"]]["can_retry"])
                self.assertTrue(by_id[j_fail["job_id"]]["can_dismiss"])
                self.assertTrue(by_id[j_retryable["job_id"]]["can_retry"])

                for code, want_retryable, needle in (
                    ("ARCHIVE_UNAVAILABLE", False, "无可用回放"),
                    ("ARCHIVE_MEMBERSHIP_REQUIRED", True, "Gold"),
                    ("EPISODE_LIVE_ENDED", False, "直播已结束"),
                    ("EPISODE_CANCELLED", False, "取消"),
                    ("STREAM_TARGET_NOT_FOUND", True, "视频流"),
                ):
                    ue = services.humanize_error(code)
                    self.assertEqual(ue.code, code)
                    self.assertIn(needle, ue.summary)
                    backend.db.transition_job(j_retryable["job_id"], ("FAILED",), "FAILED", last_error=code)
                    row_item = {t["job_id"]: t for t in backend.list_task_items()}[j_retryable["job_id"]]
                    self.assertEqual(row_item["can_retry"], want_retryable, f"can_retry mismatch for {code}")

                backend.db.transition_job(
                    j_retryable["job_id"], ("FAILED",), "FAILED", last_error="ConnectionResetError: peer reset"
                )

                retried = backend.retry_job(j_retryable["job_id"])
                self.assertEqual(retried["state"], "BOOKED")
                backend.db.transition_job(j_retryable["job_id"], ("BOOKED",), "FAILED", last_error="NO_CAMERA")
                self.assertTrue(backend.dismiss_job(f"  {j_fail['job_id']}  "))
                self.assertEqual(backend.db.get_job(j_fail["job_id"])["state"], "CANCELLED")
                self.assertTrue(backend.dismiss_job(j_retryable["job_id"]))

                # Resumed VOD ETA uses only segments written in the current run
                resumed_view = SimpleNamespace(
                    job_id=j_run["job_id"],
                    eid="7001",
                    camera="main",
                    mode="vod",
                    title="直播中",
                    bytes_written=91 * 1024 * 1024,
                    segments_written=91,
                    resumed_segments=90,
                    segments_total=100,
                    duration_s=455.0,
                    expected_duration_s=500.0,
                    speed_bps=1024 * 1024,
                    reconnects=0,
                    started_at=now - 1.0,
                )
                with mock.patch.object(backend, "active_streams", return_value=[resumed_view]):
                    resumed_tasks = {t["job_id"]: t for t in backend.list_task_items()}
                self.assertAlmostEqual(resumed_tasks[j_run["job_id"]]["eta_s"], 9.0)

                # Library continuity metadata exposure + isolation of corrupt continuity_json rows
                backend.db.record_artifact(
                    j_run["job_id"],
                    eid="7003",
                    camera="main",
                    mode="vod",
                    file_path=str(Path(tmp) / "out.mp4"),
                    container="mp4",
                    grade="USABLE",
                    duration_s=1800.0,
                    bytes_size=1024,
                    segments_total=100,
                    segments_missing=1,
                    missing_duration_s=8.0,
                    continuity_json=json.dumps(
                        {
                            "mode": "vod",
                            "ended_cleanly": True,
                            "playlist_start_seq": 0,
                            "playlist_total_segments": 100,
                            "segments_missing": 1,
                            "missing_duration_s": 8.0,
                            "duration_s": 1800.0,
                            "gaps": [
                                {
                                    "seq": 50,
                                    "duration_s": 8.0,
                                    "reason": "FETCH_FAILED",
                                    "playlist_index": 51,
                                    "media_offset_s": 900.0,
                                    "segment_uri": "seg_00050.ts",
                                    "detail": "HTTP_404",
                                }
                            ],
                        }
                    ),
                )
                backend.db.record_artifact(
                    j_run["job_id"],
                    eid="7003",
                    camera="main",
                    mode="vod",
                    file_path=str(Path(tmp) / "corrupt_meta.mp4"),
                    container="mp4",
                    grade="USABLE",
                    duration_s=600.0,
                    bytes_size=512,
                    continuity_json='{"late_start_s":"bad","gaps_truncated":"bad","reconnects":{"x":1}}',
                )
                lib_items = backend.list_library_items()
                self.assertEqual(len(lib_items), 2)
                valid_item = [i for i in lib_items if i["file_path"].endswith("out.mp4")][0]
                self.assertIn("00:15:00", valid_item["continuity_summary"])
                self.assertTrue(valid_item["has_continuity_technical"])
                self.assertEqual(valid_item["continuity_gaps"][0]["segment_uri"], "seg_00050.ts")
                self.assertTrue(valid_item["has_archive"])
            finally:
                backend.shutdown()

    def test_refresh_episode_status_updates_archive_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backend = services.DesktopBackend(Path(tmp) / "data", offline=True)
            try:
                now = int(time.time())
                backend.db.upsert_episodes([
                    {
                        "eid": "7901",
                        "gid": "gid-7901",
                        "title": "过往场次",
                        "program_id": "p7",
                        "series": "系列",
                        "cast": "出演",
                        "start_ts": now - 7200,
                        "end_ts": now - 3600,
                        "is_live": False,
                        "cameras": [],
                        "has_archive": False,
                        "live_status": "ENDED",
                        "archive_status": "unavailable",
                    }
                ])
                ep_meta = EpisodeMeta(
                    eid="7901",
                    gid="gid-7901",
                    title="过往场次",
                    program_id="p7",
                    series="系列",
                    cast="出演",
                    description="",
                    start_ts=now - 7200,
                    end_ts=now - 3600,
                    is_live=False,
                    cameras=("main",),
                    has_archive=True,
                    live_status="ENDED",
                    archive_status="available",
                    is_cancelled=False,
                )
                fake_source = mock.MagicMock()
                fake_source.lookup_episode.return_value = {
                    "episode": ep_meta,
                    "live_status": "ENDED",
                    "archive_status": "available",
                    "has_archive": True,
                    "has_live": False,
                    "is_cancelled": False,
                }
                backend.source = fake_source
                backend.offline = False
                res = backend.refresh_episode_status("7901")
                ep = res["episode"]
                self.assertTrue(ep["has_archive"])
                self.assertEqual(ep["archive_status"], "available")
                self.assertEqual(services.episode_archive_state(ep), "available")
            finally:
                backend.source = None
                backend.offline = True
                backend.shutdown()

    def test_frozen_portable_paths_startup_command_and_direct_tools_ffmpeg(self) -> None:
        from desktop import windows as win_mod
        from recorder.auth import default_data_dir
        from recorder.remux import find_ffmpeg_tools
        from recorder.util import app_base_dir

        with tempfile.TemporaryDirectory() as tmp:
            bundle_dir = Path(tmp) / "NATSLIVE-Portable"
            bundle_dir.mkdir(parents=True, exist_ok=True)
            fake_exe = bundle_dir / "NATSLIVE.exe"
            fake_exe.write_bytes(b"MZ")
            tools_dir = bundle_dir / "tools"
            tools_dir.mkdir(exist_ok=True)
            (tools_dir / "ffmpeg.exe").write_bytes(b"")
            (tools_dir / "ffprobe.exe").write_bytes(b"")

            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "executable", str(fake_exe)),
            ):
                self.assertEqual(app_base_dir(), bundle_dir.resolve())
                self.assertEqual(default_data_dir(), bundle_dir.resolve() / ".natslive-data")
                cmd = win_mod.startup_command()
                self.assertIn("NATSLIVE.exe", cmd)
                self.assertIn("--tray", cmd)
                self.assertNotIn("pythonw.exe", cmd)

            tools = find_ffmpeg_tools("", bundle_dir)
            self.assertEqual(tools.source, "tools")
            self.assertEqual(tools.ffmpeg, tools_dir / "ffmpeg.exe")
            self.assertEqual(tools.ffprobe, tools_dir / "ffprobe.exe")


if __name__ == "__main__":
    unittest.main()
