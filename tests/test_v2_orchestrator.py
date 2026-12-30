"""Offline end-to-end tests for V2 JobOrchestrator & Live->VOD self-healing (M3)."""
from __future__ import annotations

import datetime
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from recorder.api import StreamTarget
from recorder.auth import CredentialError, CredentialErrorKind
from recorder.db import AppDB
from recorder.hls import HlsConfig, HlsResult, SegmentGap
from recorder.metadata import EpisodeMeta, PublicPageMeta, episode_gid
from recorder.orchestrator import HEAL_RETRY_DELAYS_S, JobOrchestrator, STAGING_DIR_NAME
from recorder.remux import DeliveryResult, FfmpegTools, MediaMetrics


def _date_prefix(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).astimezone().strftime("%Y-%m-%d")


class _FakeClock:
    def __init__(self, start: float = 1_750_000_000.0) -> None:
        self._now = start

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


class _FakeSource:
    def __init__(self) -> None:
        self.schedule_episodes: list[EpisodeMeta] = []
        self.schedule_meta: dict = {"on_air_count": 0, "scheduled_count": 0}
        self.public_meta: dict[str, PublicPageMeta] = {}
        self.live_cameras: dict[str, list[str]] = {}
        self.archive_cameras: dict[str, list[str]] = {}
        self.live_targets: dict[tuple[str, str], StreamTarget | Exception] = {}
        self.archive_targets: dict[tuple[str, str], object] = {}
        self.bounds: dict[str, tuple[str | None, str | None]] = {}
        self.lookup_results: dict[str, dict] = {}
        self.closed = False

    def fetch_schedule(self) -> tuple[list[EpisodeMeta], dict]:
        return list(self.schedule_episodes), dict(self.schedule_meta)

    def fetch_public_metadata(self, eid: str | int) -> PublicPageMeta:
        key = str(eid)
        if key not in self.public_meta:
            raise RuntimeError("PUBLIC_NOT_FOUND")
        return self.public_meta[key]

    def lookup_episode(self, raw_ref: str, *, enrich_public: bool = False) -> dict:
        return self.lookup_results[raw_ref]

    def list_live_cameras(self, eid: str | int) -> list[str]:
        return list(self.live_cameras.get(str(eid), ["main"]))

    def list_archive_cameras(self, eid: str | int) -> list[str]:
        val = self.archive_cameras.get(str(eid), ["main"])
        return list(val)

    def resolve_live(self, eid: str | int, camera: str = "main") -> StreamTarget:
        val = self.live_targets[(str(eid), camera)]
        if isinstance(val, Exception):
            raise val
        return val

    def resolve_archive(self, eid: str | int, camera: str = "main") -> StreamTarget:
        val = self.archive_targets[(str(eid), camera)]
        if isinstance(val, list):
            item = val.pop(0) if len(val) > 1 else val[0]
        else:
            item = val
        if isinstance(item, Exception):
            raise item
        return item

    def live_bounds(self, eid: str | int) -> tuple[str | None, str | None]:
        return self.bounds.get(str(eid), (None, None))

    def close(self) -> None:
        self.closed = True


def _make_metrics(
    *,
    width: int = 1920,
    height: int = 1080,
    fps: float = 30.0,
    duration_s: float = 3600.0,
    bitrate_bps: int = 6_000_000,
    bytes_size: int = 1024,
    codec: str = "h264",
) -> MediaMetrics:
    return MediaMetrics(
        has_video=True,
        has_audio=True,
        video_codec=codec,
        audio_codec="aac",
        width=width,
        height=height,
        fps=fps,
        duration_s=duration_s,
        bytes_size=bytes_size,
        bitrate_bps=bitrate_bps,
    )


def _make_deliver_fn(metrics_queue: list[MediaMetrics]):
    def _deliver(staging_path, target_path, *, container="mp4", tools=None, delete_staging=True):
        staging = Path(staging_path)
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = staging.read_bytes() if staging.is_file() else b"media"
        target.write_bytes(payload)
        if delete_staging and staging.is_file():
            staging.unlink(missing_ok=True)
        metrics = metrics_queue.pop(0) if len(metrics_queue) > 1 else metrics_queue[0]
        return DeliveryResult(
            ok=True,
            file_path=target,
            container=container,
            fallback_to_ts=False,
            metrics=metrics,
        )

    return _deliver


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.data_dir = self.root / "data"
        self.out_dir = self.root / "recordings"
        self.db = AppDB(self.data_dir)
        self.db.set_settings({"output_dir": str(self.out_dir)})
        self.source = _FakeSource()
        self.clock = _FakeClock()
        self.tools = FfmpegTools(ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe"), source="fake")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_orch(
        self,
        *,
        hls_runner,
        deliver_fn,
        recycle_fn=None,
        probe_fn=None,
        on_update=None,
    ) -> JobOrchestrator:
        return JobOrchestrator(
            self.db,
            self.source,
            repo_root=self.root,
            hls_runner=hls_runner,
            deliver_fn=deliver_fn,
            probe_fn=probe_fn if probe_fn is not None else (lambda path, ffprobe="ffprobe": _make_metrics()),
            recycle_fn=recycle_fn if recycle_fn is not None else (lambda p: Path(p).unlink()),
            ffmpeg_tools=self.tools,
            clock=self.clock,
            on_update=on_update,
        )

    def test_live_complete_full_chain_with_public_enrichment(self) -> None:
        start_ts = 1_750_000_000
        self.source.schedule_episodes = [
            EpisodeMeta(
                eid="1001",
                gid=episode_gid("1001"),
                title="春天的厨房",
                program_id="",
                series="",
                cast="",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            )
        ]
        self.source.schedule_meta = {"on_air_count": 1, "scheduled_count": 0}
        self.source.public_meta["1001"] = PublicPageMeta(
            program_id="501",
            series="NATSLIVE美食屋",
            cast="小明",
        )
        self.source.live_targets[("1001", "main")] = StreamTarget(
            url="https://cdn.example/live/1001.m3u8",
            mode="live",
            episode_id="1001",
            camera="main",
            title="春天的厨房",
        )

        def fake_hls(url, staging_path, cfg, **kwargs):
            p = Path(staging_path)
            p.write_bytes(b"ts-live-complete")
            return HlsResult(
                staging_path=p,
                mode=cfg.mode,
                ended_cleanly=True,
                cancelled=False,
                stop_reason="ENDLIST",
                bytes_written=16,
                duration_s=3600.0,
                expected_duration_s=3600.0,
                segments_written=10,
                segments_missing=0,
            )

        updates: list[dict] = []
        orch = self._make_orch(
            hls_runner=fake_hls,
            deliver_fn=_make_deliver_fn([_make_metrics()]),
            on_update=updates.append,
        )

        sync_res = orch.sync_schedule(enrich_public=True, max_enrich=4)
        self.assertEqual(sync_res["episodes"], 1)
        ep = self.db.get_episode("1001")
        self.assertIsNotNone(ep)
        self.assertEqual(ep["program_id"], "501")
        self.assertEqual(ep["series"], "NATSLIVE美食屋")

        jobs = orch.book_episode("1001", cameras=("main",), mode="live")
        outcome = orch.run_job(jobs[0]["job_id"])

        expected = self.out_dir / "NATSLIVE美食屋" / f"{_date_prefix(start_ts)}_春天的厨房.mp4"
        self.assertEqual(outcome.final_state, "DONE")
        self.assertEqual(outcome.grade, "COMPLETE")
        self.assertEqual(outcome.file_path, expected)
        self.assertTrue(expected.is_file())
        self.assertEqual(self.db.get_job(jobs[0]["job_id"])["state"], "DONE")
        notices = self.db.list_notices()
        self.assertTrue(any(n["level"] == "info" and "录制完成" in n["title"] for n in notices))
        self.assertTrue(any(u.get("event") == "finished" for u in updates))
        orch.shutdown()
        self.assertTrue(self.source.closed)

    def test_live_usable_heals_via_vod_with_backoff_and_recycle(self) -> None:
        start_ts = 1_750_010_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="2001",
                gid=episode_gid("2001"),
                title="缺失补全测试",
                program_id="502",
                series="测试系列",
                cast="小红",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            )
        ])
        self.source.live_targets[("2001", "main")] = StreamTarget(
            url="https://cdn.example/live/2001.m3u8",
            mode="live",
            episode_id="2001",
            camera="main",
        )
        self.source.archive_targets[("2001", "main")] = [
            RuntimeError("ARCHIVE_NOT_READY"),
            StreamTarget(
                url="https://cdn.example/vod/2001.m3u8",
                mode="vod",
                episode_id="2001",
                camera="main",
            ),
        ]

        hls_calls: list[str] = []

        def fake_hls(url, staging_path, cfg, **kwargs):
            hls_calls.append(cfg.mode)
            p = Path(staging_path)
            if cfg.mode == "live":
                p.write_bytes(b"live-usable-bytes")
                return HlsResult(
                    staging_path=p,
                    mode="live",
                    ended_cleanly=True,
                    cancelled=False,
                    stop_reason="ENDLIST",
                    bytes_written=17,
                    duration_s=3590.0,
                    expected_duration_s=3600.0,
                    segments_written=9,
                    segments_missing=1,
                    gaps=[SegmentGap(seq=5, duration_s=10.0, reason="FETCH_FAILED")],
                )
            p.write_bytes(b"vod-complete-bytes")
            return HlsResult(
                staging_path=p,
                mode="vod",
                ended_cleanly=True,
                cancelled=False,
                stop_reason="VOD_COMPLETE",
                bytes_written=18,
                duration_s=3600.0,
                expected_duration_s=3600.0,
                segments_written=10,
                segments_missing=0,
            )

        recycled: list[Path] = []

        def fake_recycle(path):
            p = Path(path)
            recycled.append(p)
            p.unlink()

        orch = self._make_orch(
            hls_runner=fake_hls,
            deliver_fn=_make_deliver_fn([
                _make_metrics(height=1080, bitrate_bps=6_000_000),
                _make_metrics(height=1080, bitrate_bps=5_900_000),
            ]),
            recycle_fn=fake_recycle,
        )

        job = orch.book_episode("2001", cameras=("main",), mode="live")[0]
        live_out = orch.run_job(job["job_id"])
        self.assertEqual(live_out.final_state, "HEALING_WAIT")
        self.assertEqual(live_out.grade, "USABLE")
        canonical = self.out_dir / "测试系列" / f"{_date_prefix(start_ts)}_缺失补全测试.mp4"
        self.assertEqual(live_out.file_path, canonical)
        self.assertTrue(canonical.is_file())
        self.assertEqual(canonical.read_bytes(), b"live-usable-bytes")

        # Retry #1: ARCHIVE_NOT_READY -> HEALING_WAIT with incremented retries
        vod_retry_1 = orch.run_job(job["job_id"])
        self.assertEqual(vod_retry_1.final_state, "HEALING_WAIT")
        self.assertEqual(vod_retry_1.error, "ARCHIVE_NOT_READY")
        job_mid = self.db.get_job(job["job_id"])
        self.assertEqual(job_mid["retries"], 1)
        self.assertAlmostEqual(job_mid["next_retry_at"], self.clock() + HEAL_RETRY_DELAYS_S[0])

        # Retry #2: VOD COMPLETE & same quality -> recycles old live, promotes VOD to canonical name
        vod_final = orch.run_job(job["job_id"])
        self.assertEqual(vod_final.final_state, "DONE")
        self.assertEqual(vod_final.grade, "COMPLETE")
        self.assertTrue(vod_final.superseded_live)
        self.assertFalse(vod_final.kept_both)
        self.assertEqual(recycled, [canonical])
        self.assertEqual(vod_final.file_path, canonical)
        self.assertEqual(canonical.read_bytes(), b"vod-complete-bytes")

        active_arts = self.db.list_artifacts(eid="2001", active_only=True)
        self.assertEqual(len(active_arts), 1)
        self.assertEqual(active_arts[0]["mode"], "vod")
        all_arts = self.db.list_artifacts(eid="2001", active_only=False)
        self.assertEqual(len(all_arts), 2)
        self.assertEqual(all_arts[0]["superseded_by"], active_arts[0]["artifact_id"])
        self.assertEqual(hls_calls, ["live", "vod"])

    def test_vod_quality_regression_keeps_both_without_recycle(self) -> None:
        start_ts = 1_750_020_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="3001",
                gid=episode_gid("3001"),
                title="画质下降保护",
                program_id="503",
                series="画质系列",
                cast="小刚",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            )
        ])
        self.source.live_targets[("3001", "main")] = StreamTarget(
            url="https://cdn.example/live/3001.m3u8", mode="live", episode_id="3001", camera="main"
        )
        self.source.archive_targets[("3001", "main")] = StreamTarget(
            url="https://cdn.example/vod/3001.m3u8", mode="vod", episode_id="3001", camera="main"
        )

        def fake_hls(url, staging_path, cfg, **kwargs):
            p = Path(staging_path)
            p.write_bytes(b"live-1080p" if cfg.mode == "live" else b"vod-720p")
            return HlsResult(
                staging_path=p,
                mode=cfg.mode,
                ended_cleanly=True,
                cancelled=False,
                stop_reason="ENDLIST" if cfg.mode == "live" else "VOD_COMPLETE",
                bytes_written=10,
                duration_s=3600.0,
                expected_duration_s=3600.0,
                segments_written=10,
                segments_missing=1 if cfg.mode == "live" else 0,
                gaps=[SegmentGap(seq=2, duration_s=4.0, reason="FETCH_FAILED")] if cfg.mode == "live" else [],
            )

        recycled: list[Path] = []
        orch = self._make_orch(
            hls_runner=fake_hls,
            deliver_fn=_make_deliver_fn([
                _make_metrics(width=1920, height=1080, bitrate_bps=6_000_000),
                _make_metrics(width=1280, height=720, bitrate_bps=2_200_000),
            ]),
            recycle_fn=lambda p: recycled.append(Path(p)),
        )

        job = orch.book_episode("3001", cameras=("main",), mode="live")[0]
        live_out = orch.run_job(job["job_id"])
        self.assertEqual(live_out.final_state, "HEALING_WAIT")

        vod_out = orch.run_job(job["job_id"])
        self.assertEqual(vod_out.final_state, "DONE")
        self.assertTrue(vod_out.quality_degraded)
        self.assertTrue(vod_out.kept_both)
        self.assertFalse(vod_out.superseded_live)
        self.assertEqual(recycled, [])
        self.assertTrue(live_out.file_path.is_file())
        self.assertTrue(vod_out.file_path.is_file())
        self.assertIn("回放完整版", vod_out.file_path.name)

        active_arts = self.db.list_artifacts(eid="3001", active_only=True)
        self.assertEqual(len(active_arts), 2)
        warn_notices = [n for n in self.db.list_notices() if n["level"] == "warn"]
        self.assertTrue(warn_notices)
        self.assertIn("1080p", warn_notices[0]["body"])
        self.assertIn("720p", warn_notices[0]["body"])

    def test_keep_live_after_vod_heal_setting_preserves_both(self) -> None:
        self.db.set_settings({"keep_live_after_vod_heal": True})
        start_ts = 1_750_030_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="4001",
                gid=episode_gid("4001"),
                title="双留设置测试",
                program_id="504",
                series="设置系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            )
        ])
        self.source.live_targets[("4001", "main")] = StreamTarget(
            url="https://cdn.example/live/4001.m3u8", mode="live", episode_id="4001", camera="main"
        )
        self.source.archive_targets[("4001", "main")] = StreamTarget(
            url="https://cdn.example/vod/4001.m3u8", mode="vod", episode_id="4001", camera="main"
        )

        def fake_hls(url, staging_path, cfg, **kwargs):
            p = Path(staging_path)
            p.write_bytes(cfg.mode.encode())
            return HlsResult(
                staging_path=p,
                mode=cfg.mode,
                ended_cleanly=True,
                cancelled=False,
                stop_reason="ENDLIST",
                bytes_written=4,
                duration_s=3600.0,
                expected_duration_s=3600.0,
                segments_written=10,
                segments_missing=1 if cfg.mode == "live" else 0,
            )

        recycled: list[Path] = []
        orch = self._make_orch(
            hls_runner=fake_hls,
            deliver_fn=_make_deliver_fn([_make_metrics()]),
            recycle_fn=lambda p: recycled.append(Path(p)),
        )
        job = orch.book_episode("4001", cameras=("main",), mode="live")[0]
        live_out = orch.run_job(job["job_id"])
        vod_out = orch.run_job(job["job_id"])

        self.assertEqual(vod_out.final_state, "DONE")
        self.assertTrue(vod_out.kept_both)
        self.assertFalse(vod_out.superseded_live)
        self.assertEqual(recycled, [])
        self.assertTrue(live_out.file_path.is_file())
        self.assertTrue(vod_out.file_path.is_file())
        self.assertEqual(len(self.db.list_artifacts(eid="4001", active_only=True)), 2)

    def test_locked_live_file_on_recycle_keeps_vod_safely(self) -> None:
        start_ts = 1_750_040_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="5001",
                gid=episode_gid("5001"),
                title="文件占用测试",
                program_id="505",
                series="占用系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            )
        ])
        self.source.live_targets[("5001", "main")] = StreamTarget(
            url="https://cdn.example/live/5001.m3u8", mode="live", episode_id="5001", camera="main"
        )
        self.source.archive_targets[("5001", "main")] = StreamTarget(
            url="https://cdn.example/vod/5001.m3u8", mode="vod", episode_id="5001", camera="main"
        )

        def fake_hls(url, staging_path, cfg, **kwargs):
            p = Path(staging_path)
            p.write_bytes(b"live-locked" if cfg.mode == "live" else b"vod-safe-copy")
            return HlsResult(
                staging_path=p,
                mode=cfg.mode,
                ended_cleanly=True,
                cancelled=False,
                stop_reason="ENDLIST",
                bytes_written=12,
                duration_s=3600.0,
                expected_duration_s=3600.0,
                segments_written=10,
                segments_missing=1 if cfg.mode == "live" else 0,
            )

        def failing_recycle(path):
            raise PermissionError("file is in use by another process")

        orch = self._make_orch(
            hls_runner=fake_hls,
            deliver_fn=_make_deliver_fn([_make_metrics()]),
            recycle_fn=failing_recycle,
        )
        job = orch.book_episode("5001", cameras=("main",), mode="live")[0]
        live_out = orch.run_job(job["job_id"])
        vod_out = orch.run_job(job["job_id"])

        self.assertEqual(vod_out.final_state, "DONE")
        self.assertTrue(vod_out.superseded_live)
        self.assertTrue(vod_out.kept_both)
        self.assertTrue(live_out.file_path.is_file())
        self.assertTrue(vod_out.file_path.is_file())
        self.assertIn("回放完整版", vod_out.file_path.name)
        self.assertEqual(vod_out.file_path.read_bytes(), b"vod-safe-copy")
        self.assertTrue(
            any(n["level"] == "warn" and "占用" in n["title"] for n in self.db.list_notices())
        )

    def test_dual_camera_concurrency_non_preemption_and_no_camera(self) -> None:
        start_ts = 1_750_050_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="6001",
                gid=episode_gid("6001"),
                title="双机位直播",
                program_id="506",
                series="双机位系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main", "sub"),
            ),
            EpisodeMeta(
                eid="6002",
                gid=episode_gid("6002"),
                title="单机位直播",
                program_id="506",
                series="双机位系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            ),
        ])
        self.source.live_cameras["6001"] = ["main", "sub"]
        self.source.live_cameras["6002"] = ["main"]
        self.source.live_targets[("6001", "main")] = StreamTarget(
            url="https://cdn.example/live/6001-main.m3u8", mode="live", episode_id="6001", camera="main"
        )
        self.source.live_targets[("6001", "sub")] = StreamTarget(
            url="https://cdn.example/live/6001-sub.m3u8", mode="live", episode_id="6001", camera="sub"
        )

        # Part A: max_concurrent=2 -> both cameras record independently
        self.db.set_settings({"max_concurrent": 2})

        def fast_hls(url, staging_path, cfg, **kwargs):
            p = Path(staging_path)
            p.write_bytes(url.encode())
            return HlsResult(
                staging_path=p,
                mode=cfg.mode,
                ended_cleanly=True,
                cancelled=False,
                stop_reason="ENDLIST",
                bytes_written=len(url),
                duration_s=100.0,
                expected_duration_s=100.0,
                segments_written=5,
                segments_missing=0,
            )

        orch = self._make_orch(hls_runner=fast_hls, deliver_fn=_make_deliver_fn([_make_metrics()]))
        booked = orch.book_episode("6001", cameras=("main", "secondary"), mode="live")
        self.assertEqual(len(booked), 2)
        dispatched = orch.tick(now=start_ts)
        self.assertEqual(len(dispatched), 2)
        deadline = threading.Event()
        for _ in range(100):
            states = [self.db.get_job(jid)["state"] for jid in dispatched]
            if all(s == "DONE" for s in states):
                break
            deadline.wait(0.02)
        orch.shutdown(wait=True, timeout_s=5.0)

        arts = self.db.list_artifacts(eid="6001", active_only=True)
        names = sorted(Path(a["file_path"]).name for a in arts)
        self.assertEqual(len(names), 2)
        self.assertTrue(any("主机位" in n for n in names))
        self.assertTrue(any("副机位" in n for n in names))

        # Part B: single-camera episode booking secondary fails cleanly with NO_CAMERA
        single_sec = orch.book_episode("6002", cameras=("secondary",), mode="live")[0]
        no_cam_out = orch.run_job(single_sec["job_id"])
        self.assertEqual(no_cam_out.final_state, "FAILED")
        self.assertEqual(no_cam_out.error, "NO_CAMERA")
        self.assertTrue(any("未提供副机位" in n["body"] for n in self.db.list_notices()))

        # Part C: max_concurrent=1 -> adding secondary does NOT disturb running main
        self.db.set_settings({"max_concurrent": 1})
        started_ev = threading.Event()
        release_ev = threading.Event()

        def blocking_hls(url, staging_path, cfg, cancel_event=None, **kwargs):
            started_ev.set()
            release_ev.wait(timeout=5.0)
            p = Path(staging_path)
            p.write_bytes(b"main-running")
            return HlsResult(
                staging_path=p,
                mode="live",
                ended_cleanly=True,
                cancelled=bool(cancel_event and cancel_event.is_set()),
                stop_reason="ENDLIST",
                bytes_written=12,
                duration_s=100.0,
                expected_duration_s=100.0,
                segments_written=5,
                segments_missing=0,
            )

        orch2 = self._make_orch(hls_runner=blocking_hls, deliver_fn=_make_deliver_fn([_make_metrics()]))
        main_job = orch2.book_episode("6001", cameras=("main",), mode="live")[0]
        self.assertEqual(orch2.tick(now=start_ts), [main_job["job_id"]])
        self.assertTrue(started_ev.wait(timeout=3.0))

        both = orch2.book_episode("6001", cameras=("main", "secondary"), mode="live")
        self.assertEqual(len(both), 2)
        self.assertEqual(self.db.get_job(main_job["job_id"])["state"], "RUNNING")
        # Slot is occupied by main -> tick dispatches nothing
        self.assertEqual(orch2.tick(now=start_ts), [])
        release_ev.set()
        orch2.shutdown(wait=True, timeout_s=5.0)

    def test_active_watch_streams_cancel_job_and_startup_recovery(self) -> None:
        start_ts = 1_750_060_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="7001",
                gid=episode_gid("7001"),
                title="实时监看与取消",
                program_id="507",
                series="监看系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            ),
            EpisodeMeta(
                eid="7002",
                gid=episode_gid("7002"),
                title="崩溃恢复任务",
                program_id="507",
                series="监看系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            ),
        ])
        self.source.live_targets[("7001", "main")] = StreamTarget(
            url="https://cdn.example/live/7001.m3u8", mode="live", episode_id="7001", camera="main"
        )

        # Startup recovery with crashed RUNNING job
        crashed = self.db.upsert_job("7002", camera="main", mode="live", state="RUNNING", auto_replay=True)
        staging = self.out_dir / STAGING_DIR_NAME
        staging.mkdir(parents=True, exist_ok=True)
        orphan_ts = staging / ("a" * 32 + ".ts")
        orphan_ts.write_bytes(b"stale")

        started_ev = threading.Event()
        cancelled_seen = threading.Event()

        def watchable_hls(url, staging_path, cfg, cancel_event=None, on_progress=None, **kwargs):
            if on_progress:
                on_progress({"bytes_written": 4096, "segments_written": 2, "duration_s": 8.0, "reconnects": 0})
            started_ev.set()
            assert cancel_event is not None
            while not cancel_event.is_set():
                cancel_event.wait(0.02)
            cancelled_seen.set()
            p = Path(staging_path)
            return HlsResult(
                staging_path=p,
                mode="live",
                ended_cleanly=False,
                cancelled=True,
                stop_reason="CANCELLED",
                bytes_written=0,
                duration_s=0.0,
                expected_duration_s=0.0,
                segments_written=0,
                segments_missing=0,
            )

        orch = self._make_orch(hls_runner=watchable_hls, deliver_fn=_make_deliver_fn([_make_metrics()]))
        rec = orch.startup_recovery()
        self.assertEqual(rec["to_healing"], 1)
        self.assertEqual(self.db.get_job(crashed["job_id"])["state"], "HEALING_WAIT")
        self.assertFalse(orphan_ts.exists())

        job = orch.book_episode("7001", cameras=("main",), mode="live")[0]
        orch.tick(now=start_ts)
        self.assertTrue(started_ev.wait(timeout=3.0))

        views = orch.active_watch_streams()
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0].job_id, job["job_id"])
        self.assertEqual(views[0].bytes_written, 4096)
        self.assertEqual(views[0].segments_written, 2)
        self.assertTrue(views[0].run_token)

        self.assertTrue(orch.cancel_job(job["job_id"]))
        self.assertTrue(cancelled_seen.wait(timeout=3.0))
        orch.shutdown(wait=True, timeout_s=5.0)
        self.assertEqual(self.db.get_job(job["job_id"])["state"], "CANCELLED")
        self.assertEqual(orch.active_watch_streams(), [])

    def test_auth_error_marks_failed_and_warns_user(self) -> None:
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="8001",
                gid=episode_gid("8001"),
                title="鉴权失效测试",
                program_id="508",
                series="鉴权系列",
                start_ts=1_750_070_000,
                end_ts=1_750_073_600,
                is_live=True,
                cameras=("main",),
            )
        ])
        self.source.live_targets[("8001", "main")] = CredentialError(
            CredentialErrorKind.NEEDS_REAUTH, "refresh token expired"
        )
        orch = self._make_orch(
            hls_runner=lambda *a, **kw: None,
            deliver_fn=_make_deliver_fn([_make_metrics()]),
        )
        job = orch.book_episode("8001", cameras=("main",), mode="live")[0]
        outcome = orch.run_job(job["job_id"])
        self.assertEqual(outcome.final_state, "FAILED")
        self.assertEqual(outcome.error, "AUTH_REQUIRED")
        self.assertTrue(any(n["level"] == "warn" and "重新登录" in n["title"] for n in self.db.list_notices()))

    def test_hls_runner_unexpected_exception_transitions_to_failed_via_tick(self) -> None:
        start_ts = 1_750_080_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9001",
                gid=episode_gid("9001"),
                title="未预期异常兜底",
                program_id="509",
                series="异常系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            )
        ])
        self.source.live_targets[("9001", "main")] = StreamTarget(
            url="https://cdn.example/live/9001.m3u8", mode="live", episode_id="9001", camera="main"
        )

        def exploding_hls(url, staging_path, cfg, **kwargs):
            Path(staging_path).write_bytes(b"")
            raise RuntimeError("boom unexpected failure")

        orch = self._make_orch(hls_runner=exploding_hls, deliver_fn=_make_deliver_fn([_make_metrics()]))
        job = orch.book_episode("9001", cameras=("main",), mode="live")[0]
        dispatched = orch.tick(now=start_ts)
        self.assertEqual(dispatched, [job["job_id"]])
        waiter = threading.Event()
        for _ in range(100):
            if self.db.get_job(job["job_id"])["state"] not in ("BOOKED", "RUNNING"):
                break
            waiter.wait(0.02)
        orch.shutdown(wait=True, timeout_s=5.0)

        after = self.db.get_job(job["job_id"])
        self.assertEqual(after["state"], "FAILED")
        self.assertIn("boom unexpected failure", after["last_error"])
        self.assertTrue(any(n["level"] == "error" for n in self.db.list_notices()))
        staging_leftover = self.out_dir / STAGING_DIR_NAME / f"{job['job_id']}.ts"
        self.assertFalse(staging_leftover.exists())

        # Can re-book cleanly after FAILED
        rebooked = orch.book_episode("9001", cameras=("main",), mode="live")
        self.assertEqual(len(rebooked), 1)
        self.assertEqual(rebooked[0]["state"], "BOOKED")

    def test_vod_heal_cancelled_with_partial_and_delivery_failure(self) -> None:
        for idx, deliver_ok in enumerate((True, False), start=1):
            eid = f"910{idx}"
            start_ts = 1_750_090_000 + idx * 100
            self.db.upsert_episodes([
                EpisodeMeta(
                    eid=eid,
                    gid=episode_gid(eid),
                    title=f"取消回放补全{idx}",
                    program_id="510",
                    series="取消系列",
                    start_ts=start_ts,
                    end_ts=start_ts + 3600,
                    is_live=True,
                    cameras=("main",),
                )
            ])
            self.source.live_targets[(eid, "main")] = StreamTarget(
                url=f"https://cdn.example/live/{eid}.m3u8", mode="live", episode_id=eid, camera="main"
            )
            self.source.archive_targets[(eid, "main")] = StreamTarget(
                url=f"https://cdn.example/vod/{eid}.m3u8", mode="vod", episode_id=eid, camera="main"
            )

            def fake_hls(url, staging_path, cfg, **kwargs):
                p = Path(staging_path)
                if cfg.mode == "live":
                    p.write_bytes(b"live-good-copy")
                    return HlsResult(
                        staging_path=p,
                        mode="live",
                        ended_cleanly=True,
                        cancelled=False,
                        stop_reason="ENDLIST",
                        bytes_written=14,
                        duration_s=3590.0,
                        expected_duration_s=3600.0,
                        segments_written=9,
                        segments_missing=1,
                        gaps=[SegmentGap(seq=3, duration_s=10.0, reason="FETCH_FAILED")],
                    )
                p.write_bytes(b"vod-cancelled-partial")
                return HlsResult(
                    staging_path=p,
                    mode="vod",
                    ended_cleanly=False,
                    cancelled=True,
                    stop_reason="CANCELLED",
                    bytes_written=21,
                    duration_s=120.0,
                    expected_duration_s=3600.0,
                    segments_written=2,
                    segments_missing=0,
                )

            def deliver_for_case(staging_path, target_path, *, container="mp4", tools=None, delete_staging=True, _ok=deliver_ok):
                staging = Path(staging_path)
                target = Path(target_path)
                if "回放完整版" in target.name and not _ok:
                    if delete_staging and staging.is_file():
                        staging.unlink(missing_ok=True)
                    return DeliveryResult(
                        ok=False,
                        file_path=None,
                        container=container,
                        fallback_to_ts=False,
                        metrics=_make_metrics(duration_s=0.0, bytes_size=0),
                        error="REMUX_FAILED",
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(staging.read_bytes() if staging.is_file() else b"media")
                if delete_staging and staging.is_file():
                    staging.unlink(missing_ok=True)
                return DeliveryResult(
                    ok=True,
                    file_path=target,
                    container=container,
                    fallback_to_ts=False,
                    metrics=_make_metrics(),
                )

            recycled: list[Path] = []
            orch = self._make_orch(
                hls_runner=fake_hls,
                deliver_fn=deliver_for_case,
                recycle_fn=lambda p, _rec=recycled: _rec.append(Path(p)),
            )
            job = orch.book_episode(eid, cameras=("main",), mode="live")[0]
            live_out = orch.run_job(job["job_id"])
            self.assertEqual(live_out.final_state, "HEALING_WAIT")

            vod_out = orch.run_job(job["job_id"])
            self.assertEqual(vod_out.final_state, "CANCELLED")
            self.assertFalse(vod_out.superseded_live)
            self.assertFalse(vod_out.kept_both)
            self.assertEqual(recycled, [])
            self.assertEqual(self.db.get_job(job["job_id"])["state"], "CANCELLED")
            self.assertTrue(live_out.file_path.is_file())
            self.assertEqual(live_out.file_path.read_bytes(), b"live-good-copy")
            # Active artifact must remain the live one
            active_arts = self.db.list_artifacts(eid=eid, active_only=True)
            self.assertEqual(len(active_arts), 1)
            self.assertEqual(active_arts[0]["mode"], "live")
            # No partial _回放完整版 left on disk
            partial_vod = list(live_out.file_path.parent.glob("*回放完整版*"))
            self.assertEqual(partial_vod, [])

    def test_vod_continuity_guard_and_single_field_probe_backfill(self) -> None:
        # Part A: Incomplete VOD (NO_ENDLIST / more gaps) must NOT replace better prior_live
        start_ts = 1_750_100_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9201",
                gid=episode_gid("9201"),
                title="连续性保护",
                program_id="511",
                series="连续性系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            )
        ])
        self.source.live_targets[("9201", "main")] = StreamTarget(
            url="https://cdn.example/live/9201.m3u8", mode="live", episode_id="9201", camera="main"
        )
        self.source.archive_targets[("9201", "main")] = StreamTarget(
            url="https://cdn.example/vod/9201.m3u8", mode="vod", episode_id="9201", camera="main"
        )

        def worse_vod_hls(url, staging_path, cfg, **kwargs):
            p = Path(staging_path)
            if cfg.mode == "live":
                p.write_bytes(b"live-1-gap")
                return HlsResult(
                    staging_path=p,
                    mode="live",
                    ended_cleanly=True,
                    cancelled=False,
                    stop_reason="ENDLIST",
                    bytes_written=10,
                    duration_s=3595.0,
                    expected_duration_s=3600.0,
                    segments_written=9,
                    segments_missing=1,
                    gaps=[SegmentGap(seq=2, duration_s=5.0, reason="FETCH_FAILED")],
                )
            p.write_bytes(b"vod-worse-gaps")
            return HlsResult(
                staging_path=p,
                mode="vod",
                ended_cleanly=False,
                cancelled=False,
                stop_reason="NO_ENDLIST",
                bytes_written=14,
                duration_s=3570.0,
                expected_duration_s=3600.0,
                segments_written=7,
                segments_missing=3,
                gaps=[SegmentGap(seq=2, duration_s=30.0, reason="FETCH_FAILED")],
            )

        recycled: list[Path] = []
        orch = self._make_orch(
            hls_runner=worse_vod_hls,
            deliver_fn=_make_deliver_fn([_make_metrics()]),
            recycle_fn=lambda p: recycled.append(Path(p)),
        )
        job = orch.book_episode("9201", cameras=("main",), mode="live")[0]
        live_out = orch.run_job(job["job_id"])
        self.assertEqual(live_out.final_state, "HEALING_WAIT")

        vod_out = orch.run_job(job["job_id"])
        self.assertEqual(vod_out.final_state, "DONE")
        self.assertFalse(vod_out.superseded_live)
        self.assertTrue(vod_out.kept_both)
        self.assertEqual(recycled, [])
        self.assertTrue(live_out.file_path.is_file())
        self.assertTrue(vod_out.file_path.is_file())
        self.assertTrue(
            any(n["level"] == "warn" and "不予覆盖" in n["body"] for n in self.db.list_notices())
        )
        self.assertEqual(len(self.db.list_artifacts(eid="9201", active_only=True)), 2)

        # Part B: prior_live missing only bitrate_bps triggers probe_fn backfill
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9202",
                gid=episode_gid("9202"),
                title="单项补测",
                program_id="511",
                series="连续性系列",
                start_ts=start_ts + 1000,
                end_ts=start_ts + 4600,
                is_live=False,
                cameras=("main",),
                has_archive=True,
            )
        ])
        self.source.archive_targets[("9202", "main")] = StreamTarget(
            url="https://cdn.example/vod/9202.m3u8", mode="vod", episode_id="9202", camera="main"
        )
        prior_file = self.out_dir / "连续性系列" / f"{_date_prefix(start_ts + 1000)}_单项补测.mp4"
        prior_file.parent.mkdir(parents=True, exist_ok=True)
        prior_file.write_bytes(b"live-partial-metrics")
        prior_job = self.db.upsert_job("9202", camera="main", mode="vod", state="HEALING_WAIT")
        self.db.record_artifact(
            prior_job["job_id"],
            eid="9202",
            camera="main",
            mode="live",
            file_path=str(prior_file),
            container="mp4",
            grade="USABLE",
            duration_s=3600.0,
            bytes_size=20,
            width=1920,
            height=1080,
            fps=30.0,
            bitrate_bps=None,
            codec="h264",
            segments_total=10,
            segments_missing=1,
            missing_duration_s=5.0,
        )
        probe_calls: list[Path] = []

        def fake_probe(path, ffprobe="ffprobe"):
            probe_calls.append(Path(path))
            return _make_metrics(width=1920, height=1080, fps=30.0, duration_s=3600.0, bitrate_bps=8_000_000)

        def good_vod_hls(url, staging_path, cfg, **kwargs):
            p = Path(staging_path)
            p.write_bytes(b"vod-low-bitrate")
            return HlsResult(
                staging_path=p,
                mode="vod",
                ended_cleanly=True,
                cancelled=False,
                stop_reason="VOD_COMPLETE",
                bytes_written=15,
                duration_s=3600.0,
                expected_duration_s=3600.0,
                segments_written=10,
                segments_missing=0,
            )

        orch2 = self._make_orch(
            hls_runner=good_vod_hls,
            deliver_fn=_make_deliver_fn([_make_metrics(width=1920, height=1080, fps=30.0, bitrate_bps=2_000_000)]),
            probe_fn=fake_probe,
        )
        out2 = orch2.run_job(prior_job["job_id"])
        self.assertEqual(probe_calls, [prior_file])
        self.assertTrue(out2.quality_degraded)
        self.assertTrue(out2.kept_both)
        self.assertFalse(out2.superseded_live)

    def test_run_job_per_run_overrides_do_not_mutate_db_settings(self) -> None:
        start_ts = 1_750_110_000
        self.db.set_settings({"container": "mp4", "output_dir": str(self.out_dir)})
        alt_out = self.root / "alt_recordings"
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9301",
                gid=episode_gid("9301"),
                title="单次覆盖测试",
                program_id="512",
                series="覆盖系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            )
        ])
        self.source.live_targets[("9301", "main")] = StreamTarget(
            url="https://cdn.example/live/9301.m3u8", mode="live", episode_id="9301", camera="main"
        )

        def fast_hls(url, staging_path, cfg, **kwargs):
            p = Path(staging_path)
            p.write_bytes(b"ts-override")
            return HlsResult(
                staging_path=p,
                mode=cfg.mode,
                ended_cleanly=True,
                cancelled=False,
                stop_reason="ENDLIST",
                bytes_written=11,
                duration_s=100.0,
                expected_duration_s=100.0,
                segments_written=5,
                segments_missing=0,
            )

        orch = self._make_orch(hls_runner=fast_hls, deliver_fn=_make_deliver_fn([_make_metrics()]))
        job = orch.book_episode("9301", cameras=("main",), mode="live")[0]
        outcome = orch.run_job(
            job["job_id"],
            container_override="ts",
            output_dir_override=alt_out,
        )
        self.assertEqual(outcome.final_state, "DONE")
        self.assertIsNotNone(outcome.file_path)
        self.assertEqual(outcome.file_path.suffix, ".ts")
        self.assertTrue(outcome.file_path.is_file())
        self.assertTrue(str(outcome.file_path).startswith(str(alt_out.resolve())))
        # Shared DB settings must remain untouched
        self.assertEqual(self.db.get_setting("container"), "mp4")
        self.assertEqual(self.db.get_setting("output_dir"), str(self.out_dir))

        with self.assertRaises(ValueError):
            orch.run_job(job["job_id"], container_override="mkv")

    def test_cancel_and_shutdown_during_resolve_startup_window(self) -> None:
        start_ts = 1_750_120_000
        for idx, action in enumerate(("cancel", "shutdown"), start=1):
            eid = f"940{idx}"
            self.db.upsert_episodes([
                EpisodeMeta(
                    eid=eid,
                    gid=episode_gid(eid),
                    title=f"启动窗口竞态{idx}",
                    program_id="513",
                    series="竞态系列",
                    start_ts=start_ts,
                    end_ts=start_ts + 3600,
                    is_live=True,
                    cameras=("main",),
                )
            ])
            entered_resolve = threading.Event()
            release_resolve = threading.Event()
            hls_called = threading.Event()

            class _BlockingSource(_FakeSource):
                def resolve_live(
                    self,
                    eid_arg: str | int,
                    camera: str = "main",
                    _entered=entered_resolve,
                    _release=release_resolve,
                ) -> StreamTarget:
                    _entered.set()
                    _release.wait(timeout=5.0)
                    return StreamTarget(
                        url=f"https://cdn.example/live/{eid_arg}.m3u8",
                        mode="live",
                        episode_id=str(eid_arg),
                        camera=camera,
                    )

            def should_not_run(*args, _called=hls_called, **kwargs):
                _called.set()
                raise AssertionError("hls_runner must not run after cancel/shutdown during startup window")

            src = _BlockingSource()
            orch = JobOrchestrator(
                self.db,
                src,
                repo_root=self.root,
                hls_runner=should_not_run,
                deliver_fn=_make_deliver_fn([_make_metrics()]),
                probe_fn=lambda path, ffprobe="ffprobe": _make_metrics(),
                recycle_fn=lambda p: Path(p).unlink(),
                ffmpeg_tools=self.tools,
                clock=self.clock,
            )
            job = orch.book_episode(eid, cameras=("main",), mode="live")[0]
            worker = threading.Thread(target=orch.run_job, args=(job["job_id"],), daemon=True)
            worker.start()
            self.assertTrue(entered_resolve.wait(timeout=3.0))

            if action == "cancel":
                self.assertTrue(orch.cancel_job(job["job_id"]))
            else:
                orch.shutdown(wait=False)

            release_resolve.set()
            worker.join(timeout=3.0)
            self.assertFalse(worker.is_alive())
            self.assertFalse(hls_called.is_set())
            self.assertEqual(self.db.get_job(job["job_id"])["state"], "CANCELLED")

    def test_recycle_file_not_found_promotes_vod_without_lock_warning(self) -> None:
        start_ts = 1_750_130_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9501",
                gid=episode_gid("9501"),
                title="回收竞态测试",
                program_id="514",
                series="竞态系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            )
        ])
        self.source.live_targets[("9501", "main")] = StreamTarget(
            url="https://cdn.example/live/9501.m3u8", mode="live", episode_id="9501", camera="main"
        )
        self.source.archive_targets[("9501", "main")] = StreamTarget(
            url="https://cdn.example/vod/9501.m3u8", mode="vod", episode_id="9501", camera="main"
        )

        def fake_hls(url, staging_path, cfg, **kwargs):
            p = Path(staging_path)
            p.write_bytes(b"live-old" if cfg.mode == "live" else b"vod-new-promoted")
            return HlsResult(
                staging_path=p,
                mode=cfg.mode,
                ended_cleanly=True,
                cancelled=False,
                stop_reason="ENDLIST",
                bytes_written=16,
                duration_s=3600.0,
                expected_duration_s=3600.0,
                segments_written=10,
                segments_missing=1 if cfg.mode == "live" else 0,
            )

        def toctou_recycle(path):
            Path(path).unlink(missing_ok=True)
            raise FileNotFoundError("already removed externally")

        orch = self._make_orch(
            hls_runner=fake_hls,
            deliver_fn=_make_deliver_fn([_make_metrics()]),
            recycle_fn=toctou_recycle,
        )
        job = orch.book_episode("9501", cameras=("main",), mode="live")[0]
        live_out = orch.run_job(job["job_id"])
        vod_out = orch.run_job(job["job_id"])

        self.assertEqual(vod_out.final_state, "DONE")
        self.assertTrue(vod_out.superseded_live)
        self.assertFalse(vod_out.kept_both)
        self.assertEqual(vod_out.file_path, live_out.file_path)
        self.assertEqual(vod_out.file_path.read_bytes(), b"vod-new-promoted")
        self.assertFalse(
            any("占用" in n["title"] for n in self.db.list_notices())
        )

    def test_cancel_during_started_callback_and_resolve_archive_error(self) -> None:
        start_ts = 1_750_150_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9601",
                gid=episode_gid("9601"),
                title="启动回调取消测试",
                program_id="515",
                series="取消测试系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            ),
            EpisodeMeta(
                eid="9602",
                gid=episode_gid("9602"),
                title="解析异常取消测试",
                program_id="515",
                series="取消测试系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=False,
                cameras=("main",),
            ),
        ])
        self.source.live_targets[("9601", "main")] = StreamTarget(
            url="https://cdn.example/live/9601.m3u8", mode="live", episode_id="9601", camera="main"
        )
        hls_calls: list[str] = []

        def spy_hls(url, staging_path, cfg, **kwargs):
            hls_calls.append(url)
            raise AssertionError("hls_runner must not start when cancelled")

        orch_ref: list[JobOrchestrator] = []

        def cancel_on_started(ev: dict) -> None:
            if ev.get("event") == "started" and orch_ref:
                orch_ref[0].cancel_job(ev["job_id"])

        orch1 = self._make_orch(
            hls_runner=spy_hls,
            deliver_fn=_make_deliver_fn([_make_metrics()]),
            on_update=cancel_on_started,
        )
        orch_ref.append(orch1)
        job1 = orch1.book_episode("9601", cameras=("main",), mode="live")[0]
        out1 = orch1.run_job(job1["job_id"])
        self.assertEqual(out1.final_state, "CANCELLED")
        self.assertEqual(self.db.get_job(job1["job_id"])["state"], "CANCELLED")
        self.assertEqual(hls_calls, [])

        # Case 2: cancel happens inside resolve_archive right before ARCHIVE_NOT_READY
        orig_resolve_archive = self.source.resolve_archive
        orch2_ref: list[JobOrchestrator] = []

        def cancelling_archive(eid, cam="main"):
            if str(eid) == "9602":
                orch2_ref[0].cancel_job(job2["job_id"])
                raise RuntimeError("ARCHIVE_NOT_READY")
            return orig_resolve_archive(eid, cam)

        self.source.resolve_archive = cancelling_archive
        orch2 = self._make_orch(
            hls_runner=spy_hls,
            deliver_fn=_make_deliver_fn([_make_metrics()]),
        )
        orch2_ref.append(orch2)
        job2 = orch2.book_episode("9602", cameras=("main",), mode="vod")[0]
        out2 = orch2.run_job(job2["job_id"])
        self.assertEqual(out2.final_state, "CANCELLED")
        self.assertEqual(self.db.get_job(job2["job_id"])["state"], "CANCELLED")
        self.assertEqual(hls_calls, [])

    def test_pre_running_thread_crash_transitions_booked_to_failed(self) -> None:
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9701",
                gid=episode_gid("9701"),
                title="启动期崩溃兜底测试",
                program_id="516",
                series="崩溃兜底系列",
                start_ts=1_750_160_000,
                end_ts=1_750_163_600,
                is_live=True,
                cameras=("main",),
            ),
        ])
        orch = self._make_orch(
            hls_runner=lambda *a, **kw: None,
            deliver_fn=_make_deliver_fn([_make_metrics()]),
        )
        job = orch.book_episode("9701", cameras=("main",), mode="live")[0]
        self.assertEqual(job["state"], "BOOKED")

        # Simulate crash inside run_job before the job transitions out of BOOKED.
        orch.run_job = lambda _jid: (_ for _ in ()).throw(RuntimeError("sqlite readonly before claim"))  # type: ignore[method-assign]
        orch._run_job_thread(job["job_id"])

        after = self.db.get_job(job["job_id"])
        self.assertIsNotNone(after)
        self.assertEqual(after["state"], "FAILED")
        self.assertIn("sqlite readonly before claim", after["last_error"])

    def test_vod_uses_high_concurrency_preserves_staging_on_cancel_and_resumes(self) -> None:
        self.db.set_settings({
            "segment_threads": 3,
            "vod_segment_threads": 24,
            "proxy_mode": "custom",
            "proxy_url": "http://127.0.0.1:7890",
        })
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9801",
                gid=episode_gid("9801"),
                title="VOD断点续传与高并发测试",
                program_id="520",
                series="续传测试系列",
                start_ts=1_750_170_000,
                end_ts=1_750_173_600,
                is_live=False,
                cameras=("main",),
                has_archive=True,
            ),
        ])
        self.source.archive_targets[("9801", "main")] = StreamTarget(
            url="https://cdn.example/vod/9801.m3u8", mode="vod", episode_id="9801", camera="main"
        )

        seen_cfgs: list[HlsConfig] = []
        seen_resume_paths: list[Path | None] = []
        deliver_calls: list[Path] = []
        attempt = [0]

        def fake_vod_hls(url, staging_path, cfg, **kwargs):
            attempt[0] += 1
            seen_cfgs.append(cfg)
            rp = kwargs.get("resume_state_path")
            seen_resume_paths.append(Path(rp) if rp is not None else None)
            sp = Path(staging_path)
            if attempt[0] == 1:
                sp.write_bytes(b"partial-vod-bytes")
                if rp is not None:
                    Path(rp).write_text('{"version": 1}', encoding="utf-8")
                return HlsResult(
                    staging_path=sp,
                    mode="vod",
                    ended_cleanly=False,
                    cancelled=True,
                    stop_reason="CANCELLED",
                    bytes_written=17,
                    duration_s=100.0,
                    expected_duration_s=100.0,
                    segments_written=5,
                    segments_missing=0,
                )
            # Run 2: staging + resume sidecar MUST still exist before HLS runs!
            self.assertTrue(sp.is_file())
            self.assertEqual(sp.read_bytes(), b"partial-vod-bytes")
            self.assertIsNotNone(rp)
            self.assertTrue(Path(rp).is_file())
            sp.write_bytes(b"partial-vod-bytes-plus-rest")
            return HlsResult(
                staging_path=sp,
                mode="vod",
                ended_cleanly=True,
                cancelled=False,
                stop_reason="VOD_COMPLETE",
                bytes_written=27,
                duration_s=3600.0,
                expected_duration_s=3600.0,
                segments_written=10,
                segments_missing=0,
                resumed=True,
                resumed_bytes=17,
                resumed_segments=5,
            )

        base_deliver = _make_deliver_fn([_make_metrics()])

        def spy_deliver(staging_path, target_path, **kwargs):
            deliver_calls.append(Path(staging_path))
            return base_deliver(staging_path, target_path, **kwargs)

        orch = self._make_orch(hls_runner=fake_vod_hls, deliver_fn=spy_deliver)
        job = orch.book_episode("9801", cameras=("main",), mode="vod")[0]

        # Run 1: cancelled VOD skips deliver_recording and preserves staging + resume checkpoint
        out1 = orch.run_job(job["job_id"])
        self.assertEqual(out1.final_state, "CANCELLED")
        self.assertEqual(deliver_calls, [])
        self.assertEqual(seen_cfgs[0].segment_threads, 24)
        self.assertGreaterEqual(seen_cfgs[0].max_buffer_bytes, 192 * 1024 * 1024)
        self.assertEqual(seen_cfgs[0].proxy_mode, "custom")
        self.assertEqual(seen_cfgs[0].proxy_url, "http://127.0.0.1:7890")
        staging_file = orch.staging_dir() / f"{job['job_id']}.ts"
        resume_file = orch.staging_dir() / f"{job['job_id']}.resume.json"
        self.assertTrue(staging_file.is_file())
        self.assertTrue(resume_file.is_file())
        self.assertEqual(seen_resume_paths[0], resume_file)
        notices = self.db.list_notices(limit=5)
        self.assertEqual(notices[0]["job_id"], job["job_id"])
        self.assertIn("断点续传缓存", notices[0]["body"])

        # Re-book same VOD job (reuses job_id) and run to completion -> cleans resume sidecar on DONE
        rebooked = orch.book_episode("9801", cameras=("main",), mode="vod")[0]
        self.assertEqual(rebooked["job_id"], job["job_id"])
        out2 = orch.run_job(rebooked["job_id"])
        self.assertEqual(out2.final_state, "DONE")
        self.assertEqual(len(deliver_calls), 1)
        self.assertFalse(resume_file.exists())

    def test_known_single_camera_silently_skips_secondary_while_unknown_reports_no_camera(self) -> None:
        start_ts = 1_750_200_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9901",
                gid=episode_gid("9901"),
                title="明确单机位直播",
                program_id="601",
                series="单机位系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            ),
            EpisodeMeta(
                eid="9902",
                gid=episode_gid("9902"),
                title="未开播未知机位",
                program_id="602",
                series="未知机位系列",
                start_ts=start_ts + 7200,
                end_ts=start_ts + 10800,
                is_live=False,
                cameras=(),
            ),
        ])
        self.source.live_cameras["9902"] = ["main"]
        orch = self._make_orch(
            hls_runner=lambda *a, **kw: HlsResult(
                staging_path=Path(a[1]),
                mode="live",
                ended_cleanly=True,
                cancelled=False,
                stop_reason="ENDLIST",
                bytes_written=10,
                duration_s=10.0,
                expected_duration_s=10.0,
                segments_written=1,
                segments_missing=0,
            ),
            deliver_fn=_make_deliver_fn([_make_metrics()]),
        )

        # 1. Known single-camera: dual request silently converges to main only, zero notices
        jobs_single = orch.book_episode("9901", cameras=("main", "secondary"), mode="live")
        self.assertEqual([j["camera"] for j in jobs_single], ["main"])
        self.assertEqual(self.db.list_jobs(eid="9901"), jobs_single)
        self.assertEqual(self.db.list_notices(), [])

        # 1b. Explicit secondary-only request is respected (not silently dropped)
        jobs_explicit_sec = orch.book_episode("9901", cameras=("secondary",), mode="live")
        self.assertEqual([j["camera"] for j in jobs_explicit_sec], ["secondary"])

        # 2. Unknown cameras at booking time: both jobs created; runtime NO_CAMERA fails & notifies
        jobs_unknown = orch.book_episode("9902", cameras=("main", "secondary"), mode="live")
        self.assertEqual({j["camera"] for j in jobs_unknown}, {"main", "secondary"})
        sec_job = [j for j in jobs_unknown if j["camera"] == "secondary"][0]
        outcome = orch.run_job(sec_job["job_id"])
        self.assertEqual(outcome.final_state, "FAILED")
        self.assertEqual(outcome.error, "NO_CAMERA")
        notices = self.db.list_notices()
        self.assertEqual(len(notices), 1)
        self.assertIn("副机位不可用", notices[0]["title"])
        self.assertIn("本场未提供副机位", notices[0]["body"])

        # 3. retry_job & dismiss_job lifecycle transitions
        retried = orch.retry_job(sec_job["job_id"])
        self.assertEqual(retried["state"], "BOOKED")
        self.assertEqual(retried["last_error"], "")
        self.assertEqual(retried["retries"], 0)
        # Re-fail then dismiss -> CANCELLED
        orch.run_job(sec_job["job_id"])
        self.assertTrue(orch.dismiss_job(sec_job["job_id"]))
        self.assertEqual(self.db.get_job(sec_job["job_id"])["state"], "CANCELLED")
        self.assertFalse(orch.dismiss_job(sec_job["job_id"]))

    def test_continuity_json_persisted_and_active_telemetry_populated(self) -> None:
        start_ts = 1_750_210_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9903",
                gid=episode_gid("9903"),
                title="遥测与连续性落库",
                program_id="603",
                series="遥测系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=False,
                cameras=("main",),
                has_archive=True,
            ),
        ])
        self.source.archive_targets[("9903", "main")] = StreamTarget(
            url="https://cdn.example/vod/9903.m3u8", mode="vod", episode_id="9903", camera="main"
        )
        observed_views: list = []

        def fake_hls(url, staging_path, cfg, **kwargs):
            on_progress = kwargs.get("on_progress")
            p = Path(staging_path)
            p.write_bytes(b"vod-telemetry")
            if on_progress:
                on_progress({"bytes_written": 1_000_000, "segments_written": 5, "segments_total": 10, "duration_s": 25.0, "expected_duration_s": 50.0})
                time.sleep(0.08)
                on_progress({"bytes_written": 2_000_000, "segments_written": 10, "segments_total": 10, "duration_s": 50.0, "expected_duration_s": 50.0})
                observed_views.extend(orch.active_watch_streams())
            return HlsResult(
                staging_path=p,
                mode="vod",
                ended_cleanly=True,
                cancelled=False,
                stop_reason="VOD_COMPLETE",
                bytes_written=2_000_000,
                duration_s=45.0,
                expected_duration_s=50.0,
                segments_written=9,
                segments_missing=1,
                playlist_start_seq=0,
                playlist_total_segments=10,
                gaps=[
                    SegmentGap(
                        seq=4,
                        duration_s=5.0,
                        reason="FETCH_FAILED",
                        playlist_index=5,
                        media_offset_s=20.0,
                        segment_uri="seg_4.ts",
                        detail="HTTP_404",
                    )
                ],
            )

        orch = self._make_orch(hls_runner=fake_hls, deliver_fn=_make_deliver_fn([_make_metrics()]))
        job = orch.book_episode("9903", cameras=("main",), mode="vod")[0]
        out = orch.run_job(job["job_id"])
        self.assertEqual(out.final_state, "DONE")
        self.assertEqual(out.grade, "USABLE")
        self.assertTrue(observed_views)
        self.assertEqual(observed_views[-1].segments_total, 10)
        self.assertAlmostEqual(observed_views[-1].expected_duration_s, 50.0)
        self.assertGreater(observed_views[-1].speed_bps, 0.0)

        arts = self.db.list_artifacts(eid="9903", active_only=True)
        self.assertEqual(len(arts), 1)
        payload = json.loads(arts[0]["continuity_json"])
        self.assertEqual(payload["playlist_total_segments"], 10)
        self.assertEqual(payload["gaps"][0]["segment_uri"], "seg_4.ts")
        self.assertEqual(payload["gaps"][0]["playlist_index"], 5)

    def test_truncated_vod_never_supersedes_longer_live_and_speed_decays_on_stall(self) -> None:
        from collections import deque
        from recorder.orchestrator import _compute_live_speed_bps

        # 1. Speed window decays to 0 after stall (> 5s without updates)
        samples: deque[tuple[float, int]] = deque([(10.0, 1_000_000), (12.0, 3_000_000)])
        self.assertAlmostEqual(_compute_live_speed_bps(samples, 13.0), 1_000_000.0)
        self.assertEqual(_compute_live_speed_bps(samples, 18.0), 0.0)

        # 2. Truncated VOD (1799s + 1s gap, ENDLIST cleanly) must NOT replace 3595s live (5s gap)
        start_ts = 1_750_220_000
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9904",
                gid=episode_gid("9904"),
                title="截断回放保护",
                program_id="604",
                series="截断保护系列",
                start_ts=start_ts,
                end_ts=start_ts + 3600,
                is_live=True,
                cameras=("main",),
            ),
        ])
        self.source.live_targets[("9904", "main")] = StreamTarget(
            url="https://cdn.example/live/9904.m3u8", mode="live", episode_id="9904", camera="main"
        )
        self.source.archive_targets[("9904", "main")] = StreamTarget(
            url="https://cdn.example/vod/9904.m3u8", mode="vod", episode_id="9904", camera="main"
        )

        def truncated_vod_hls(url, staging_path, cfg, **kwargs):
            p = Path(staging_path)
            if cfg.mode == "live":
                p.write_bytes(b"live-3595s")
                return HlsResult(
                    staging_path=p,
                    mode="live",
                    ended_cleanly=True,
                    cancelled=False,
                    stop_reason="ENDLIST",
                    bytes_written=10,
                    duration_s=3595.0,
                    expected_duration_s=3600.0,
                    segments_written=719,
                    segments_missing=1,
                    gaps=[SegmentGap(seq=10, duration_s=5.0, reason="FETCH_FAILED")],
                )
            p.write_bytes(b"vod-1799s")
            return HlsResult(
                staging_path=p,
                mode="vod",
                ended_cleanly=True,
                cancelled=False,
                stop_reason="VOD_COMPLETE",
                bytes_written=9,
                duration_s=1799.0,
                expected_duration_s=1800.0,
                segments_written=359,
                segments_missing=1,
                gaps=[SegmentGap(seq=5, duration_s=1.0, reason="FETCH_FAILED")],
            )

        recycled: list[Path] = []
        orch = self._make_orch(
            hls_runner=truncated_vod_hls,
            deliver_fn=_make_deliver_fn([
                _make_metrics(duration_s=3595.0),
                _make_metrics(duration_s=1799.0),
            ]),
            recycle_fn=lambda p: recycled.append(Path(p)),
        )
        job = orch.book_episode("9904", cameras=("main",), mode="live")[0]
        live_out = orch.run_job(job["job_id"])
        self.assertEqual(live_out.final_state, "HEALING_WAIT")
        vod_out = orch.run_job(job["job_id"])
        self.assertEqual(vod_out.final_state, "DONE")
        self.assertFalse(vod_out.superseded_live)
        self.assertTrue(vod_out.kept_both)
        self.assertEqual(recycled, [])
        self.assertTrue(live_out.file_path.is_file())
        self.assertEqual(len(self.db.list_artifacts(eid="9904", active_only=True)), 2)

    def test_episode_state_granularity_guards_and_terminal_archive_settlement(self) -> None:
        now_ts = int(self.clock())
        self.db.upsert_episodes([
            EpisodeMeta(
                eid="9910",
                gid=episode_gid("9910"),
                title="回放已过期测试",
                program_id="610",
                series="状态细粒度系列",
                start_ts=now_ts - 7200,
                end_ts=now_ts - 3600,
                is_live=False,
                cameras=(),
                has_archive=False,
                live_status="ENDED",
                archive_status="unavailable",
            ),
            EpisodeMeta(
                eid="9911",
                gid=episode_gid("9911"),
                title="已取消场次测试",
                program_id="610",
                series="状态细粒度系列",
                start_ts=now_ts + 3600,
                end_ts=now_ts + 7200,
                is_live=False,
                cameras=("main",),
                live_status="SCHEDULED",
                is_cancelled=True,
            ),
            EpisodeMeta(
                eid="9912",
                gid=episode_gid("9912"),
                title="待定档无开播时间",
                program_id="610",
                series="状态细粒度系列",
                start_ts=None,
                end_ts=None,
                is_live=False,
                cameras=("main",),
                live_status="PLANNING",
            ),
            EpisodeMeta(
                eid="9913",
                gid=episode_gid("9913"),
                title="停播空机位误报守卫",
                program_id="610",
                series="状态细粒度系列",
                start_ts=now_ts - 60,
                end_ts=now_ts + 3600,
                is_live=True,
                cameras=("main", "secondary"),
                live_status="ON_AIR",
            ),
            EpisodeMeta(
                eid="9914",
                gid=episode_gid("9914"),
                title="自愈遇回放不可用立刻收口",
                program_id="610",
                series="状态细粒度系列",
                start_ts=now_ts - 60,
                end_ts=now_ts + 3600,
                is_live=True,
                cameras=("main",),
                live_status="ON_AIR",
            ),
        ])
        def _unexpected_hls(*args, **kwargs):
            raise AssertionError("hls_runner should not be invoked for pre-flight terminal errors")

        orch = self._make_orch(
            hls_runner=_unexpected_hls,
            deliver_fn=_make_deliver_fn([_make_metrics(duration_s=120.0)]),
        )

        # 1. Refuses booking mode='live' on ended episode & any booking on cancelled episode
        with self.assertRaisesRegex(RuntimeError, "EPISODE_LIVE_ENDED"):
            orch.book_episode("9910", cameras=("main",), mode="live")
        with self.assertRaisesRegex(RuntimeError, "EPISODE_CANCELLED"):
            orch.book_episode("9911", cameras=("main",), mode="live")

        # 1b. add_episode_by_ref(mode="vod") enforces unavailable/gold_required guards while allowing converting
        ep_unavail = EpisodeMeta(
            eid="9915",
            gid=episode_gid("9915"),
            title="VOD 不可用",
            start_ts=now_ts - 7200,
            end_ts=now_ts - 3600,
            live_status="ENDED",
            archive_status="unavailable",
        )
        ep_gold = EpisodeMeta(
            eid="9916",
            gid=episode_gid("9916"),
            title="VOD 需会员",
            start_ts=now_ts - 7200,
            end_ts=now_ts - 3600,
            live_status="ENDED",
            archive_status="gold_required",
        )
        ep_conv = EpisodeMeta(
            eid="9917",
            gid=episode_gid("9917"),
            title="VOD 转码中",
            start_ts=now_ts - 7200,
            end_ts=now_ts - 3600,
            live_status="ENDED",
            archive_status="converting",
        )
        self.source.lookup_results["9915"] = {"episode": ep_unavail, "has_live": False}
        self.source.lookup_results["9916"] = {"episode": ep_gold, "has_live": False}
        self.source.lookup_results["9917"] = {"episode": ep_conv, "has_live": False}
        with self.assertRaisesRegex(RuntimeError, "ARCHIVE_UNAVAILABLE"):
            orch.add_episode_by_ref("9915", mode="vod")
        with self.assertRaisesRegex(RuntimeError, "ARCHIVE_MEMBERSHIP_REQUIRED"):
            orch.add_episode_by_ref("9916", mode="vod")
        conv_added = orch.add_episode_by_ref("9917", mode="vod")
        self.assertEqual(conv_added["mode"], "vod")
        self.assertEqual(len(conv_added["jobs"]), 1)
        # Cancel the converting VOD job before testing tick() on cancelled/planning episodes
        self.assertTrue(orch.cancel_job(conv_added["jobs"][0]["job_id"]))

        # 2. tick() auto-cancels pre-existing booked jobs for cancelled episodes and ignores PLANNING episodes without start_ts
        j_cancel = self.db.upsert_job("9911", camera="main", mode="live", state="BOOKED")
        j_plan = self.db.upsert_job("9912", camera="main", mode="live", state="BOOKED")
        self.assertEqual(orch.tick(now=float(now_ts)), [])
        self.assertEqual(self.db.get_job(j_cancel["job_id"])["state"], "CANCELLED")
        self.assertEqual(self.db.get_job(j_plan["job_id"])["state"], "BOOKED")

        # 3. _resolve_camera_for_job when list_live_cameras == [] must NOT falsely raise NO_CAMERA
        self.source.live_cameras["9913"] = []
        j_live_empty = self.db.upsert_job("9913", camera="secondary", mode="live", state="BOOKED")
        res_empty = orch.run_job(j_live_empty["job_id"])
        self.assertEqual(res_empty.final_state, "FAILED")
        self.assertEqual(self.db.get_job(j_live_empty["job_id"])["last_error"], "LIVE_STREAM_UNAVAILABLE")
        self.assertNotIn("NO_CAMERA", self.db.get_job(j_live_empty["job_id"])["last_error"])

        # Ended episode with empty live cameras yields EPISODE_LIVE_ENDED (not NO_CAMERA)
        self.source.live_cameras["9910"] = []
        j_live_ended = self.db.upsert_job("9910", camera="secondary", mode="live", state="BOOKED")
        res_ended = orch.run_job(j_live_ended["job_id"])
        self.assertEqual(res_ended.final_state, "FAILED")
        self.assertEqual(self.db.get_job(j_live_ended["job_id"])["last_error"], "EPISODE_LIVE_ENDED")

        # 4. Standalone VOD hitting ARCHIVE_UNAVAILABLE fails immediately (0 retries, no HEALING_WAIT)
        self.source.archive_cameras["9910"] = ["main"]
        self.source.archive_targets[("9910", "main")] = RuntimeError("ARCHIVE_UNAVAILABLE")
        j_vod_unavail = self.db.upsert_job("9910", camera="main", mode="vod", state="BOOKED", auto_replay=True)
        res_vod = orch.run_job(j_vod_unavail["job_id"])
        self.assertEqual(res_vod.final_state, "FAILED")
        row_vod = self.db.get_job(j_vod_unavail["job_id"])
        self.assertEqual(row_vod["last_error"], "ARCHIVE_UNAVAILABLE")
        self.assertEqual(row_vod["retries"], 0)

        # 5. Live->VOD healing hitting ARCHIVE_MEMBERSHIP_REQUIRED keeps live artifact & settles DONE immediately
        self.source.live_cameras["9914"] = ["main"]
        self.source.live_targets[("9914", "main")] = StreamTarget(
            url="https://cdn.example/live/9914.m3u8", mode="live", episode_id="9914", camera="main"
        )
        self.source.archive_cameras["9914"] = ["main"]
        self.source.archive_targets[("9914", "main")] = RuntimeError("ARCHIVE_MEMBERSHIP_REQUIRED")

        def live_with_gap_hls(url, staging_path, cfg, **kwargs):
            p = Path(staging_path)
            p.write_bytes(b"live-with-gap")
            return HlsResult(
                staging_path=p,
                mode="live",
                ended_cleanly=True,
                cancelled=False,
                stop_reason="ENDLIST",
                bytes_written=13,
                duration_s=120.0,
                expected_duration_s=124.0,
                segments_written=30,
                segments_missing=1,
                gaps=[SegmentGap(seq=1, duration_s=4.0, reason="FETCH_FAILED")],
            )

        orch_heal = self._make_orch(
            hls_runner=live_with_gap_hls,
            deliver_fn=_make_deliver_fn([_make_metrics(duration_s=120.0)]),
        )
        j_heal = orch_heal.book_episode("9914", cameras=("main",), mode="live")[0]
        out_live = orch_heal.run_job(j_heal["job_id"])
        self.assertEqual(out_live.final_state, "HEALING_WAIT")
        out_heal = orch_heal.run_job(j_heal["job_id"])
        self.assertEqual(out_heal.final_state, "DONE")
        self.assertEqual(self.db.get_job(j_heal["job_id"])["state"], "DONE")
        self.assertEqual(len(self.db.list_artifacts(eid="9914", active_only=True)), 1)


if __name__ == "__main__":
    unittest.main()
