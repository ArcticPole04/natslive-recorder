"""Batch 3 offline tests for F-12b (doctor) and H-08② (multi-level missing media_root)."""
from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from recorder import cli
from recorder.doctor import nearest_existing_dir, run_doctor
from desktop.core import Planner
from desktop.runtime import Meter, Runtime
from tests._qt_helpers import destroy_window


class NearestDirAndMeterTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_nearest_existing_dir_handles_multilevel_and_file_conflict(self):
        # Multi-level non-existent subdir falls back to nearest existing ancestor
        deep = self.root / "a" / "b" / "c" / "media"
        self.assertEqual(nearest_existing_dir(deep), self.root.resolve())

        # Existing dir returns itself
        sub = self.root / "exists"
        sub.mkdir()
        self.assertEqual(nearest_existing_dir(sub), sub.resolve())

        # Existing regular file returns None (must NOT fall back to parent)
        conflict = self.root / "media_file"
        conflict.write_text("not a dir", encoding="utf-8")
        self.assertIsNone(nearest_existing_dir(conflict))

    def test_meter_measure_succeeds_for_multilevel_missing_media_root(self):
        deep_media = self.root / "level1" / "level2" / "media"
        meter = Meter(deep_media)
        with patch("desktop.runtime.psutil.cpu_percent", return_value=10.0), \
             patch("desktop.runtime.psutil.virtual_memory", return_value=Mock(percent=40.0)):
            slots, health = meter.measure(0)
        self.assertGreaterEqual(slots, 1)
        self.assertIn("剩余", health)

    def test_runtime_step_distinguishes_unavailable_media_root(self):
        conflict = self.root / "blocked_file"
        conflict.write_text("file", encoding="utf-8")
        p = Planner(self.root / "plan.json")
        rt = Runtime(p, {}, None, Mock(), Meter(conflict))
        rt.pending = True  # prevent background schedule fetch
        rt.step(int(time.time()))
        self.assertIn("媒体目录所在磁盘或路径不可用", rt.health)


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "streamlink-8.6.3" / "streamlink").mkdir(parents=True)
        (self.root / "nm3u8dl-0.6.0").mkdir()
        self.nm = self.root / "nm3u8dl-0.6.0" / "N_m3u8DL-RE.exe"
        self.nm.write_bytes(b"fake")
        self.auth = self.root / "auth.json"
        self.auth.write_text("{}", encoding="utf-8")
        self.cfg = {
            "paths": {
                "auth_state": str(self.auth),
                "media_root": str(self.root / "sub1" / "sub2" / "media"),
            },
            "supervisor": {
                "streamlink_pythonpath": "streamlink-8.6.3",
                "n_m3u8dl_exe": "nm3u8dl-0.6.0/N_m3u8DL-RE.exe",
            },
        }

    def test_default_doctor_is_readonly_and_compatible_with_minimal_fixture(self):
        before = sorted(p.name for p in self.root.iterdir())
        with patch.dict(os.environ, {"NATSLIVE_TOOLS_ROOT": str(self.root)}):
            with patch("recorder.doctor._which", return_value=True):
                res = run_doctor(self.cfg, deep=False)
        after = sorted(p.name for p in self.root.iterdir())
        self.assertEqual(before, after, "default doctor must not write probe files")
        self.assertTrue(res["ok"])
        self.assertEqual(res["summary"], "limited")  # empty {} auth gives WARN
        checks = {c["name"]: c for c in res["checks"]}
        self.assertEqual(checks["auth_state"]["status"], "OK")
        self.assertEqual(checks["auth_state_schema"]["status"], "WARN")
        self.assertEqual(checks["media_root"]["status"], "OK")

    def test_deep_doctor_probes_hardlink_and_cleans_up_even_on_failure(self):
        self.auth.write_text(
            json.dumps({"refresh_token": "RT_OK", "api_key": "AK_OK"}),
            encoding="utf-8",
        )
        # 1) Normal hardlink probe succeeds and leaves no temp files
        with patch.dict(os.environ, {"NATSLIVE_TOOLS_ROOT": str(self.root)}):
            with patch("recorder.doctor._which", return_value=True), \
                 patch("recorder.doctor._probe_exe", return_value=(True, "ok")), \
                 patch("recorder.doctor._probe_streamlink", return_value=(True, "8.6.3")):
                res = run_doctor(self.cfg, deep=True)
        checks = {c["name"]: c for c in res["checks"]}
        self.assertEqual(checks["media_write_hardlink"]["status"], "OK")
        self.assertEqual(checks["auth_state_schema"]["status"], "OK")
        leftovers = [p.name for p in self.root.iterdir() if p.name.startswith(".natslive_doctor_")]
        self.assertEqual(leftovers, [])

        # 2) os.link failure -> FAIL with zero leftover files
        with patch.dict(os.environ, {"NATSLIVE_TOOLS_ROOT": str(self.root)}):
            with patch("recorder.doctor._which", return_value=True), \
                 patch("recorder.doctor._probe_exe", return_value=(True, "ok")), \
                 patch("recorder.doctor._probe_streamlink", return_value=(True, "8.6.3")), \
                 patch("recorder.doctor.os.link", side_effect=OSError("hardlink unsupported")):
                res2 = run_doctor(self.cfg, deep=True)
        checks2 = {c["name"]: c for c in res2["checks"]}
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["summary"], "blocked")
        self.assertEqual(checks2["media_write_hardlink"]["status"], "FAIL")
        leftovers2 = [p.name for p in self.root.iterdir() if p.name.startswith(".natslive_doctor_")]
        self.assertEqual(leftovers2, [])

    def test_doctor_media_root_file_conflict_is_blocked(self):
        conflict = self.root / "not_a_dir"
        conflict.write_text("x", encoding="utf-8")
        cfg = {
            **self.cfg,
            "paths": {"auth_state": str(self.auth), "media_root": str(conflict)},
        }
        with patch.dict(os.environ, {"NATSLIVE_TOOLS_ROOT": str(self.root)}):
            with patch("recorder.doctor._which", return_value=True):
                res = run_doctor(cfg, deep=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["summary"], "blocked")

    def test_cli_doctor_json_output(self):
        cfg_path = self.root / "config.toml"
        cfg_path.write_text(
            f'[paths]\nauth_state = "{self.auth.as_posix()}"\n'
            f'media_root = "{(self.root / "sub" / "media").as_posix()}"\n'
            '[supervisor]\nstreamlink_pythonpath = "streamlink-8.6.3"\n'
            'n_m3u8dl_exe = "nm3u8dl-0.6.0/N_m3u8DL-RE.exe"\n',
            encoding="utf-8",
        )
        out = io.StringIO()
        with patch.dict(os.environ, {"NATSLIVE_TOOLS_ROOT": str(self.root)}):
            with patch("recorder.doctor._which", return_value=True):
                with redirect_stdout(out):
                    rc = cli.main(["--config", str(cfg_path), "doctor", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["summary"], "limited")

    def test_window_exposes_auth_and_doctor_buttons_disabled_in_offline_preview(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W
        from desktop.window import Window
        _app = W.QApplication.instance() or W.QApplication([])
        p = Planner(self.root / "plan.json")
        win = Window(p, offline=True)
        self.addCleanup(destroy_window, win)
        self.assertEqual(win.auth_btn.text(), "账号接入")
        self.assertEqual(win.doctor_btn.text(), "环境自检")
        self.assertFalse(win.auth_btn.isEnabled())
        self.assertFalse(win.doctor_btn.isEnabled())


if __name__ == "__main__":
    unittest.main()
