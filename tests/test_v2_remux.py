"""Offline unit and synthetic-media tests for recorder.remux."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from recorder.remux import (
    DeliveryResult,
    FfmpegTools,
    MediaMetrics,
    build_continuity_payload,
    check_vod_quality_regression,
    deliver_recording,
    describe_continuity,
    find_ffmpeg_tools,
    grade_recording,
    merge_contiguous_gaps,
    probe_media,
)

_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _generate_synthetic_ts(tools: FfmpegTools, out_path: Path, *, size: str = "640x360", fps: int = 30, duration: int = 2) -> None:
    assert tools.ffmpeg is not None
    cmd = [
        str(tools.ffmpeg),
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size={size}:rate={fps}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-shortest",
        "-f",
        "mpegts",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, check=True, capture_output=True, creationflags=_SUBPROCESS_FLAGS)
    out_path.write_bytes(proc.stdout)


def _remux_ts_to_mp4_bytes(tools: FfmpegTools, ts_path: Path) -> bytes:
    """Remux a TS file to valid MP4 bytes over stdout (safe even when ffmpeg file-write is restricted)."""
    assert tools.ffmpeg is not None
    cmd = [
        str(tools.ffmpeg),
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-fflags",
        "+genpts",
        "-i",
        str(ts_path),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-c",
        "copy",
        "-bsf:a",
        "aac_adtstoasc",
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof",
        "-f",
        "mp4",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, check=True, capture_output=True, creationflags=_SUBPROCESS_FLAGS)
    return proc.stdout


class RemuxToolsDiscoveryTests(unittest.TestCase):
    def test_find_ffmpeg_tools_from_path(self):
        tools = find_ffmpeg_tools()
        self.assertTrue(tools.available, f"Expected ffmpeg/ffprobe on PATH, got {tools}")
        self.assertEqual(tools.source, "path")

    def test_find_ffmpeg_tools_configured_file_and_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "custom_bin"
            bin_dir.mkdir()
            ffmpeg_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
            ffprobe_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
            ffmpeg_path = bin_dir / ffmpeg_name
            ffprobe_path = bin_dir / ffprobe_name
            ffmpeg_path.write_bytes(b"stub")
            ffprobe_path.write_bytes(b"stub")

            from_file = find_ffmpeg_tools(ffmpeg_path)
            self.assertEqual(from_file.source, "configured")
            self.assertEqual(from_file.ffmpeg, ffmpeg_path)
            self.assertEqual(from_file.ffprobe, ffprobe_path)
            self.assertTrue(from_file.available)

            from_dir = find_ffmpeg_tools(bin_dir)
            self.assertEqual(from_dir.source, "configured")
            self.assertEqual(from_dir.ffmpeg, ffmpeg_path)
            self.assertEqual(from_dir.ffprobe, ffprobe_path)

    def test_find_ffmpeg_tools_from_repo_tools_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            bin_dir = repo_root / "tools" / "ffmpeg-7.0" / "bin"
            bin_dir.mkdir(parents=True)
            ffmpeg_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
            ffprobe_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
            (bin_dir / ffmpeg_name).write_bytes(b"stub")
            (bin_dir / ffprobe_name).write_bytes(b"stub")

            tools = find_ffmpeg_tools(repo_root=repo_root)
            self.assertEqual(tools.source, "tools")
            self.assertTrue(tools.available)

    def test_find_ffmpeg_tools_missing(self):
        with patch("recorder.remux.shutil.which", return_value=None):
            tools = find_ffmpeg_tools(configured_ffmpeg="", repo_root=None)
        self.assertEqual(tools.source, "missing")
        self.assertFalse(tools.available)
        self.assertIsNone(tools.ffmpeg)
        self.assertIsNone(tools.ffprobe)

    def test_find_ffmpeg_tools_fills_missing_binary_across_priorities(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg_dir = tmp_dir / "cfg"
            cfg_dir.mkdir()
            ffmpeg_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
            ffprobe_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
            cfg_ffmpeg = cfg_dir / ffmpeg_name
            cfg_ffmpeg.write_bytes(b"stub")

            path_ffprobe = tmp_dir / "sys" / ffprobe_name
            path_ffprobe.parent.mkdir()
            path_ffprobe.write_bytes(b"stub")

            def fake_which(name: str):
                if name == "ffprobe":
                    return str(path_ffprobe)
                return None

            with patch("recorder.remux.shutil.which", side_effect=fake_which):
                tools = find_ffmpeg_tools(configured_ffmpeg=cfg_ffmpeg, repo_root=None)
            self.assertEqual(tools.source, "configured")
            self.assertEqual(tools.ffmpeg, cfg_ffmpeg)
            self.assertEqual(tools.ffprobe, path_ffprobe)
            self.assertTrue(tools.available)

            repo_root = tmp_dir / "repo"
            tools_bin = repo_root / "tools" / "ffmpeg-7.0" / "bin"
            tools_bin.mkdir(parents=True)
            tools_ffprobe = tools_bin / ffprobe_name
            tools_ffprobe.write_bytes(b"stub")

            with patch("recorder.remux.shutil.which", side_effect=fake_which):
                tools_from_repo = find_ffmpeg_tools(configured_ffmpeg=cfg_dir, repo_root=repo_root)
            self.assertEqual(tools_from_repo.source, "configured")
            self.assertEqual(tools_from_repo.ffmpeg, cfg_ffmpeg)
            self.assertEqual(tools_from_repo.ffprobe, tools_ffprobe)
            self.assertTrue(tools_from_repo.available)


class RemuxProbeAndDeliverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tools = find_ffmpeg_tools()
        if not cls.tools.available:
            raise unittest.SkipTest("ffmpeg/ffprobe not available in test environment")

    def test_probe_media_valid_and_corrupt_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            ts_path = tmp_dir / "sample.ts"
            _generate_synthetic_ts(self.tools, ts_path, size="640x360", fps=30, duration=2)

            metrics = probe_media(ts_path, ffprobe=self.tools.ffprobe)
            self.assertTrue(metrics.valid, metrics)
            self.assertEqual(metrics.video_codec, "h264")
            self.assertEqual(metrics.audio_codec, "aac")
            self.assertEqual(metrics.width, 640)
            self.assertEqual(metrics.height, 360)
            self.assertIsNotNone(metrics.fps)
            self.assertAlmostEqual(metrics.fps, 30.0, delta=0.5)
            self.assertIsNotNone(metrics.duration_s)
            self.assertGreater(metrics.duration_s, 1.5)
            self.assertIsNotNone(metrics.bitrate_bps)
            self.assertGreater(metrics.bitrate_bps, 0)

            empty_path = tmp_dir / "empty.ts"
            empty_path.write_bytes(b"")
            empty_metrics = probe_media(empty_path, ffprobe=self.tools.ffprobe)
            self.assertFalse(empty_metrics.valid)

            corrupt_path = tmp_dir / "corrupt.ts"
            corrupt_path.write_bytes(b"\x00\x01not a valid media stream\xff" * 64)
            corrupt_metrics = probe_media(corrupt_path, ffprobe=self.tools.ffprobe)
            self.assertFalse(corrupt_metrics.valid)

    def test_deliver_recording_mp4_and_ts_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            out_dir = tmp_dir / "out"

            staging_mp4 = tmp_dir / "staging_mp4.ts"
            _generate_synthetic_ts(self.tools, staging_mp4, size="640x360", fps=30, duration=2)
            target_mp4 = out_dir / "episode.mp4"

            res_mp4 = deliver_recording(staging_mp4, target_mp4, container="mp4", tools=self.tools, delete_staging=True)
            if res_mp4.fallback_to_ts:
                # Some Windows environments deny ffmpeg.exe direct file creation (-13 EACCES).
                # Verify the real fallback worked cleanly, then verify the MP4 success branch
                # using real stream-copied MP4 bytes and real ffprobe validation.
                self.assertTrue(res_mp4.ok, res_mp4)
                self.assertEqual(res_mp4.container, "ts")
                self.assertTrue(res_mp4.file_path.is_file())
                staging_mp4_2 = tmp_dir / "staging_mp4_2.ts"
                _generate_synthetic_ts(self.tools, staging_mp4_2, size="640x360", fps=30, duration=2)
                mp4_bytes = _remux_ts_to_mp4_bytes(self.tools, staging_mp4_2)
                captured_cmds: list[list[str]] = []
                real_run = subprocess.run

                def pipe_backed_ffmpeg(cmd, *args, **kwargs):
                    if Path(cmd[0]).name.lower().startswith("ffmpeg"):
                        captured_cmds.append(list(cmd))
                        Path(cmd[-1]).write_bytes(mp4_bytes)
                        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
                    return real_run(cmd, *args, **kwargs)

                target_mp4_2 = out_dir / "episode_2.mp4"
                with patch("recorder.remux.subprocess.run", side_effect=pipe_backed_ffmpeg):
                    res_mp4_2 = deliver_recording(
                        staging_mp4_2, target_mp4_2, container="mp4", tools=self.tools, delete_staging=True
                    )
                self.assertEqual(len(captured_cmds), 1)
                self.assertIn("-c", captured_cmds[0])
                self.assertIn("copy", captured_cmds[0])
                self.assertIn("aac_adtstoasc", captured_cmds[0])
                self.assertIn("+faststart", captured_cmds[0])
                self.assertTrue(res_mp4_2.ok, res_mp4_2)
                self.assertEqual(res_mp4_2.container, "mp4")
                self.assertFalse(res_mp4_2.fallback_to_ts)
                self.assertEqual(res_mp4_2.file_path, target_mp4_2)
                self.assertTrue(target_mp4_2.is_file())
                self.assertFalse(staging_mp4_2.exists())
                self.assertTrue(res_mp4_2.metrics.valid)
                self.assertEqual(res_mp4_2.metrics.width, 640)
                self.assertEqual(res_mp4_2.metrics.height, 360)
            else:
                self.assertTrue(res_mp4.ok, res_mp4)
                self.assertEqual(res_mp4.container, "mp4")
                self.assertFalse(res_mp4.fallback_to_ts)
                self.assertEqual(res_mp4.file_path, target_mp4)
                self.assertTrue(target_mp4.is_file())
                self.assertFalse(staging_mp4.exists())
                self.assertTrue(res_mp4.metrics.valid)
                self.assertEqual(res_mp4.metrics.width, 640)
                self.assertEqual(res_mp4.metrics.height, 360)

            staging_ts = tmp_dir / "staging_ts.ts"
            _generate_synthetic_ts(self.tools, staging_ts, size="640x360", fps=30, duration=2)
            target_ts = out_dir / "episode_raw.mp4"  # extension coerced to .ts

            res_ts = deliver_recording(staging_ts, target_ts, container="ts", tools=self.tools, delete_staging=True)
            self.assertTrue(res_ts.ok, res_ts)
            self.assertEqual(res_ts.container, "ts")
            self.assertFalse(res_ts.fallback_to_ts)
            self.assertEqual(res_ts.file_path, out_dir / "episode_raw.ts")
            self.assertTrue(res_ts.file_path.is_file())
            self.assertFalse(staging_ts.exists())

    def test_deliver_recording_pipe_fallback_on_permission_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            out_dir = tmp_dir / "out"
            staging = tmp_dir / "staging_perm.ts"
            _generate_synthetic_ts(self.tools, staging, size="320x180", fps=25, duration=2)
            mp4_bytes = _remux_ts_to_mp4_bytes(self.tools, staging)
            target = out_dir / "episode_perm.mp4"

            real_run = subprocess.run
            ffmpeg_calls: list[list[str]] = []

            def fake_run(cmd, *args, **kwargs):
                if Path(cmd[0]).name.lower().startswith("ffmpeg"):
                    ffmpeg_calls.append(list(cmd))
                    if cmd[-1] == "pipe:1":
                        fh = kwargs.get("stdout")
                        assert fh is not None
                        fh.write(mp4_bytes)
                        return subprocess.CompletedProcess(cmd, returncode=0, stdout=None, stderr=b"")
                    return subprocess.CompletedProcess(
                        cmd,
                        returncode=-13,
                        stdout="",
                        stderr=f"Error opening output {cmd[-1]}: Permission denied\n",
                    )
                return real_run(cmd, *args, **kwargs)

            with patch("recorder.remux.subprocess.run", side_effect=fake_run):
                res = deliver_recording(staging, target, container="mp4", tools=self.tools, delete_staging=True)

            self.assertEqual(len(ffmpeg_calls), 2)
            self.assertIn("+faststart", ffmpeg_calls[0])
            self.assertEqual(ffmpeg_calls[1][-1], "pipe:1")
            self.assertTrue(res.ok, res)
            self.assertEqual(res.container, "mp4")
            self.assertFalse(res.fallback_to_ts)
            self.assertEqual(res.file_path, target)
            self.assertTrue(target.is_file())
            self.assertFalse(staging.exists())
            self.assertTrue(res.metrics.valid)

    def test_deliver_recording_fallback_to_ts_on_ffmpeg_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            out_dir = tmp_dir / "out"
            staging = tmp_dir / "staging.ts"
            _generate_synthetic_ts(self.tools, staging, size="640x360", fps=30, duration=2)
            target = out_dir / "episode.mp4"

            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if Path(cmd[0]).name.lower().startswith("ffmpeg"):
                    # Simulate a failing remux that left behind a partial file
                    Path(cmd[-1]).write_bytes(b"partial junk")
                    return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="mux error")
                return real_run(cmd, *args, **kwargs)

            with patch("recorder.remux.subprocess.run", side_effect=fake_run):
                res = deliver_recording(staging, target, container="mp4", tools=self.tools, delete_staging=True)

            self.assertTrue(res.ok, res)
            self.assertTrue(res.fallback_to_ts)
            self.assertEqual(res.container, "ts")
            self.assertEqual(res.file_path, out_dir / "episode.ts")
            self.assertTrue(res.file_path.is_file())
            self.assertFalse(staging.exists())
            self.assertFalse(target.exists())
            part_files = list(out_dir.glob("*.part.mp4"))
            self.assertEqual(part_files, [], f"Leftover part files: {part_files}")

    def test_deliver_recording_rejects_empty_and_corrupt_without_polluting_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            out_dir = tmp_dir / "out"
            target = out_dir / "episode.mp4"

            empty = tmp_dir / "empty.ts"
            empty.write_bytes(b"")
            res_empty = deliver_recording(empty, target, container="mp4", tools=self.tools)
            self.assertFalse(res_empty.ok)
            self.assertEqual(res_empty.error, "EMPTY_STAGING")
            self.assertFalse(out_dir.exists())

            bad = tmp_dir / "bad.ts"
            bad.write_bytes(b"corrupt data" * 100)
            res_bad = deliver_recording(bad, target, container="mp4", tools=self.tools)
            self.assertFalse(res_bad.ok)
            self.assertFalse(out_dir.exists())

            with self.assertRaises(ValueError):
                deliver_recording(empty, target, container="mkv", tools=self.tools)

    def test_deliver_recording_same_and_alias_path_does_not_self_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sub_dir = tmp_dir / "sub"
            sub_dir.mkdir()

            ts_file = tmp_dir / "same.ts"
            _generate_synthetic_ts(self.tools, ts_file, size="640x360", fps=30, duration=2)
            res_ts = deliver_recording(ts_file, ts_file, container="ts", tools=self.tools, delete_staging=True)
            self.assertTrue(res_ts.ok, res_ts)
            self.assertTrue(ts_file.is_file())
            self.assertGreater(ts_file.stat().st_size, 0)

            mp4_file = tmp_dir / "st.mp4"
            _generate_synthetic_ts(self.tools, mp4_file, size="640x360", fps=30, duration=2)
            mp4_bytes = _remux_ts_to_mp4_bytes(self.tools, mp4_file)
            alias_target = sub_dir / ".." / "st.mp4"
            real_run = subprocess.run

            def fake_ffmpeg(cmd, *args, **kwargs):
                if Path(cmd[0]).name.lower().startswith("ffmpeg"):
                    Path(cmd[-1]).write_bytes(mp4_bytes)
                    return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
                return real_run(cmd, *args, **kwargs)

            with patch("recorder.remux.subprocess.run", side_effect=fake_ffmpeg):
                res_mp4 = deliver_recording(
                    mp4_file, alias_target, container="mp4", tools=self.tools, delete_staging=True
                )
            self.assertTrue(res_mp4.ok, res_mp4)
            self.assertEqual(res_mp4.container, "mp4")
            self.assertTrue(mp4_file.is_file(), "alias same-path MP4 must not be unlinked after commit")
            self.assertGreater(mp4_file.stat().st_size, 0)

    def test_probe_media_skips_attached_pic_and_aligns_map_indices(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            staging = tmp_dir / "cover_and_video.ts"
            staging.write_bytes(b"fake ts bytes")
            target = tmp_dir / "out" / "episode.mp4"

            ffprobe_payload = {
                "format": {"duration": "120.0", "size": "1000000", "bit_rate": "5000000"},
                "streams": [
                    {
                        "index": 0,
                        "codec_type": "video",
                        "codec_name": "mjpeg",
                        "width": 300,
                        "height": 300,
                        "disposition": {"attached_pic": 1},
                    },
                    {
                        "index": 1,
                        "codec_type": "audio",
                        "codec_name": "aac",
                    },
                    {
                        "index": 2,
                        "codec_type": "video",
                        "codec_name": "h264",
                        "width": 1920,
                        "height": 1080,
                        "avg_frame_rate": "60/1",
                        "bit_rate": "4800000",
                        "disposition": {"attached_pic": 0},
                    },
                ],
            }
            captured_cmds: list[list[str]] = []

            def fake_run(cmd, *args, **kwargs):
                captured_cmds.append(list(cmd))
                if Path(cmd[0]).name.lower().startswith("ffprobe"):
                    return subprocess.CompletedProcess(cmd, returncode=0, stdout=json.dumps(ffprobe_payload), stderr="")
                Path(cmd[-1]).write_bytes(b"fake mp4 bytes")
                return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

            with patch("recorder.remux.subprocess.run", side_effect=fake_run):
                metrics = probe_media(staging, ffprobe=self.tools.ffprobe)
                self.assertTrue(metrics.valid)
                self.assertEqual(metrics.video_codec, "h264")
                self.assertEqual(metrics.height, 1080)
                self.assertEqual(metrics.video_stream_index, 2)
                self.assertEqual(metrics.audio_stream_index, 1)
                self.assertIn("stream_disposition=attached_pic", " ".join(captured_cmds[0]))

                captured_cmds.clear()
                res = deliver_recording(staging, target, container="mp4", tools=self.tools, delete_staging=True)

            self.assertTrue(res.ok, res)
            ffmpeg_cmds = [cmd for cmd in captured_cmds if Path(cmd[0]).name.lower().startswith("ffmpeg")]
            self.assertEqual(len(ffmpeg_cmds), 1)
            fcmd = ffmpeg_cmds[0]
            map_pairs = [(fcmd[i], fcmd[i + 1]) for i in range(len(fcmd) - 1) if fcmd[i] == "-map"]
            self.assertEqual(map_pairs, [("-map", "0:2"), ("-map", "0:1")])

    def test_deliver_recording_mp4_commit_error_falls_back_to_ts_and_cleans_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            out_dir = tmp_dir / "out"
            staging = tmp_dir / "staging.ts"
            _generate_synthetic_ts(self.tools, staging, size="640x360", fps=30, duration=2)
            mp4_bytes = _remux_ts_to_mp4_bytes(self.tools, staging)
            target = out_dir / "episode.mp4"

            real_run = subprocess.run
            real_replace = os.replace

            def fake_ffmpeg(cmd, *args, **kwargs):
                if Path(cmd[0]).name.lower().startswith("ffmpeg"):
                    Path(cmd[-1]).write_bytes(mp4_bytes)
                    return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
                return real_run(cmd, *args, **kwargs)

            def fail_mp4_replace(src, dst):
                if str(dst).lower().endswith(".mp4"):
                    raise PermissionError("file in use")
                return real_replace(src, dst)

            with (
                patch("recorder.remux.subprocess.run", side_effect=fake_ffmpeg),
                patch("recorder.remux.os.replace", side_effect=fail_mp4_replace),
            ):
                res = deliver_recording(staging, target, container="mp4", tools=self.tools, delete_staging=True)

            self.assertTrue(res.ok, res)
            self.assertTrue(res.fallback_to_ts)
            self.assertEqual(res.container, "ts")
            self.assertEqual(res.file_path, out_dir / "episode.ts")
            self.assertTrue(res.file_path.is_file())
            self.assertFalse(staging.exists())
            self.assertEqual(list(out_dir.glob("*.part.mp4")), [])

    def test_deliver_recording_fallback_ts_avoids_same_named_dir_and_handles_io_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            out_dir = tmp_dir / "out"
            conflict_dir = out_dir / "episode.ts"
            conflict_dir.mkdir(parents=True)

            staging = tmp_dir / "staging.ts"
            _generate_synthetic_ts(self.tools, staging, size="640x360", fps=30, duration=2)
            target = out_dir / "episode.mp4"

            real_run = subprocess.run

            def fail_ffmpeg(cmd, *args, **kwargs):
                if Path(cmd[0]).name.lower().startswith("ffmpeg"):
                    return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="mux error")
                return real_run(cmd, *args, **kwargs)

            with patch("recorder.remux.subprocess.run", side_effect=fail_ffmpeg):
                res = deliver_recording(staging, target, container="mp4", tools=self.tools, delete_staging=True)

            self.assertTrue(res.ok, res)
            self.assertTrue(res.fallback_to_ts)
            self.assertEqual(res.file_path, out_dir / "episode_2.ts")
            self.assertTrue(res.file_path.is_file())
            self.assertTrue(conflict_dir.is_dir())

            # Verify OSError during _atomic_move returns DeliveryResult(ok=False) and keeps staging
            staging_2 = tmp_dir / "staging_2.ts"
            _generate_synthetic_ts(self.tools, staging_2, size="640x360", fps=30, duration=2)
            with patch("recorder.remux._atomic_move", side_effect=PermissionError("locked")):
                res_io = deliver_recording(
                    staging_2, out_dir / "locked.ts", container="ts", tools=self.tools, delete_staging=True
                )
            self.assertFalse(res_io.ok)
            self.assertEqual(res_io.error, "DELIVERY_IO_ERROR: PermissionError")
            self.assertTrue(staging_2.is_file())


class GradeAndQualityGuardTests(unittest.TestCase):
    def _make_hls(self, **overrides):
        defaults = {
            "bytes_written": 1024,
            "segments_written": 10,
            "segments_missing": 0,
            "gaps": (),
            "ended_cleanly": True,
            "cancelled": False,
            "reconnects": 0,
            "first_pdt_ts": 1000.0,
            "last_pdt_end_ts": 1100.0,
        }
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def test_grade_recording_complete_usable_and_failed(self):
        ok_delivery = DeliveryResult(ok=True, file_path=Path("a.mp4"), container="mp4")

        v_complete = grade_recording(
            self._make_hls(),
            ok_delivery,
            bounds_start_ts=1000.0,
            bounds_end_ts=1100.0,
        )
        self.assertEqual(v_complete.grade, "COMPLETE")
        self.assertEqual(v_complete.reasons, ())
        self.assertEqual(v_complete.summary, "完整")

        v_fail_delivery = grade_recording(
            self._make_hls(),
            DeliveryResult(ok=False, error="EMPTY_STAGING"),
        )
        self.assertEqual(v_fail_delivery.grade, "FAILED")
        self.assertIn("EMPTY_STAGING", v_fail_delivery.reasons)

        v_fail_bytes = grade_recording(self._make_hls(bytes_written=0), ok_delivery)
        self.assertEqual(v_fail_bytes.grade, "FAILED")

        fallback_delivery = DeliveryResult(ok=True, file_path=Path("a.ts"), container="ts", fallback_to_ts=True)
        v_usable = grade_recording(
            self._make_hls(
                segments_missing=2,
                gaps=(SimpleNamespace(duration_s=4.0), SimpleNamespace(duration_s=2.5)),
                cancelled=True,
                ended_cleanly=False,
                reconnects=3,
                first_pdt_ts=1012.0,
                last_pdt_end_ts=1090.0,
            ),
            fallback_delivery,
            bounds_start_ts=1000.0,
            bounds_end_ts=1100.0,
        )
        self.assertEqual(v_usable.grade, "USABLE")
        self.assertEqual(
            v_usable.reasons,
            (
                "MISSING_SEGMENTS",
                "CANCELLED",
                "NO_ENDLIST",
                "RECONNECTED",
                "MP4_FALLBACK_TS",
                "LATE_START",
                "EARLY_END",
            ),
        )
        self.assertAlmostEqual(v_usable.missing_duration_s, 6.5)
        self.assertAlmostEqual(v_usable.late_start_s, 12.0)
        self.assertAlmostEqual(v_usable.early_end_s, 10.0)
        self.assertIn("缺失 2 段", v_usable.summary)
        self.assertIn("重连 3 次", v_usable.summary)
        self.assertIn("开播后迟入 12.0 秒", v_usable.summary)
        self.assertNotIn("未收到完整结束标记", v_usable.summary)

    def test_grade_recording_defends_bool_nan_and_negative_values(self):
        ok_delivery = DeliveryResult(ok=True, file_path=Path("a.mp4"), container="mp4")
        for bad_bytes in (True, False, float("nan"), float("inf"), -100, "abc"):
            verdict = grade_recording(self._make_hls(bytes_written=bad_bytes), ok_delivery)
            self.assertEqual(verdict.grade, "FAILED", f"expected FAILED for bytes_written={bad_bytes!r}")

        verdict_gaps = grade_recording(
            self._make_hls(
                segments_missing=1,
                gaps=(
                    SimpleNamespace(duration_s=3.5),
                    SimpleNamespace(duration_s=-2.0),
                    SimpleNamespace(duration_s=float("nan")),
                    SimpleNamespace(duration_s=float("inf")),
                    SimpleNamespace(duration_s=True),
                ),
            ),
            ok_delivery,
        )
        self.assertEqual(verdict_gaps.grade, "USABLE")
        self.assertAlmostEqual(verdict_gaps.missing_duration_s, 3.5)

    def test_check_vod_quality_regression_all_cases(self):
        base_live = MediaMetrics(
            has_video=True,
            has_audio=True,
            width=1920,
            height=1080,
            fps=60.0,
            duration_s=300.0,
            bitrate_bps=6_000_000,
        )

        same_vod = MediaMetrics(
            has_video=True,
            has_audio=True,
            width=1920,
            height=1080,
            fps=60.0,
            duration_s=300.0,
            bitrate_bps=6_200_000,
        )
        res_same = check_vod_quality_regression(base_live, same_vod)
        self.assertFalse(res_same.degraded)
        self.assertEqual(res_same.reasons, ())

        vod_720 = MediaMetrics(
            has_video=True,
            has_audio=True,
            width=1280,
            height=720,
            fps=60.0,
            duration_s=300.0,
            bitrate_bps=6_000_000,
        )
        res_res = check_vod_quality_regression(base_live, vod_720)
        self.assertTrue(res_res.degraded)
        self.assertIn("RESOLUTION_DROP", res_res.reasons)
        self.assertIn("1080p", res_res.summary)
        self.assertIn("720p", res_res.summary)

        vod_30fps = MediaMetrics(
            has_video=True,
            has_audio=True,
            width=1920,
            height=1080,
            fps=30.0,
            duration_s=300.0,
            bitrate_bps=6_000_000,
        )
        res_fps = check_vod_quality_regression(base_live, vod_30fps)
        self.assertTrue(res_fps.degraded)
        self.assertIn("FPS_DROP", res_fps.reasons)

        vod_low_br = MediaMetrics(
            has_video=True,
            has_audio=True,
            width=1920,
            height=1080,
            fps=60.0,
            duration_s=300.0,
            bitrate_bps=3_500_000,
        )
        res_br = check_vod_quality_regression(base_live, vod_low_br)
        self.assertTrue(res_br.degraded)
        self.assertIn("BITRATE_DROP", res_br.reasons)
        self.assertIn("6.00 Mbps", res_br.summary)
        self.assertIn("3.50 Mbps", res_br.summary)

        # Short live fragment (< 60s) should not block VOD repair
        short_live = MediaMetrics(
            has_video=True,
            has_audio=True,
            width=1920,
            height=1080,
            fps=60.0,
            duration_s=30.0,
            bitrate_bps=6_000_000,
        )
        res_short = check_vod_quality_regression(short_live, vod_720)
        self.assertFalse(res_short.degraded)
        self.assertEqual(res_short.reasons, ())

        # Zero / negative / NaN live duration must NOT be exempted as short fragments
        for non_exempt_dur in (0.0, -5.0, float("nan"), True):
            live_bad_dur = MediaMetrics(
                has_video=True,
                has_audio=True,
                width=1920,
                height=1080,
                fps=60.0,
                duration_s=non_exempt_dur,
                bitrate_bps=6_000_000,
            )
            res_non_exempt = check_vod_quality_regression(live_bad_dur, vod_720)
            self.assertTrue(res_non_exempt.degraded, f"duration_s={non_exempt_dur!r} must not be exempted")
            self.assertIn("RESOLUTION_DROP", res_non_exempt.reasons)

        # Boolean metrics must be ignored rather than compared as int 1
        vod_bool = MediaMetrics(
            has_video=True,
            has_audio=True,
            width=1920,
            height=True,  # type: ignore[arg-type]
            fps=True,  # type: ignore[arg-type]
            duration_s=300.0,
            bitrate_bps=True,  # type: ignore[arg-type]
        )
        res_bool = check_vod_quality_regression(base_live, vod_bool)
        self.assertFalse(res_bool.degraded)
        self.assertEqual(res_bool.reasons, ())

        # Exact 70% bitrate threshold triggers BITRATE_DROP (<=)
        vod_exact_70 = MediaMetrics(
            has_video=True,
            has_audio=True,
            width=1920,
            height=1080,
            fps=60.0,
            duration_s=300.0,
            bitrate_bps=4_200_000,
        )
        res_exact_70 = check_vod_quality_regression(base_live, vod_exact_70)
        self.assertTrue(res_exact_70.degraded)
        self.assertIn("BITRATE_DROP", res_exact_70.reasons)

    def test_continuity_payload_merge_and_human_description(self):
        hls = SimpleNamespace(
            mode="vod",
            stop_reason="VOD_COMPLETE",
            ended_cleanly=True,
            cancelled=False,
            bytes_written=10_000_000,
            duration_s=3600.0,
            segments_written=451,
            segments_missing=1,
            playlist_start_seq=0,
            playlist_total_segments=452,
            reconnects=0,
            gaps=[
                SimpleNamespace(
                    seq=182,
                    duration_s=8.0,
                    reason="FETCH_FAILED",
                    playlist_index=183,
                    media_offset_s=1450.0,
                    segment_uri="seg_00182.ts",
                    detail="HTTP_404",
                )
            ],
        )
        delivery = DeliveryResult(
            ok=True,
            file_path=Path("out.mp4"),
            container="mp4",
            metrics=MediaMetrics(has_video=True, has_audio=True, duration_s=3600.0, bytes_size=10_000_000),
        )
        payload = build_continuity_payload(hls, delivery)
        self.assertEqual(payload["playlist_total_segments"], 452)
        self.assertEqual(len(payload["gaps"]), 1)

        desc = describe_continuity({"grade": "USABLE", "continuity_json": json.dumps(payload)})
        self.assertIn("00:24:10", desc["user_summary"])
        self.assertIn("中段", desc["user_summary"])
        self.assertIn("8.0 秒", desc["user_summary"])
        self.assertNotIn("未收到完整结束标记", desc["user_summary"])
        self.assertTrue(desc["has_technical"])
        self.assertEqual(len(desc["gap_rows"]), 1)
        row = desc["gap_rows"][0]
        self.assertIn("#182", row["seq_label"])
        self.assertIn("183 / 452", row["seq_label"])
        self.assertEqual(row["segment_uri"], "seg_00182.ts")
        self.assertIn("404", row["reason_label"])
        self.assertIn("seg_00182.ts", desc["technical_text"])

        merged = merge_contiguous_gaps([
            {"seq": 10, "duration_s": 4.0, "reason": "FETCH_FAILED", "playlist_index": 11, "media_offset_s": 40.0, "segment_uri": "seg_10.ts"},
            {"seq": 11, "duration_s": 4.0, "reason": "FETCH_FAILED", "playlist_index": 12, "media_offset_s": 44.0, "segment_uri": "seg_11.ts"},
            {"seq": 12, "duration_s": 4.0, "reason": "FETCH_FAILED", "playlist_index": 13, "media_offset_s": 48.0, "segment_uri": "seg_12.ts"},
        ])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["start_seq"], 10)
        self.assertEqual(merged[0]["end_seq"], 12)
        self.assertEqual(merged[0]["count"], 3)
        self.assertAlmostEqual(merged[0]["duration_s"], 12.0)

        # Legacy pre-v2 artifact without continuity_json still renders cleanly
        legacy_desc = describe_continuity(
            {"grade": "USABLE", "segments_missing": 0, "note": "缺失 1 段（约 8.0s），未收到完整结束标记"}
        )
        self.assertNotIn("未收到完整结束标记", legacy_desc["user_summary"])
        self.assertIn("流信号提前中断", legacy_desc["user_summary"])

        # Corrupt / adversarial continuity_json payloads must never raise, leak tokens, or treat bool as int
        for corrupt_payload in (
            {"late_start_s": "bad", "gaps": []},
            {"gaps_truncated": "bad", "gaps": []},
            {"reconnects": {"x": 1}, "gaps": []},
            {"reconnects": True, "early_end_s": True, "gaps": ["not-a-dict"]},
            {
                "segments_missing": 1,
                "missing_duration_s": 4.0,
                "gaps": [
                    {
                        "seq": 9,
                        "duration_s": 4.0,
                        "reason": "FETCH_FAILED",
                        "segment_uri": "https://cdn.example?token=TOP_SECRET_TOK",
                        "detail": "https://cdn.example/s.ts?token=TOP_SECRET_TOK",
                    }
                ],
            },
        ):
            corrupt_desc = describe_continuity(
                {"grade": "USABLE", "continuity_json": json.dumps(corrupt_payload)}
            )
            self.assertNotIn("TOP_SECRET_TOK", corrupt_desc["technical_text"])
            self.assertNotIn("TOP_SECRET_TOK", corrupt_desc["user_summary"])
            self.assertNotIn("重连 1 次", corrupt_desc["user_summary"])

    def test_windows_job_object_subprocess_wrapper(self) -> None:
        import sys
        from recorder import remux as remux_mod

        if os.name == "nt":
            job = remux_mod._get_windows_kill_on_close_job()
            self.assertIsNotNone(job)
            self.assertGreater(int(job or 0), 0)
        proc = remux_mod._run_subprocess(
            [sys.executable, "-B", "-c", "print('job_ok')"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10.0,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual((proc.stdout or "").strip(), "job_ok")


if __name__ == "__main__":
    unittest.main()
