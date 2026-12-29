"""Offline unit tests for the thin V2 operations CLI (`recorder/commands.py`)."""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from recorder.auth import AuthManager
from recorder.commands import main
from recorder.db import DB_FILENAME, SCHEMA_VERSION, AppDB
from recorder.orchestrator import JobRunOutcome

_FAKE_RT = "FAKE_REFRESH_TOKEN_SHOULD_NEVER_LEAK_1234567890"
_FAKE_KEY = "FAKE_API_KEY_SHOULD_NEVER_LEAK_ABCDEFGHIJ"


class _FakeSource:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeOrchestrator:
    def __init__(
        self,
        db: AppDB,
        source: _FakeSource,
        *,
        outcomes_by_cam: dict[str, JobRunOutcome] | None = None,
        add_error: Exception | None = None,
    ) -> None:
        self.db = db
        self.source = source
        self.outcomes_by_cam = outcomes_by_cam or {}
        self.add_error = add_error
        self.recovered = False
        self.shutdown_called = False
        self.add_calls: list[dict[str, object]] = []
        self.run_job_ids: list[str] = []
        self._jobs: dict[str, str] = {}

    def startup_recovery(self) -> dict[str, object]:
        self.recovered = True
        return {"recovered_jobs": 0, "to_healing": 0, "to_interrupted": 0, "cleaned_staging": []}

    def add_episode_by_ref(
        self,
        raw_ref: str,
        *,
        cameras: tuple[str, ...] = ("main",),
        mode: str = "auto",
        quality_override: str | None = None,
        max_runtime_override: int | None = None,
        enrich_public: bool = True,
    ) -> dict[str, object]:
        self.add_calls.append({
            "raw_ref": raw_ref,
            "cameras": tuple(cameras),
            "mode": mode,
            "quality_override": quality_override,
            "max_runtime_override": max_runtime_override,
            "enrich_public": enrich_public,
        })
        if self.add_error is not None:
            raise self.add_error
        jobs = []
        for idx, cam in enumerate(cameras, start=1):
            jid = f"job-{cam}-{idx}"
            self._jobs[jid] = cam
            jobs.append({"job_id": jid, "eid": "12345", "camera": cam})
        return {
            "episode": SimpleNamespace(eid="12345", title="测试节目"),
            "jobs": jobs,
            "mode": "vod" if mode == "auto" else mode,
        }

    def run_job(self, job_id: str) -> JobRunOutcome:
        self.run_job_ids.append(job_id)
        cam = self._jobs[job_id]
        if cam in self.outcomes_by_cam:
            return self.outcomes_by_cam[cam]
        return JobRunOutcome(
            job_id=job_id,
            eid="12345",
            camera=cam,
            mode="vod",
            final_state="DONE",
            grade="COMPLETE",
            file_path=Path(f"C:/recordings/test_{cam}.mp4"),
            artifact_id=f"art-{cam}",
            summary="完成",
        )

    def shutdown(self) -> None:
        self.shutdown_called = True
        self.source.close()


def _run_cli(
    argv: list[str],
    *,
    stdin_text: str | None = None,
    **kwargs,
) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    orig_stdin = None
    if stdin_text is not None:
        import sys

        orig_stdin = sys.stdin
        sys.stdin = io.StringIO(stdin_text)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(argv, **kwargs)
    finally:
        if orig_stdin is not None:
            import sys

            sys.stdin = orig_stdin
    return rc, out.getvalue(), err.getvalue()


class CommandsTests(unittest.TestCase):
    def test_doctor_text_json_readonly_bundle_and_no_secret_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            out_dir = root / "out"
            out_dir.mkdir(parents=True)
            mgr = AuthManager(data_dir)
            mgr.save(refresh_token=_FAKE_RT, api_key=_FAKE_KEY, verify=False, force=True)

            rc_txt, stdout_txt, stderr_txt = _run_cli(
                ["--data-dir", str(data_dir), "--output-dir", str(out_dir), "doctor"]
            )
            self.assertIn(rc_txt, (0, 1))
            self.assertIn("诊断结论:", stdout_txt)
            self.assertNotIn(_FAKE_RT, stdout_txt + stderr_txt)
            self.assertNotIn(_FAKE_KEY, stdout_txt + stderr_txt)

            rc_ro, stdout_ro, stderr_ro = _run_cli(
                [
                    "--data-dir", str(data_dir),
                    "--output-dir", str(out_dir),
                    "--json",
                    "doctor",
                    "--read-only",
                ]
            )
            payload = json.loads(stdout_ro)
            self.assertEqual(rc_ro, 0 if payload["ok"] else 1)
            self.assertEqual(len(payload["checks"]), 4)
            self.assertFalse(payload["technical"]["output_write_probed"])
            self.assertNotIn(_FAKE_RT, stdout_ro + stderr_ro)
            self.assertNotIn(_FAKE_KEY, stdout_ro + stderr_ro)

            rc_bundle, stdout_bundle, stderr_bundle = _run_cli(
                [
                    "--data-dir", str(data_dir),
                    "--output-dir", str(out_dir),
                    "doctor",
                    "--read-only",
                    "--bundle",
                ]
            )
            self.assertEqual(rc_bundle, rc_ro)
            self.assertIn("Natslive Recorder V2 诊断报告", stdout_bundle)
            self.assertNotIn(_FAKE_RT, stdout_bundle + stderr_bundle)
            self.assertNotIn(_FAKE_KEY, stdout_bundle + stderr_bundle)

    def test_status_text_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            db = AppDB(data_dir)
            db.upsert_episodes([{"eid": "99", "gid": "gid99", "title": "示例直播"}])
            job = db.upsert_job("99", camera="main", mode="vod", state="DONE")
            db.record_artifact(
                job["job_id"],
                eid="99",
                camera="main",
                mode="vod",
                file_path="C:/recs/demo.mp4",
                container="mp4",
                grade="COMPLETE",
                width=1920,
                height=1080,
                bytes_size=12345,
            )
            db.add_notice("warn", "测试提示", "请检查磁盘空间", job_id=job["job_id"])

            rc_txt, stdout_txt, _ = _run_cli(["--data-dir", str(data_dir), "status"])
            self.assertEqual(rc_txt, 0)
            self.assertIn("示例直播", stdout_txt)
            self.assertIn("COMPLETE", stdout_txt)
            self.assertIn("1920x1080", stdout_txt)
            self.assertIn("测试提示", stdout_txt)

            rc_json, stdout_json, _ = _run_cli(["--data-dir", str(data_dir), "--json", "status"])
            self.assertEqual(rc_json, 0)
            data = json.loads(stdout_json)
            self.assertTrue(data["ok"])
            self.assertEqual(len(data["jobs"]), 1)
            self.assertEqual(len(data["artifacts"]), 1)
            self.assertEqual(data["artifacts"][0]["quality"], "1920x1080")
            self.assertEqual(len(data["notices"]), 1)

    def test_auth_status_and_import_stdin_no_echo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            rc_missing, stdout_missing, _ = _run_cli(
                ["--data-dir", str(data_dir), "--json", "auth", "status"]
            )
            self.assertEqual(rc_missing, 1)
            self.assertFalse(json.loads(stdout_missing)["exists"])

            raw_json = json.dumps({"refresh_token": _FAKE_RT, "api_key": _FAKE_KEY})
            rc_imp, stdout_imp, stderr_imp = _run_cli(
                ["--data-dir", str(data_dir), "auth", "import", "--stdin", "--no-verify"],
                stdin_text=raw_json,
            )
            self.assertEqual(rc_imp, 0)
            self.assertTrue((data_dir / "auth.json").is_file())
            self.assertNotIn(_FAKE_RT, stdout_imp + stderr_imp)
            self.assertNotIn(_FAKE_KEY, stdout_imp + stderr_imp)

            rc_ok, stdout_ok, stderr_ok = _run_cli(
                ["--data-dir", str(data_dir), "--json", "auth", "status"]
            )
            self.assertEqual(rc_ok, 0)
            st = json.loads(stdout_ok)
            self.assertTrue(st["exists"])
            self.assertTrue(st["acl_protected"])
            self.assertNotIn(_FAKE_RT, stdout_ok + stderr_ok)
            self.assertNotIn(_FAKE_KEY, stdout_ok + stderr_ok)

    def test_migrate_v1_json_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "v2data"
            v1_root = root / "v1"
            (v1_root / "private_inputs").mkdir(parents=True)
            (v1_root / "state").mkdir(parents=True)
            (v1_root / "private_inputs" / "auth_state.json").write_text(
                json.dumps({"refresh_token": _FAKE_RT, "api_key": _FAKE_KEY}),
                encoding="utf-8",
            )
            (v1_root / "state" / "plan.json").write_text(
                json.dumps({"quality": "1080p", "download_threads": 6}),
                encoding="utf-8",
            )

            rc1, stdout1, stderr1 = _run_cli(
                ["--data-dir", str(data_dir), "--json", "migrate-v1", "--v1-root", str(v1_root)]
            )
            self.assertEqual(rc1, 0)
            first = json.loads(stdout1)
            self.assertTrue(first["ok"])
            self.assertTrue(first["auth_migrated"])
            self.assertFalse(first["skipped"])
            self.assertNotIn(_FAKE_RT, stdout1 + stderr1)
            self.assertNotIn(_FAKE_KEY, stdout1 + stderr1)

            rc2, stdout2, _ = _run_cli(
                ["--data-dir", str(data_dir), "--json", "migrate-v1", "--v1-root", str(v1_root)]
            )
            self.assertEqual(rc2, 0)
            second = json.loads(stdout2)
            self.assertTrue(second["ok"])
            self.assertTrue(second["skipped"])

    def test_record_single_both_fail_json_and_redacted_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            out_dir = Path(td) / "out"
            out_dir.mkdir(parents=True)
            created_orch: list[_FakeOrchestrator] = []
            created_src: list[_FakeSource] = []

            def make_src(_auth):
                src = _FakeSource()
                created_src.append(src)
                return src

            def make_orch_ok(db, src):
                orch = _FakeOrchestrator(db, src)
                created_orch.append(orch)
                return orch

            rc_single, stdout_single, _ = _run_cli(
                [
                    "--data-dir", str(data_dir),
                    "--output-dir", str(out_dir),
                    "--json",
                    "record",
                    "12345",
                    "--mode", "vod",
                    "--quality", "1080p",
                    "--container", "ts",
                    "--no-enrich",
                ],
                auth_factory=lambda d: AuthManager(d),
                source_factory=make_src,
                orchestrator_factory=make_orch_ok,
            )
            self.assertEqual(rc_single, 0)
            res_single = json.loads(stdout_single)
            self.assertTrue(res_single["ok"])
            self.assertEqual(len(res_single["jobs"]), 1)
            self.assertTrue(created_orch[-1].recovered)
            self.assertTrue(created_orch[-1].shutdown_called)
            self.assertEqual(created_orch[-1].add_calls[0]["cameras"], ("main",))
            self.assertFalse(created_orch[-1].add_calls[0]["enrich_public"])
            # Temporary container override must be restored.
            self.assertEqual(AppDB(data_dir).get_setting("container"), "mp4")

            def make_orch_both_fail(db, src):
                orch = _FakeOrchestrator(
                    db,
                    src,
                    outcomes_by_cam={
                        "secondary": JobRunOutcome(
                            job_id="job-secondary-2",
                            eid="12345",
                            camera="secondary",
                            mode="vod",
                            final_state="FAILED",
                            grade="FAILED",
                            error="https://cdn.example/secret.m3u8?token=SECRET1234567890",
                        )
                    },
                )
                created_orch.append(orch)
                return orch

            rc_both, stdout_both, _ = _run_cli(
                ["--data-dir", str(data_dir), "--json", "record", "12345", "--camera", "both"],
                auth_factory=lambda d: AuthManager(d),
                source_factory=make_src,
                orchestrator_factory=make_orch_both_fail,
            )
            self.assertEqual(rc_both, 1)
            res_both = json.loads(stdout_both)
            self.assertFalse(res_both["ok"])
            self.assertEqual(len(res_both["jobs"]), 2)
            self.assertNotIn("SECRET1234567890", stdout_both)
            self.assertEqual(created_orch[-1].add_calls[0]["cameras"], ("main", "secondary"))

            def make_orch_err(db, src):
                return _FakeOrchestrator(
                    db,
                    src,
                    add_error=RuntimeError(
                        "upstream failed https://api.natslive.jp/live?token=TOPSECRETTOKEN999"
                    ),
                )

            rc_err, stdout_err, stderr_err = _run_cli(
                ["--data-dir", str(data_dir), "--json", "record", "12345"],
                auth_factory=lambda d: AuthManager(d),
                source_factory=make_src,
                orchestrator_factory=make_orch_err,
            )
            self.assertEqual(rc_err, 1)
            err_payload = json.loads(stdout_err)
            self.assertFalse(err_payload["ok"])
            self.assertNotIn("TOPSECRETTOKEN999", stdout_err + stderr_err)
            self.assertIn("URL_REDACTED", err_payload["error"])

    def test_doctor_readonly_does_not_touch_non_wal_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            out_dir = root / "saved_out"
            out_dir.mkdir(parents=True)
            db_path = data_dir / DB_FILENAME
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value_json TEXT)")
                conn.execute(
                    "INSERT INTO settings (key, value_json) VALUES (?, ?)",
                    ("output_dir", json.dumps(str(out_dir))),
                )
                conn.commit()
            finally:
                conn.close()

            before_files = sorted(p.name for p in data_dir.iterdir())
            before_bytes = db_path.read_bytes()

            rc, stdout, _ = _run_cli(
                ["--data-dir", str(data_dir), "--json", "doctor", "--read-only"]
            )
            payload = json.loads(stdout)
            self.assertEqual(rc, 0 if payload["ok"] else 1)
            self.assertEqual(payload["technical"]["output_dir"], str(out_dir))
            self.assertFalse(payload["technical"]["output_write_probed"])

            after_files = sorted(p.name for p in data_dir.iterdir())
            after_bytes = db_path.read_bytes()
            self.assertEqual(after_files, before_files)
            self.assertEqual(after_bytes, before_bytes)
            self.assertFalse((data_dir / ".db.lock").exists())
            self.assertFalse((data_dir / f"{DB_FILENAME}-wal").exists())
            self.assertFalse((data_dir / f"{DB_FILENAME}-shm").exists())

    def test_record_both_runs_concurrently_without_db_settings_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            orig_out = root / "orig_out"
            override_out = root / "override_out"
            orig_out.mkdir(parents=True)
            override_out.mkdir(parents=True)

            db = AppDB(data_dir)
            db.set_settings({"output_dir": str(orig_out), "container": "mp4"})

            barrier = threading.Barrier(2, timeout=5.0)
            received_calls: list[dict[str, object]] = []
            calls_lock = threading.Lock()

            class _ConcurrentFakeOrchestrator(_FakeOrchestrator):
                def run_job(
                    self,
                    job_id: str,
                    *,
                    container_override: str | None = None,
                    output_dir_override: str | None = None,
                ) -> JobRunOutcome:
                    barrier.wait()
                    with calls_lock:
                        received_calls.append({
                            "job_id": job_id,
                            "container_override": container_override,
                            "output_dir_override": output_dir_override,
                        })
                    return super().run_job(job_id)

            rc, stdout, _ = _run_cli(
                [
                    "--data-dir", str(data_dir),
                    "--output-dir", str(override_out),
                    "--json",
                    "record",
                    "12345",
                    "--camera", "both",
                    "--container", "ts",
                ],
                auth_factory=lambda d: AuthManager(d),
                source_factory=lambda _a: _FakeSource(),
                orchestrator_factory=lambda d, s: _ConcurrentFakeOrchestrator(d, s),
            )
            self.assertEqual(rc, 0)
            payload = json.loads(stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual([j["camera"] for j in payload["jobs"]], ["main", "secondary"])
            self.assertEqual(len(received_calls), 2)
            for call in received_calls:
                self.assertEqual(call["container_override"], "ts")
                self.assertEqual(call["output_dir_override"], str(override_out))

            # Shared DB settings must never be mutated during record.
            self.assertEqual(db.get_setting("output_dir"), str(orig_out))
            self.assertEqual(db.get_setting("container"), "mp4")

    def test_corrupt_sqlite_returns_json_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            data_dir.mkdir(parents=True)
            (data_dir / DB_FILENAME).write_bytes(b"not a valid sqlite database file!!!")

            for argv in (
                ["--data-dir", str(data_dir), "--json", "status"],
                ["--data-dir", str(data_dir), "--json", "doctor", "--read-only"],
            ):
                rc, stdout, stderr = _run_cli(argv)
                self.assertEqual(rc, 1)
                self.assertEqual(stderr, "")
                payload = json.loads(stdout)
                self.assertFalse(payload["ok"])
                self.assertTrue(payload["error"])

            rc_txt, stdout_txt, stderr_txt = _run_cli(
                ["--data-dir", str(data_dir), "status"]
            )
            self.assertEqual(rc_txt, 1)
            self.assertEqual(stdout_txt, "")
            self.assertIn("错误:", stderr_txt)

    def test_doctor_readonly_does_not_create_wal_or_shm_on_wal_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            data_dir = root / "data"
            out_dir = root / "out"
            out_dir.mkdir(parents=True)
            db = AppDB(data_dir)
            db.set_settings({"output_dir": str(out_dir)})
            # Cleanly checkpoint & remove lock so only app.sqlite remains (still WAL mode).
            with db.connection() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            for sidecar in (".db.lock", f"{DB_FILENAME}-wal", f"{DB_FILENAME}-shm"):
                p = data_dir / sidecar
                if p.exists():
                    p.unlink()

            before_files = sorted(p.name for p in data_dir.iterdir())
            self.assertEqual(before_files, [DB_FILENAME])
            before_bytes = (data_dir / DB_FILENAME).read_bytes()

            rc, stdout, _ = _run_cli(
                ["--data-dir", str(data_dir), "--json", "doctor", "--read-only"]
            )
            self.assertIn(rc, (0, 1))
            payload = json.loads(stdout)
            self.assertEqual(payload["technical"]["output_dir"], str(out_dir.resolve()))
            self.assertEqual(payload["technical"]["db_version"], SCHEMA_VERSION)
            self.assertEqual(sorted(p.name for p in data_dir.iterdir()), before_files)
            self.assertEqual((data_dir / DB_FILENAME).read_bytes(), before_bytes)


if __name__ == "__main__":
    unittest.main()
