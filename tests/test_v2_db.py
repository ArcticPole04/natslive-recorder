"""Offline unit tests for recorder.db (M1 unified SQLite core)."""
from __future__ import annotations

import json
import math
import multiprocessing
import os
import sqlite3
import tempfile
import threading
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from recorder.db import AppDB, DEFAULT_SETTINGS, SCHEMA_VERSION, validate_setting
from recorder.naming import DEFAULT_UNCLASSIFIED_SERIES
from recorder.util import inspect_path_acl_broad_access


@dataclass
class _EpisodeObj:
    eid: str
    gid: str
    title: str
    program_id: str = ""
    series: str = ""
    cast: str = ""
    description: str = ""
    start_ts: int | None = None
    end_ts: int | None = None
    is_live: bool = False
    cameras: list[str] | None = None
    has_archive: bool = False


def _cold_init_worker(data_dir: str, start_event, result_queue) -> None:
    try:
        start_event.wait(timeout=10.0)
        db = AppDB(data_dir)
        with db.connection() as conn:
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
        result_queue.put(("ok", ver))
    except BaseException as exc:  # pragma: no cover - assertion fails in parent
        result_queue.put(("err", f"{type(exc).__name__}: {exc}"))


class AppDBTests(unittest.TestCase):
    def test_concurrent_cold_init_and_no_lock_on_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "db_data"
            barrier = threading.Barrier(8)
            errors: list[BaseException] = []
            dbs: list[AppDB] = []
            lock = threading.Lock()

            def worker() -> None:
                try:
                    barrier.wait()
                    db = AppDB(data_dir)
                    with lock:
                        dbs.append(db)
                except BaseException as exc:  # pragma: no cover - assertion fails below
                    with lock:
                        errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)

            self.assertEqual(errors, [])
            self.assertEqual(len(dbs), 8)
            self.assertTrue((data_dir / "app.sqlite").is_file())

            with dbs[0].connection() as conn:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
                tables = {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
            self.assertEqual(version, SCHEMA_VERSION)
            self.assertEqual(journal.lower(), "wal")
            self.assertTrue(
                {"settings", "programs", "episodes", "jobs", "artifacts", "notices"}.issubset(tables)
            )

            lock_file = data_dir / ".db.lock"
            if lock_file.exists():
                lock_file.unlink()
            reopened = AppDB(data_dir)
            self.assertEqual(reopened.get_all_settings(), DEFAULT_SETTINGS)
            self.assertFalse(lock_file.exists(), "reopening an intact DB must not recreate .db.lock")

    def test_settings_validation_and_atomic_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AppDB(Path(tmp) / "data")
            self.assertEqual(db.get_all_settings(), DEFAULT_SETTINGS)

            # Valid batch update
            updated = db.set_settings({
                "container": "TS",
                "quality": "1080p",
                "segment_threads": 6,
                "max_concurrent": 3,
                "max_runtime_s": 7200,
                "auto_vod_heal": False,
                "ui_theme": "dark",
                "follows": ["  101 ", "102", "101", ""],
            })
            self.assertEqual(updated["container"], "ts")
            self.assertEqual(updated["quality"], "1080p")
            self.assertEqual(updated["segment_threads"], 6)
            self.assertEqual(updated["follows"], ["101", "102"])

            # Invalid cases including bool-as-int
            bad_cases = [
                ("unknown_key", "x"),
                ("segment_threads", True),
                ("segment_threads", 0),
                ("segment_threads", 11),
                ("max_concurrent", False),
                ("max_concurrent", 9),
                ("max_runtime_s", 59),
                ("max_runtime_s", 86401),
                ("container", "mkv"),
                ("quality", "720"),
                ("quality", "0p"),
                ("ui_theme", "sepia"),
                ("auto_vod_heal", 1),
                ("follows", "101"),
                ("follows", ["101", 102]),
            ]
            for key, val in bad_cases:
                with self.subTest(key=key, val=val):
                    with self.assertRaises(ValueError):
                        validate_setting(key, val)

            # Mixed valid + invalid batch must roll back completely
            with self.assertRaises(ValueError):
                db.set_settings({
                    "quality": "720p",
                    "container": "mp4",
                    "segment_threads": True,
                })
            after = db.get_all_settings()
            self.assertEqual(after["quality"], "1080p")
            self.assertEqual(after["container"], "ts")
            self.assertEqual(after["segment_threads"], 6)

    def test_programs_stable_folder_collision_custom_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AppDB(Path(tmp) / "data")

            # Same program_id with title tweak must NOT drift folder_name
            f1 = db.resolve_series_folder(program_id="prog-1", series_name="烹饪节目", cast_name="厨师A")
            f1_again = db.resolve_series_folder(program_id="prog-1", series_name="烹饪节目 第二季", cast_name="厨师A")
            self.assertEqual(f1, "烹饪节目")
            self.assertEqual(f1_again, f1)
            prog1 = db.get_program("prog-1")
            self.assertEqual(prog1["canonical_name"], "烹饪节目 第二季")

            # Different program_id with same name resolves collision with _2
            f2 = db.resolve_series_folder(program_id="prog-2", series_name="烹饪节目", cast_name="厨师B")
            self.assertEqual(f2, "烹饪节目_2")

            # Custom folder override + case-insensitive collision rejection
            db.set_custom_program_folder("prog-1", "MyCooking")
            self.assertEqual(db.resolve_series_folder(program_id="prog-1", series_name="新名字"), "MyCooking")
            with self.assertRaises(ValueError):
                db.set_custom_program_folder("prog-2", "mycooking")
            with self.assertRaises(ValueError):
                db.set_custom_program_folder("prog-2", "烹饪节目_2" if False else "烹饪节目")

            # Clearing custom folder falls back to original folder_name
            db.set_custom_program_folder("prog-1", "")
            self.assertEqual(db.resolve_series_folder(program_id="prog-1"), "烹饪节目")

            # Missing series & cast falls back to DEFAULT_UNCLASSIFIED_SERIES
            self.assertEqual(db.resolve_series_folder(), DEFAULT_UNCLASSIFIED_SERIES)
            # Name-only synthetic key binding
            self.assertEqual(db.resolve_series_folder(series_name="夜间电台"), "夜间电台")
            self.assertEqual(db.resolve_series_folder(cast_name="嘉宾甲"), "嘉宾甲")

    def test_episodes_preserve_non_empty_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AppDB(Path(tmp) / "data")
            ep_full = _EpisodeObj(
                eid="1001",
                gid="g1",
                title="第一期",
                program_id="p1",
                series="料理教室",
                cast="张三",
                description="详细介绍",
                start_ts=1700000000,
                end_ts=1700003600,
                is_live=True,
                cameras=["main", "secondary"],
                has_archive=True,
            )
            self.assertEqual(db.upsert_episodes([ep_full]), 1)

            # Subsequent refresh with blank series/cast/program_id must NOT wipe existing metadata
            db.upsert_episodes([{
                "eid": "1001",
                "gid": "g1",
                "title": "",
                "program_id": "",
                "series": "",
                "cast_name": "",
                "description": "",
                "start_ts": None,
                "end_ts": None,
                "is_live": False,
                "cameras": [],
                "has_archive": False,
            }])
            got = db.get_episode("1001")
            self.assertIsNotNone(got)
            self.assertEqual(got["title"], "第一期")
            self.assertEqual(got["program_id"], "p1")
            self.assertEqual(got["series"], "料理教室")
            self.assertEqual(got["cast_name"], "张三")
            self.assertEqual(got["description"], "详细介绍")
            self.assertEqual(got["start_ts"], 1700000000)
            self.assertEqual(got["cameras"], ["main", "secondary"])
            self.assertTrue(got["has_archive"])
            self.assertFalse(got["is_live"])
            self.assertEqual(db.list_episodes(live_only=True), [])
            self.assertEqual(len(db.list_episodes()), 1)

    def test_jobs_dual_camera_unique_and_cas_transition(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AppDB(Path(tmp) / "data")
            j_main = db.upsert_job("2001", camera="main", mode="live", state="BOOKED", important=True)
            j_sub = db.upsert_job("2001", camera="secondary", mode="live", state="BOOKED")
            self.assertNotEqual(j_main["job_id"], j_sub["job_id"])
            self.assertEqual(len(db.list_jobs(eid="2001")), 2)

            # Upsert same (eid, camera) updates in place and keeps job_id
            j_main_2 = db.upsert_job("2001", camera="main", mode="live", state="BOOKED", quality_override="720p")
            self.assertEqual(j_main_2["job_id"], j_main["job_id"])
            self.assertEqual(j_main_2["quality_override"], "720p")
            self.assertEqual(db.get_job_by_target("2001", "main")["job_id"], j_main["job_id"])

            # Direct DB duplicate (eid, camera) violates UNIQUE constraint
            with self.assertRaises(sqlite3.IntegrityError):
                with db.connection() as conn:
                    conn.execute(
                        "INSERT INTO jobs(job_id, eid, camera, mode, state, created_at, updated_at) "
                        "VALUES('dup-id', '2001', 'main', 'live', 'BOOKED', 't', 't')"
                    )

            # CAS transition succeeds once, rejects stale transition
            self.assertTrue(
                db.transition_job(j_main["job_id"], ["BOOKED"], "RUNNING", retries=1, next_retry_at=123.5)
            )
            self.assertFalse(db.transition_job(j_main["job_id"], ["BOOKED"], "DONE"))
            cur = db.get_job(j_main["job_id"])
            self.assertEqual(cur["state"], "RUNNING")
            self.assertEqual(cur["retries"], 1)
            self.assertEqual(cur["next_retry_at"], 123.5)

            self.assertTrue(
                db.transition_job(
                    j_main["job_id"], ["RUNNING"], "HEALING_WAIT",
                    next_retry_at=None, last_error="net_drop",
                )
            )
            cur2 = db.get_job(j_main["job_id"])
            self.assertIsNone(cur2["next_retry_at"])
            self.assertEqual(cur2["last_error"], "net_drop")

    def test_artifacts_quality_metrics_and_superseded(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AppDB(Path(tmp) / "data")
            job = db.upsert_job("3001", camera="main", mode="live", state="DONE")
            a1 = db.record_artifact(
                job["job_id"],
                eid="3001",
                camera="main",
                mode="live",
                file_path="out/live.mp4",
                container="mp4",
                grade="USABLE",
                duration_s=120.0,
                bytes_size=1024,
                width=1280,
                height=720,
                fps=29.97,
                bitrate_bps=2500000,
                codec="h264",
                segments_total=60,
                segments_missing=2,
                missing_duration_s=4.0,
                late_start_s=1.5,
                reconnects=1,
                note="live capture",
            )
            a2 = db.record_artifact(
                job["job_id"],
                eid="3001",
                camera="main",
                mode="vod",
                file_path="out/vod.mp4",
                container="mp4",
                grade="COMPLETE",
                duration_s=124.0,
                bytes_size=2048,
                width=1920,
                height=1080,
                fps=30.0,
                bitrate_bps=4500000,
                codec="h264",
            )
            self.assertTrue(db.mark_superseded(a1, a2))

            all_arts = db.list_artifacts(job_id=job["job_id"])
            self.assertEqual(len(all_arts), 2)
            self.assertEqual(all_arts[0]["superseded_by"], a2)
            self.assertEqual(all_arts[1]["width"], 1920)
            self.assertEqual(all_arts[1]["height"], 1080)
            self.assertEqual(all_arts[1]["fps"], 30.0)
            self.assertEqual(all_arts[1]["bitrate_bps"], 4500000)

            active = db.list_artifacts(eid="3001", active_only=True)
            self.assertEqual([a["artifact_id"] for a in active], [a2])

            # Notices CRUD
            nid = db.add_notice("info", "Healed", "VOD replaced live", job_id=job["job_id"])
            self.assertGreater(nid, 0)
            self.assertEqual(len(db.list_notices(unread_only=True)), 1)
            self.assertEqual(db.mark_all_notices_read(), 1)
            self.assertEqual(db.list_notices(unread_only=True), [])

    def test_recover_crashed_jobs_and_staging_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AppDB(root / "data")
            j_heal = db.upsert_job("4001", camera="main", mode="live", state="RUNNING", auto_replay=True)
            j_int = db.upsert_job("4002", camera="main", mode="live", state="RUNNING", auto_replay=False)
            j_vod = db.upsert_job("4003", camera="main", mode="vod", state="RUNNING", auto_replay=True)
            j_booked = db.upsert_job("4004", camera="main", mode="live", state="BOOKED")
            j_pre_heal = db.upsert_job("4005", camera="main", mode="live", state="HEALING_WAIT")
            j_done = db.upsert_job("4006", camera="main", mode="live", state="DONE")

            # Reject invalid staging directory names
            wrong_dir = root / "output"
            wrong_dir.mkdir()
            ep_file = wrong_dir / "episode.mp4"
            ep_file.write_bytes(b"video")
            with self.assertRaisesRegex(ValueError, "INVALID_STAGING_DIR"):
                db.recover_crashed_jobs(wrong_dir)
            self.assertTrue(ep_file.exists())
            # DB must remain untouched when staging_dir validation fails
            self.assertEqual(db.get_job(j_heal["job_id"])["state"], "RUNNING")

            staging = root / ".natslive_staging"
            staging.mkdir()
            # Reject symlink staging_dir
            sym_staging_parent = root / "sym_parent"
            sym_staging_parent.mkdir()
            sym_staging = sym_staging_parent / ".natslive_staging"
            try:
                os.symlink(staging, sym_staging, target_is_directory=True)
            except OSError:
                sym_staging = None
            if sym_staging is not None:
                with self.assertRaisesRegex(ValueError, "INVALID_STAGING_DIR"):
                    db.recover_crashed_jobs(sym_staging)

            # Staging files
            orphan_hex = "a" * 32
            orphan_file = staging / f"{orphan_hex}.part.ts"
            orphan_file.write_bytes(b"stale")
            done_file = staging / f"{j_done['job_id']}.ts"
            done_file.write_bytes(b"done-temp")
            int_file = staging / f"{j_int['job_id']}.part"
            int_file.write_bytes(b"int-temp")
            heal_file = staging / f"{j_heal['job_id']}.part.ts"
            heal_file.write_bytes(b"keep-heal")
            pre_heal_file = staging / f"{j_pre_heal['job_id']}.tmp"
            pre_heal_file.write_bytes(b"keep-pre-heal")
            booked_file = staging / f"{j_booked['job_id']}.ts"
            booked_file.write_bytes(b"keep-booked")
            # Non-matching filenames must NEVER be deleted
            unrelated_mp4 = staging / "episode.mp4"
            unrelated_mp4.write_bytes(b"keep-user-mp4")
            unrelated_doc = staging / "user_notes.docx"
            unrelated_doc.write_bytes(b"keep-doc")
            non_hex = staging / "orphan.part.ts"
            non_hex.write_bytes(b"keep-non-hex")

            outside = root / "outside.ts"
            outside.write_bytes(b"keep")
            link = staging / f"{'b' * 32}.ts"
            link_created = False
            try:
                os.symlink(outside, link)
                link_created = True
            except OSError:
                pass

            res = db.recover_crashed_jobs(staging)
            self.assertEqual(res["recovered_jobs"], 3)
            self.assertEqual(res["to_healing"], 1)
            self.assertEqual(res["to_interrupted"], 2)
            self.assertIn(orphan_file.name, res["cleaned_staging"])
            self.assertIn(done_file.name, res["cleaned_staging"])
            self.assertIn(int_file.name, res["cleaned_staging"])
            self.assertFalse(orphan_file.exists())
            self.assertFalse(done_file.exists())
            self.assertFalse(int_file.exists())

            # Protected active job staging files & unrelated files remain
            self.assertTrue(heal_file.exists())
            self.assertTrue(pre_heal_file.exists())
            self.assertTrue(booked_file.exists())
            self.assertTrue(unrelated_mp4.exists())
            self.assertTrue(unrelated_doc.exists())
            self.assertTrue(non_hex.exists())
            self.assertTrue(outside.exists())
            if link_created:
                self.assertTrue(link.is_symlink())
                self.assertNotIn(link.name, res["cleaned_staging"])

            self.assertEqual(db.get_job(j_heal["job_id"])["state"], "HEALING_WAIT")
            self.assertEqual(db.get_job(j_heal["job_id"])["last_error"], "RECOVERED_AFTER_CRASH")
            self.assertEqual(db.get_job(j_int["job_id"])["state"], "INTERRUPTED")
            self.assertEqual(db.get_job(j_vod["job_id"])["state"], "INTERRUPTED")

    def test_migrate_from_v1_acl_non_destructive_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            v1_root = root / "v1"
            (v1_root / "private_inputs").mkdir(parents=True)
            (v1_root / "state").mkdir(parents=True)

            auth_payload = {"refresh_token": "tok_abc123", "api_key": "key_xyz789"}
            src_auth = v1_root / "private_inputs" / "auth_state.json"
            src_auth.write_text(json.dumps(auth_payload), encoding="utf-8")
            orig_auth_bytes = src_auth.read_bytes()

            plan_payload = {
                "follows": ["501", "502", "501"],
                "stay": True,
                "ui_theme": "light",
                "download_threads": 6,
                "max_concurrent": 999,  # invalid -> skipped safely
                "quality": "1080p",
                "max_runtime_s": True,  # bool-as-int -> skipped safely
            }
            src_plan = v1_root / "state" / "plan.json"
            src_plan.write_text(json.dumps(plan_payload), encoding="utf-8")
            orig_plan_bytes = src_plan.read_bytes()

            db = AppDB(root / "v2_data")
            with patch.dict(os.environ, {}, clear=False):
                summary = db.migrate_from_v1(v1_root)

            self.assertFalse(summary["skipped"])
            self.assertTrue(summary["auth_migrated"])
            self.assertIn("follows", summary["settings_migrated"])
            self.assertIn("stay_awake", summary["settings_migrated"])
            self.assertIn("ui_theme", summary["settings_migrated"])
            self.assertIn("segment_threads", summary["settings_migrated"])
            self.assertIn("quality", summary["settings_migrated"])
            self.assertNotIn("max_concurrent", summary["settings_migrated"])
            self.assertNotIn("max_runtime_s", summary["settings_migrated"])

            # Verify migrated auth.json & ACL hardening
            dst_auth = db.data_dir / "auth.json"
            self.assertTrue(dst_auth.is_file())
            self.assertEqual(json.loads(dst_auth.read_text(encoding="utf-8")), auth_payload)
            has_broad, broad = inspect_path_acl_broad_access(dst_auth)
            self.assertFalse(has_broad, f"migrated auth.json has broad ACL: {broad}")

            # Verify V1 source files are untouched
            self.assertEqual(src_auth.read_bytes(), orig_auth_bytes)
            self.assertEqual(src_plan.read_bytes(), orig_plan_bytes)

            # Verify migrated settings
            settings = db.get_all_settings()
            self.assertEqual(settings["follows"], ["501", "502"])
            self.assertTrue(settings["stay_awake"])
            self.assertEqual(settings["ui_theme"], "light")
            self.assertEqual(settings["segment_threads"], 6)
            self.assertEqual(settings["max_concurrent"], DEFAULT_SETTINGS["max_concurrent"])
            self.assertEqual(settings["max_runtime_s"], DEFAULT_SETTINGS["max_runtime_s"])
            self.assertTrue(settings["v1_migrated"])

            # Second call is idempotent no-op
            second = db.migrate_from_v1(v1_root)
            self.assertTrue(second["skipped"])

    def test_upsert_job_protects_active_and_resets_terminal_on_rebook(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AppDB(Path(tmp) / "data")
            job = db.upsert_job("6001", camera="main", mode="live", state="BOOKED")
            self.assertTrue(
                db.transition_job(job["job_id"], ["BOOKED"], "RUNNING", retries=2, last_error="prev")
            )
            with self.assertRaisesRegex(ValueError, "JOB_RUNNING"):
                db.upsert_job("6001", camera="main", mode="live", state="BOOKED")
            self.assertEqual(db.get_job(job["job_id"])["state"], "RUNNING")

            self.assertTrue(
                db.transition_job(job["job_id"], ["RUNNING"], "HEALING_WAIT", retries=3, next_retry_at=999.0)
            )
            with self.assertRaisesRegex(ValueError, "JOB_ACTIVE"):
                db.upsert_job("6001", camera="main", mode="live", state="BOOKED")
            self.assertEqual(db.get_job(job["job_id"])["state"], "HEALING_WAIT")

            self.assertTrue(
                db.transition_job(job["job_id"], ["HEALING_WAIT"], "FAILED", last_error="fatal")
            )
            rebooked = db.upsert_job("6001", camera="main", mode="live", state="BOOKED")
            self.assertEqual(rebooked["job_id"], job["job_id"])
            self.assertEqual(rebooked["state"], "BOOKED")
            self.assertEqual(rebooked["retries"], 0)
            self.assertIsNone(rebooked["next_retry_at"])
            self.assertEqual(rebooked["last_error"], "")

    def test_mark_superseded_consistency_and_cas(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AppDB(Path(tmp) / "data")
            j1 = db.upsert_job("7001", camera="main", mode="live", state="DONE")
            j2 = db.upsert_job("7002", camera="main", mode="live", state="DONE")
            a1 = db.record_artifact(
                j1["job_id"], eid="7001", camera="main", mode="live",
                file_path="out/a1.mp4", container="mp4", grade="USABLE",
            )
            a2 = db.record_artifact(
                j1["job_id"], eid="7001", camera="main", mode="vod",
                file_path="out/a2.mp4", container="mp4", grade="COMPLETE",
            )
            a3 = db.record_artifact(
                j1["job_id"], eid="7001", camera="main", mode="vod",
                file_path="out/a3.mp4", container="mp4", grade="COMPLETE",
            )
            other = db.record_artifact(
                j2["job_id"], eid="7002", camera="main", mode="vod",
                file_path="out/other.mp4", container="mp4", grade="COMPLETE",
            )

            self.assertFalse(db.mark_superseded(a1, a1))
            self.assertFalse(db.mark_superseded(a1, "missing"))
            self.assertFalse(db.mark_superseded("missing", a2))
            self.assertFalse(db.mark_superseded(a1, other))
            self.assertTrue(db.mark_superseded(a1, a2))
            # Second supersede on same old_artifact_id must fail CAS
            self.assertFalse(db.mark_superseded(a1, a3))
            rows = {r["artifact_id"]: r for r in db.list_artifacts(eid="7001")}
            self.assertEqual(rows[a1]["superseded_by"], a2)

    def test_program_adopts_placeholder_without_splitting(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AppDB(Path(tmp) / "data")
            f_name = db.resolve_series_folder(series_name="深夜料理")
            self.assertEqual(f_name, "深夜料理")
            db.set_custom_program_folder(f"name:{'深夜料理'.casefold()}", "LateKitchen")
            db.upsert_episodes([{
                "eid": "8001",
                "gid": "g1",
                "title": "ep1",
                "program_id": f"name:{'深夜料理'.casefold()}",
                "series": "深夜料理",
            }])

            # Upgrade to real program_id must adopt folder_name & custom_folder_name
            f_real = db.resolve_series_folder(program_id="real-p1", series_name="深夜料理", cast_name="主厨")
            self.assertEqual(f_real, "LateKitchen")
            prog = db.get_program("real-p1")
            self.assertIsNotNone(prog)
            self.assertEqual(prog["folder_name"], "深夜料理")
            self.assertEqual(prog["custom_folder_name"], "LateKitchen")
            self.assertIsNone(db.get_program(f"name:{'深夜料理'.casefold()}"))
            self.assertEqual(db.get_episode("8001")["program_id"], "real-p1")

            # Cast-only placeholder adoption when series is empty
            f_cast = db.resolve_series_folder(cast_name="嘉宾Z")
            self.assertEqual(f_cast, "嘉宾Z")
            f_cast_real = db.resolve_series_folder(program_id="real-p2", series_name="", cast_name="嘉宾Z")
            self.assertEqual(f_cast_real, "嘉宾Z")
            self.assertIsNone(db.get_program(f"cast:{'嘉宾Z'.casefold()}"))

    def test_migrate_from_v1_bom_corrupt_auth_and_size_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            v1_root = root / "v1"
            (v1_root / "private_inputs").mkdir(parents=True)
            (v1_root / "state").mkdir(parents=True)

            src_auth = v1_root / "private_inputs" / "auth_state.json"
            src_auth.write_text("{corrupt json", encoding="utf-8")
            src_plan = v1_root / "state" / "plan.json"
            src_plan.write_bytes(b"\xef\xbb\xbf" + json.dumps({"quality": "720p"}).encode("utf-8"))

            db = AppDB(root / "v2_data")
            res1 = db.migrate_from_v1(v1_root)
            self.assertFalse(res1["skipped"])
            self.assertFalse(res1["auth_migrated"])
            self.assertTrue(res1["auth_error"])
            self.assertFalse(db.get_setting("v1_migrated"))
            self.assertEqual(db.get_setting("quality"), "720p")

            # Fix auth_state.json with UTF-8 BOM and retry
            auth_payload = {"refresh_token": "tok_bom", "api_key": "key_bom"}
            src_auth.write_bytes(b"\xef\xbb\xbf" + json.dumps(auth_payload).encode("utf-8"))
            res2 = db.migrate_from_v1(v1_root)
            self.assertFalse(res2["skipped"])
            self.assertTrue(res2["auth_migrated"])
            self.assertFalse(res2["auth_error"])
            self.assertTrue(db.get_setting("v1_migrated"))

            # Oversized plan.json (>4MB) is ignored safely
            db2 = AppDB(root / "v2_data_big")
            big_root = root / "v1_big"
            (big_root / "state").mkdir(parents=True)
            (big_root / "state" / "plan.json").write_bytes(b" " * (4 * 1024 * 1024 + 10))
            res3 = db2.migrate_from_v1(big_root)
            self.assertFalse(res3["skipped"])
            self.assertEqual(res3["settings_migrated"], [])
            self.assertTrue(db2.get_setting("v1_migrated"))

    def test_relative_path_and_future_schema_version_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                rel_dir = Path("rel_data")
                db1 = AppDB(rel_dir)
                self.assertTrue(db1.data_dir.is_absolute())
                db1.set_settings({"quality": "720p"})
                db2 = AppDB(rel_dir)
                self.assertEqual(db2.get_setting("quality"), "720p")
            finally:
                os.chdir(old_cwd)

            future_dir = Path(tmp) / "future"
            future_dir.mkdir()
            future_db = future_dir / "app.sqlite"
            conn = sqlite3.connect(future_db)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 5}")
            conn.commit()
            conn.close()

            with self.assertRaisesRegex(RuntimeError, "UNSUPPORTED_DB_VERSION"):
                AppDB(future_dir)

            conn2 = sqlite3.connect(future_db)
            try:
                ver = conn2.execute("PRAGMA user_version").fetchone()[0]
            finally:
                conn2.close()
            self.assertEqual(ver, SCHEMA_VERSION + 5)

    def test_numeric_and_surrogate_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AppDB(Path(tmp) / "data")
            bad_ep_cases = [
                {"eid": "9001", "gid": "g", "title": "t", "start_ts": True},
                {"eid": "9001", "gid": "g", "title": "t", "start_ts": math.nan},
                {"eid": "9001", "gid": "g", "title": "t", "end_ts": math.inf},
                {"eid": "9001", "gid": "g", "title": "t", "start_ts": 2**63},
                {"eid": "9001", "gid": "g", "title": "t", "end_ts": -(2**63) - 1},
                {"eid": "9001", "gid": "g", "title": "t", "cameras": ["main", 123]},
                {"eid": "9001", "gid": "g", "title": "bad\ud800title"},
            ]
            for ep in bad_ep_cases:
                with self.subTest(ep=ep):
                    with self.assertRaises(ValueError):
                        db.upsert_episodes([ep])

            job = db.upsert_job("9002", camera="main", mode="live", state="BOOKED")
            for bad_kwargs in (
                {"retries": True},
                {"retries": 2**63},
                {"next_retry_at": True},
                {"next_retry_at": math.nan},
                {"next_retry_at": math.inf},
                {"last_error": "oops\ud800"},
            ):
                with self.subTest(bad_kwargs=bad_kwargs):
                    with self.assertRaises(ValueError):
                        db.transition_job(job["job_id"], ["BOOKED"], "RUNNING", **bad_kwargs)

            for bad_art in (
                {"duration_s": math.nan},
                {"fps": math.inf},
                {"bytes_size": True},
                {"bytes_size": 2**63},
                {"width": True},
                {"height": -1},
                {"bitrate_bps": 2**63},
                {"note": "bad\udfffnote"},
            ):
                with self.subTest(bad_art=bad_art):
                    with self.assertRaises(ValueError):
                        db.record_artifact(
                            job["job_id"],
                            eid="9002",
                            camera="main",
                            mode="live",
                            file_path="out/x.mp4",
                            container="mp4",
                            grade="COMPLETE",
                            **bad_art,
                        )

            with self.assertRaises(ValueError):
                db.set_settings({"output_dir": "C:\\bad\ud800path"})

    def test_multiprocess_concurrent_cold_init(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = str(Path(tmp) / "mp_db_data")
            ctx = multiprocessing.get_context("spawn")
            start_event = ctx.Event()
            result_queue = ctx.Queue()
            procs = [
                ctx.Process(target=_cold_init_worker, args=(data_dir, start_event, result_queue))
                for _ in range(5)
            ]
            for p in procs:
                p.start()
            start_event.set()
            results = [result_queue.get(timeout=20.0) for _ in procs]
            for p in procs:
                p.join(timeout=15.0)
                self.assertEqual(p.exitcode, 0)
            self.assertEqual(results, [("ok", SCHEMA_VERSION)] * 5)

    def test_multithreaded_wal_read_write_stress_no_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "stress_data"
            db = AppDB(data_dir)
            db.pin_connection()
            errors: list[BaseException] = []
            stop = threading.Event()
            err_lock = threading.Lock()

            def record_err(exc: BaseException) -> None:
                with err_lock:
                    errors.append(exc)

            def writer(worker_id: int) -> None:
                try:
                    for i in range(60):
                        ep_batch = [
                            {
                                "eid": f"{worker_id}_{i}_{j}",
                                "gid": f"g-{worker_id}-{i}-{j}",
                                "title": f"Ep {worker_id}-{i}-{j}",
                                "program_id": f"p-{worker_id}",
                                "series": f"Series {worker_id}",
                                "cast_name": "Host",
                            }
                            for j in range(3)
                        ]
                        db.upsert_schedule_batch(ep_batch)
                        db.add_notice("info", f"w{worker_id}-{i}", "ok")
                except BaseException as exc:
                    record_err(exc)

            def reader() -> None:
                try:
                    while not stop.is_set():
                        _ = db.list_episodes()
                        _ = db.list_jobs()
                        _ = db.list_notices(limit=20)
                except BaseException as exc:
                    record_err(exc)

            try:
                readers = [threading.Thread(target=reader) for _ in range(3)]
                writers = [threading.Thread(target=writer, args=(wid,)) for wid in range(2)]
                for t in readers + writers:
                    t.start()
                for t in writers:
                    t.join(timeout=20)
                stop.set()
                for t in readers:
                    t.join(timeout=10)
            finally:
                db.close()

            self.assertEqual(errors, [], f"unexpected SQLite errors: {errors!r}")
            self.assertEqual(len(db.list_episodes()), 2 * 60 * 3)

    def test_upsert_schedule_batch_atomicity_and_mark_notice_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AppDB(Path(tmp) / "data")
            # Invalid entry midway must roll back the entire batch atomically.
            with self.assertRaises(ValueError):
                db.upsert_schedule_batch([
                    {
                        "eid": "b1",
                        "gid": "g1",
                        "title": "Valid Ep",
                        "program_id": "bp1",
                        "series": "Batch Series",
                    },
                    {
                        "eid": "b2",
                        "gid": "g2",
                        "title": "Bad Surrogate \ud800",
                        "program_id": "bp2",
                        "series": "Should Roll Back",
                    },
                ])
            self.assertEqual(db.list_episodes(), [])
            self.assertIsNone(db.get_program("bp1"))

            count = db.upsert_schedule_batch([
                {
                    "eid": "b1",
                    "gid": "g1",
                    "title": "Valid Ep",
                    "program_id": "bp1",
                    "series": "Batch Series",
                    "cast_name": "Cast A",
                },
                {
                    "eid": "b2",
                    "gid": "g2",
                    "title": "Valid Ep 2",
                    "program_id": "bp1",
                    "series": "Batch Series",
                    "cast_name": "Cast A",
                },
            ])
            self.assertEqual(count, 2)
            self.assertEqual(len(db.list_episodes()), 2)
            self.assertIsNotNone(db.get_program("bp1"))

            n1 = db.add_notice("info", "N1", "B1")
            n2 = db.add_notice("info", "N2", "B2")
            self.assertTrue(db.mark_notice_read(n1))
            self.assertFalse(db.mark_notice_read(n1))
            self.assertFalse(db.mark_notice_read(999999))
            unread = db.list_notices(unread_only=True)
            self.assertEqual([n["id"] for n in unread], [n2])
            with self.assertRaises(ValueError):
                db.mark_notice_read(True)  # type: ignore[arg-type]

    def test_nested_connection_transactions_preserve_isolation_and_savepoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            for pinned in (False, True):
                data_dir = Path(tmp) / f"nested_{'pin' if pinned else 'unpin'}"
                db = AppDB(data_dir)
                if pinned:
                    db.pin_connection()
                try:
                    # 1. Outer read + inner write upgrades to transaction and rolls back if outer fails.
                    with self.assertRaisesRegex(RuntimeError, "outer fail"):
                        with db.connection(write=False):
                            with db.connection(write=True) as inner:
                                self.assertTrue(inner.in_transaction)
                                db.add_notice("info", "T1", "should rollback")
                            raise RuntimeError("outer fail")
                    self.assertEqual(db.list_notices(), [])

                    # 2. Outer write + inner write fails & caught by outer -> inner rolled back via savepoint, outer survives.
                    with db.connection(write=True):
                        db.add_notice("info", "OuterOk", "kept")
                        try:
                            with db.connection(write=True):
                                db.add_notice("info", "InnerFail", "rolled back")
                                raise ValueError("inner boom")
                        except ValueError:
                            pass
                    titles = [n["title"] for n in db.list_notices()]
                    self.assertEqual(titles, ["OuterOk"])
                finally:
                    db.close()

    def test_vod_segment_threads_setting_and_resumable_vod_staging_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AppDB(root / "data")
            try:
                self.assertEqual(db.get_setting("vod_segment_threads"), 16)
                updated = db.set_settings({"vod_segment_threads": 24})
                self.assertEqual(updated["vod_segment_threads"], 24)
                for bad in (0, 33, -1, True, "16"):
                    with self.assertRaises(ValueError):
                        db.set_settings({"vod_segment_threads": bad})

                j_vod_cancel = db.upsert_job("4101", camera="main", mode="vod", state="CANCELLED")
                j_vod_int = db.upsert_job("4102", camera="main", mode="vod", state="RUNNING")
                j_vod_done = db.upsert_job("4103", camera="main", mode="vod", state="DONE")
                j_live_cancel = db.upsert_job("4104", camera="main", mode="live", state="CANCELLED")

                staging = root / ".natslive_staging"
                staging.mkdir()
                cancel_ts = staging / f"{j_vod_cancel['job_id']}.ts"
                cancel_res = staging / f"{j_vod_cancel['job_id']}.resume.json"
                cancel_ts.write_bytes(b"vod-partial")
                cancel_res.write_text('{"version": 1}', encoding="utf-8")

                int_ts = staging / f"{j_vod_int['job_id']}.ts"
                int_res = staging / f"{j_vod_int['job_id']}.resume.json"
                int_ts.write_bytes(b"vod-int")
                int_res.write_text('{"version": 1}', encoding="utf-8")

                done_ts = staging / f"{j_vod_done['job_id']}.ts"
                done_res = staging / f"{j_vod_done['job_id']}.resume.json"
                done_ts.write_bytes(b"vod-done-stale")
                done_res.write_text('{"version": 1}', encoding="utf-8")

                live_ts = staging / f"{j_live_cancel['job_id']}.ts"
                live_res = staging / f"{j_live_cancel['job_id']}.resume.json"
                live_ts.write_bytes(b"live-stale")
                live_res.write_text('{"version": 1}', encoding="utf-8")

                res = db.recover_crashed_jobs(staging)
                # Resumable cancelled/interrupted VOD jobs with sidecar MUST stay protected
                self.assertTrue(cancel_ts.exists())
                self.assertTrue(cancel_res.exists())
                self.assertTrue(int_ts.exists())
                self.assertTrue(int_res.exists())
                # DONE VOD and CANCELLED live staging + resume sidecars MUST be cleaned
                self.assertFalse(done_ts.exists())
                self.assertFalse(done_res.exists())
                self.assertFalse(live_ts.exists())
                self.assertFalse(live_res.exists())
                self.assertIn(done_res.name, res["cleaned_staging"])
                self.assertIn(live_res.name, res["cleaned_staging"])
            finally:
                db.close()

    def test_proxy_settings_validation_and_cross_field_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = AppDB(Path(tmp) / "data")
            try:
                self.assertEqual(db.get_setting("proxy_mode"), "system")
                self.assertEqual(db.get_setting("proxy_url"), "")

                # Valid custom HTTP & HTTPS proxy (with and without auth / scheme)
                saved = db.set_settings({"proxy_mode": "custom", "proxy_url": "http://127.0.0.1:7890"})
                self.assertEqual(saved["proxy_mode"], "custom")
                self.assertEqual(saved["proxy_url"], "http://127.0.0.1:7890")

                saved2 = db.set_settings({"proxy_url": "https://user:p%40ss@proxy.example.com:8443"})
                self.assertEqual(saved2["proxy_url"], "https://user:p%40ss@proxy.example.com:8443")

                # Switching to none or system preserves valid proxy_url cleanly
                saved3 = db.set_settings({"proxy_mode": "none"})
                self.assertEqual(saved3["proxy_mode"], "none")

                # Clearing proxy_url while in none mode is allowed; switching back to custom with empty fails
                db.set_settings({"proxy_url": ""})
                with self.assertRaises(ValueError):
                    db.set_settings({"proxy_mode": "custom"})

                # Invalid proxy_mode and invalid proxy_url schemes/formats rejected
                for bad in (
                    {"proxy_mode": "socks5"},
                    {"proxy_mode": 123},
                    {"proxy_url": "socks5://127.0.0.1:1080"},
                    {"proxy_url": "http://127.0.0.1:99999"},
                    {"proxy_url": "http://127.0.0.1:7890/path"},
                    {"proxy_url": "http://:7890"},
                    {"proxy_url": "http://127.0.0.1:7890\nX-Inject: 1"},
                ):
                    with self.subTest(bad=bad):
                        with self.assertRaises(ValueError):
                            db.set_settings(bad)
            finally:
                db.close()

    def test_schema_v1_to_v2_in_place_migration_and_default_camera_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "v1_data"
            data_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "app.sqlite"
            # Seed a genuine v1 SQLite database lacking artifacts.continuity_json
            conn = sqlite3.connect(db_path)
            try:
                conn.executescript(
                    """
                    CREATE TABLE settings(key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
                    CREATE TABLE programs(program_id TEXT PRIMARY KEY, canonical_name TEXT NOT NULL, cast_name TEXT NOT NULL DEFAULT '', folder_name TEXT NOT NULL, custom_folder_name TEXT, updated_at TEXT NOT NULL);
                    CREATE INDEX idx_programs_folder ON programs(folder_name);
                    CREATE TABLE episodes(eid TEXT PRIMARY KEY, gid TEXT NOT NULL, title TEXT NOT NULL, program_id TEXT NOT NULL DEFAULT '', series TEXT NOT NULL DEFAULT '', cast_name TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', start_ts INTEGER, end_ts INTEGER, is_live INTEGER NOT NULL DEFAULT 0, cameras_json TEXT NOT NULL DEFAULT '[]', has_archive INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
                    CREATE TABLE jobs(job_id TEXT PRIMARY KEY, eid TEXT NOT NULL, camera TEXT NOT NULL DEFAULT 'main', mode TEXT NOT NULL DEFAULT 'live', state TEXT NOT NULL, important INTEGER NOT NULL DEFAULT 0, auto_replay INTEGER NOT NULL DEFAULT 1, quality_override TEXT, max_runtime_override INTEGER, retries INTEGER NOT NULL DEFAULT 0, next_retry_at REAL, last_error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(eid, camera));
                    CREATE INDEX idx_jobs_state ON jobs(state);
                    CREATE TABLE artifacts(artifact_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE, eid TEXT NOT NULL, camera TEXT NOT NULL, mode TEXT NOT NULL, file_path TEXT NOT NULL, container TEXT NOT NULL, grade TEXT NOT NULL, duration_s REAL, bytes INTEGER NOT NULL DEFAULT 0, width INTEGER, height INTEGER, fps REAL, bitrate_bps INTEGER, codec TEXT NOT NULL DEFAULT '', segments_total INTEGER NOT NULL DEFAULT 0, segments_missing INTEGER NOT NULL DEFAULT 0, missing_duration_s REAL NOT NULL DEFAULT 0.0, late_start_s REAL NOT NULL DEFAULT 0.0, reconnects INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', superseded_by TEXT, created_at TEXT NOT NULL);
                    CREATE INDEX idx_artifacts_job ON artifacts(job_id);
                    CREATE INDEX idx_artifacts_eid ON artifacts(eid);
                    CREATE TABLE notices(id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, level TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
                    INSERT INTO jobs VALUES('j1','101','main','live','DONE',0,1,NULL,NULL,0,NULL,'','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z');
                    INSERT INTO artifacts VALUES('a1','j1','101','main','live','/tmp/a.mp4','mp4','COMPLETE',60.0,1024,1920,1080,30.0,1000,'h264',10,0,0.0,0.0,0,'',NULL,'2026-01-01T00:00:00Z');
                    PRAGMA user_version=1;
                    """
                )
            finally:
                conn.close()

            db = AppDB(data_dir)
            try:
                with db.connection() as c:
                    ver = c.execute("PRAGMA user_version").fetchone()[0]
                    cols = {r[1] for r in c.execute("PRAGMA table_info(artifacts)")}
                self.assertEqual(ver, SCHEMA_VERSION)
                self.assertIn("continuity_json", cols)
                arts = db.list_artifacts(eid="101")
                self.assertEqual(len(arts), 1)
                self.assertEqual(arts[0]["artifact_id"], "a1")
                self.assertEqual(arts[0]["continuity_json"], "")

                # Persist new artifact with continuity_json
                art2 = db.record_artifact(
                    "j1",
                    eid="101",
                    camera="main",
                    mode="vod",
                    file_path="/tmp/b.mp4",
                    container="mp4",
                    grade="USABLE",
                    continuity_json='{"gaps":[{"seq":1}]}',
                )
                found2 = [a for a in db.list_artifacts(eid="101") if a["artifact_id"] == art2][0]
                self.assertEqual(found2["continuity_json"], '{"gaps":[{"seq":1}]}')

                # Default camera setting defaults to 'both' and strictly validates
                self.assertEqual(db.get_setting("default_camera"), "both")
                self.assertEqual(db.set_settings({"default_camera": "MAIN"})["default_camera"], "main")
                self.assertEqual(db.set_settings({"default_camera": "secondary"})["default_camera"], "secondary")
                with self.assertRaises(ValueError):
                    db.set_settings({"default_camera": "quad"})
            finally:
                db.close()

    def test_schema_v2_to_v3_migration_and_authoritative_archive_downgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "v2_data"
            data_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "app.sqlite"
            # Seed a genuine v2 SQLite database lacking live_status / archive_status / is_cancelled
            conn = sqlite3.connect(db_path)
            try:
                conn.executescript(
                    """
                    CREATE TABLE settings(key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
                    CREATE TABLE programs(program_id TEXT PRIMARY KEY, canonical_name TEXT NOT NULL, cast_name TEXT NOT NULL DEFAULT '', folder_name TEXT NOT NULL, custom_folder_name TEXT, updated_at TEXT NOT NULL);
                    CREATE INDEX idx_programs_folder ON programs(folder_name);
                    CREATE TABLE episodes(eid TEXT PRIMARY KEY, gid TEXT NOT NULL, title TEXT NOT NULL, program_id TEXT NOT NULL DEFAULT '', series TEXT NOT NULL DEFAULT '', cast_name TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', start_ts INTEGER, end_ts INTEGER, is_live INTEGER NOT NULL DEFAULT 0, cameras_json TEXT NOT NULL DEFAULT '[]', has_archive INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
                    CREATE TABLE jobs(job_id TEXT PRIMARY KEY, eid TEXT NOT NULL, camera TEXT NOT NULL DEFAULT 'main', mode TEXT NOT NULL DEFAULT 'live', state TEXT NOT NULL, important INTEGER NOT NULL DEFAULT 0, auto_replay INTEGER NOT NULL DEFAULT 1, quality_override TEXT, max_runtime_override INTEGER, retries INTEGER NOT NULL DEFAULT 0, next_retry_at REAL, last_error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(eid, camera));
                    CREATE INDEX idx_jobs_state ON jobs(state);
                    CREATE TABLE artifacts(artifact_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE, eid TEXT NOT NULL, camera TEXT NOT NULL, mode TEXT NOT NULL, file_path TEXT NOT NULL, container TEXT NOT NULL, grade TEXT NOT NULL, duration_s REAL, bytes INTEGER NOT NULL DEFAULT 0, width INTEGER, height INTEGER, fps REAL, bitrate_bps INTEGER, codec TEXT NOT NULL DEFAULT '', segments_total INTEGER NOT NULL DEFAULT 0, segments_missing INTEGER NOT NULL DEFAULT 0, missing_duration_s REAL NOT NULL DEFAULT 0.0, late_start_s REAL NOT NULL DEFAULT 0.0, reconnects INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', continuity_json TEXT NOT NULL DEFAULT '', superseded_by TEXT, created_at TEXT NOT NULL);
                    CREATE INDEX idx_artifacts_job ON artifacts(job_id);
                    CREATE INDEX idx_artifacts_eid ON artifacts(eid);
                    CREATE TABLE notices(id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, level TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
                    INSERT INTO episodes VALUES('201','gid-201','旧库带回放','p1','系列','演员','',1700000000,1700003600,0,'["main"]',1,'2026-01-01T00:00:00Z');
                    PRAGMA user_version=2;
                    """
                )
            finally:
                conn.close()

            db = AppDB(data_dir)
            try:
                with db.connection() as c:
                    ver = c.execute("PRAGMA user_version").fetchone()[0]
                    ep_cols = {r[1] for r in c.execute("PRAGMA table_info(episodes)")}
                self.assertEqual(ver, SCHEMA_VERSION)
                self.assertTrue({"live_status", "archive_status", "is_cancelled"}.issubset(ep_cols))
                ep0 = db.get_episode("201")
                self.assertIsNotNone(ep0)
                self.assertTrue(ep0["has_archive"])
                self.assertEqual(ep0["live_status"], "")
                self.assertEqual(ep0["archive_status"], "")
                self.assertFalse(ep0["is_cancelled"])

                # Partial upsert without authoritative archive_status keeps prior has_archive=1
                db.upsert_episodes([
                    {
                        "eid": "201",
                        "gid": "gid-201",
                        "title": "旧库带回放",
                        "has_archive": False,
                        "archive_status": "",
                    }
                ])
                ep1 = db.get_episode("201")
                self.assertTrue(ep1["has_archive"])

                # Authoritative archive_status="unavailable" downgrades stale has_archive=1 -> 0
                db.upsert_episodes([
                    {
                        "eid": "201",
                        "gid": "gid-201",
                        "title": "旧库带回放",
                        "live_status": "ENDED",
                        "archive_status": "unavailable",
                        "has_archive": False,
                        "is_cancelled": False,
                    }
                ])
                ep2 = db.get_episode("201")
                self.assertFalse(ep2["has_archive"])
                self.assertEqual(ep2["live_status"], "ENDED")
                self.assertEqual(ep2["archive_status"], "unavailable")

                # Batch upsert also supports authoritative downgrade and cancelled flag
                db.upsert_schedule_batch([
                    {
                        "eid": "201",
                        "gid": "gid-201",
                        "title": "已取消场次",
                        "live_status": "ENDED",
                        "archive_status": "gold_required",
                        "has_archive": False,
                        "is_cancelled": True,
                    }
                ])
                ep3 = db.get_episode("201")
                self.assertFalse(ep3["has_archive"])
                self.assertEqual(ep3["archive_status"], "gold_required")
                self.assertTrue(ep3["is_cancelled"])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
