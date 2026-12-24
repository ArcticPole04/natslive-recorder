"""Tests for desktop per-task download thread count setting (plan.json -> Streamlink & N_m3u8DL-RE)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from desktop.core import Episode, Planner
from desktop.runtime import Power, Runtime
from recorder import backend, cli
from recorder.supervisor import SupervisorConfig
from tests._qt_helpers import destroy_window


class DownloadThreadsSettingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.plan_path = self.root / "plan.json"

    def test_planner_persists_validates_legacy_compat_and_full_rollback(self):
        # 1. Existing legacy plan.json without download_threads loads cleanly with None
        legacy_payload = {
            "version": 1,
            "stay": True,
            "follows": ["旧关注"],
            "episodes": {},
            "tasks": {},
            "updated": 1_700_000_000,
        }
        self.plan_path.write_text(json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8")
        p = Planner(self.plan_path)
        self.assertFalse(p.recovery_needed)
        self.assertIsNone(p.download_threads)
        self.assertTrue(p.stay)
        self.assertEqual(p.follows, ["旧关注"])

        # 2. Boundary values 1 and 10 persist cleanly
        for boundary in (1, 10, 4):
            p.update_settings(False, ["出演者A"], download_threads=boundary)
            self.assertEqual(p.download_threads, boundary)
            reloaded = Planner(self.plan_path)
            self.assertFalse(reloaded.recovery_needed)
            self.assertEqual(reloaded.download_threads, boundary)

        # 3. Invalid types and out-of-range values rejected by update_settings
        for bad in (0, 11, -1, True, False, 2.5, "4"):
            with self.assertRaises(ValueError):
                reloaded.update_settings(True, ["坏值"], download_threads=bad)
        self.assertFalse(reloaded.stay)
        self.assertEqual(reloaded.follows, ["出演者A"])
        self.assertEqual(reloaded.download_threads, 4)

        # 4. Save failure atomically rolls back stay, follows, and download_threads together
        with patch.object(reloaded, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                reloaded.update_settings(True, ["新关注"], download_threads=8)
        self.assertFalse(reloaded.stay)
        self.assertEqual(reloaded.follows, ["出演者A"])
        self.assertEqual(reloaded.download_threads, 4)

        # 5. Malformed download_threads in plan.json triggers recovery_needed cleanly
        for corrupt_val in (True, False, 2.5, "4", 0, 11, 99):
            raw = json.loads(self.plan_path.read_text(encoding="utf-8"))
            raw["download_threads"] = corrupt_val
            corrupt_path = self.root / f"corrupt_{type(corrupt_val).__name__}_{corrupt_val}.json"
            corrupt_path.write_text(json.dumps(raw), encoding="utf-8")
            corrupt = Planner(corrupt_path)
            self.assertTrue(corrupt.recovery_needed, f"expected recovery_needed for {corrupt_val!r}")

    def test_supervisor_config_and_nm3u8dl_cmd_strict_validation(self):
        # Default (None) omits --thread-count to preserve existing CLI contract
        cfg_default = cli.make_supervisor_cfg({"supervisor": {"n_m3u8dl_exe": "nm.exe"}})
        cfg_default.validate()
        self.assertEqual(cfg_default.streamlink_segment_threads, 1)
        self.assertIsNone(cfg_default.n_m3u8dl_thread_count)
        cmd_default = backend.build_nm3u8dl_cmd(cfg_default, "frozen.m3u8", Path("out"), "capture", Path("tmp"))
        self.assertNotIn("--thread-count", cmd_default)

        # Valid boundaries 1 and 10 pass through CLI constructor, validate(), and N_m3u8DL-RE cmd
        for boundary in (1, 10):
            cfg_custom = cli.make_supervisor_cfg({
                "supervisor": {
                    "n_m3u8dl_exe": "nm.exe",
                    "streamlink_segment_threads": boundary,
                    "n_m3u8dl_thread_count": boundary,
                }
            })
            cfg_custom.validate()
            self.assertEqual(cfg_custom.streamlink_segment_threads, boundary)
            self.assertEqual(cfg_custom.n_m3u8dl_thread_count, boundary)
            cmd_custom = backend.build_nm3u8dl_cmd(cfg_custom, "frozen.m3u8", Path("out"), "capture", Path("tmp"))
            idx = cmd_custom.index("--thread-count")
            self.assertEqual(cmd_custom[idx + 1], str(boundary))

        # Strict type & range checks for BOTH fields in BOTH make_supervisor_cfg() and SupervisorConfig.validate()
        for bad in (True, False, 2.5, "4", 0, 11, -1):
            with self.assertRaises(ValueError, msg=f"make_supervisor_cfg live={bad!r}"):
                cli.make_supervisor_cfg({"supervisor": {"streamlink_segment_threads": bad}})
            with self.assertRaises(ValueError, msg=f"make_supervisor_cfg vod={bad!r}"):
                cli.make_supervisor_cfg({"supervisor": {"n_m3u8dl_thread_count": bad}})
            with self.assertRaises(ValueError, msg=f"validate live={bad!r}"):
                SupervisorConfig(streamlink_segment_threads=bad).validate()
            with self.assertRaises(ValueError, msg=f"validate vod={bad!r}"):
                SupervisorConfig(n_m3u8dl_thread_count=bad).validate()

    def test_runtime_injects_download_threads_isolates_inflight_and_vod(self):
        now = 1_700_000_000
        p = Planner(self.plan_path)
        ep_live = Episode("18326", "测试直播", "", "出演者", "", now - 10, now + 3600, gid="RXBpc29kZS0xODMyNg==", live=True)
        ep_vod = Episode("18327", "测试回放", "", "出演者", "", now - 7200, now - 3600, gid="RXBpc29kZS0xODMyNw==", live=False)
        p.update([ep_live, ep_vod], now)
        p.book("18326")
        p.update_settings(False, [], download_threads=4)

        base_cfg = {"paths": {"media_root": str(self.root / "media")}, "supervisor": {"streamlink_segment_threads": 1, "max_concurrent": 2}}
        meter = Mock()
        meter.root = self.root / "media"
        meter.measure.return_value = (2, "ok")
        rt = Runtime(p, base_cfg, None, Power(), meter)

        deferred_jobs: list[tuple[str, object, tuple]] = []
        captured: list[tuple[str, str, dict]] = []

        def fake_record(ep_arg, rk, sl, st, cf, cl, nt, on_event=None):
            captured.append((ep_arg.eid, rk, cf))
            return None

        def defer_bg(events, topic, k, fn, *args):
            if topic == "finish":
                deferred_jobs.append((k, fn, args))

        with patch("desktop.runtime.record", side_effect=fake_record), \
             patch("desktop.runtime.background", side_effect=defer_bg):
            # Step 1: dispatch live task with download_threads=4 (deferred execution)
            rt.step(now)
            self.assertEqual(len(deferred_jobs), 1)

            # Change setting to 8 while live task 1 is still queued/in-flight, then schedule VOD task 2
            p.update_settings(False, [], download_threads=8)
            p.book("18327", replay="yes")
            p.update([ep_live], now)  # 18327 has ended and is no longer live/upcoming
            rt.step(now)
            vod_at = max(now, p.tasks["18327"].after)
            p.update([ep_live], vod_at)
            rt.step(vod_at)
            self.assertEqual(len(deferred_jobs), 2)

            # Execute both deferred tasks after setting change
            for _k, fn, args in deferred_jobs:
                fn(*args)

        self.assertEqual(len(captured), 2)
        live_key, live_kind, live_cfg = captured[0]
        vod_key, vod_kind, vod_cfg = captured[1]
        self.assertEqual((live_key, live_kind), ("18326", "live"))
        self.assertEqual(live_cfg["supervisor"]["streamlink_segment_threads"], 4)
        self.assertEqual(live_cfg["supervisor"]["n_m3u8dl_thread_count"], 4)
        self.assertEqual((vod_key, vod_kind), ("18327", "vod"))
        self.assertEqual(vod_cfg["supervisor"]["streamlink_segment_threads"], 8)
        self.assertEqual(vod_cfg["supervisor"]["n_m3u8dl_thread_count"], 8)
        # Base cfg dict must remain untouched
        self.assertEqual(base_cfg["supervisor"]["streamlink_segment_threads"], 1)
        self.assertNotIn("n_m3u8dl_thread_count", base_cfg["supervisor"])

    def test_settings_dialog_updates_download_threads_and_respects_offline_isolation(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        p = Planner(self.plan_path)

        # 1. Offline preview mode must NOT call _load_p1_config() when opening settings
        win_off = Window(p, offline=True)
        self.addCleanup(destroy_window, win_off)
        seen_initial = []

        def drive_offline(dlg):
            spin = dlg.findChild(W.QSpinBox)
            self.assertIsNotNone(spin)
            seen_initial.append((spin.minimum(), spin.maximum(), spin.value()))
            spin.setValue(6)
            save_btn = next(b for b in dlg.findChildren(W.QPushButton) if "保存设置" in b.text())
            save_btn.click()
            return 0

        with patch.object(win_off, "_load_p1_config") as load_config, \
             patch.object(W.QDialog, "exec", drive_offline):
            win_off.settings()

        load_config.assert_not_called()

        self.assertEqual(seen_initial, [(1, 10, 1)])
        self.assertEqual(p.download_threads, 6)
        self.assertEqual(Planner(self.plan_path).download_threads, 6)

        # 2. Production mode reads config default when plan.json has no override yet,
        #    and gracefully falls back to 1 when config.toml is unreadable or malformed.
        p2 = Planner(self.root / "plan2.json")
        with patch.object(Window, "install_tray"), \
             patch.object(Window, "reload"), \
             patch("desktop.dialogs.startup", return_value=False):
            win_prod = Window(p2, offline=False)
            self.addCleanup(destroy_window, win_prod)
            prod_vals = []

            def drive_prod(dlg):
                spin = dlg.findChild(W.QSpinBox)
                prod_vals.append(spin.value())
                return 0

            with patch.object(win_prod, "_load_p1_config", return_value={"supervisor": {"streamlink_segment_threads": 3}}), \
                 patch.object(W.QDialog, "exec", drive_prod):
                win_prod.settings()

            with patch.object(win_prod, "_load_p1_config", side_effect=ValueError("corrupt toml")), \
                 patch.object(W.QDialog, "exec", drive_prod):
                win_prod.settings()

            with patch.object(win_prod, "_load_p1_config", return_value={"supervisor": "not-a-dict"}), \
                 patch.object(W.QDialog, "exec", drive_prod):
                win_prod.settings()

        self.assertEqual(prod_vals, [3, 1, 1])


if __name__ == "__main__":
    unittest.main()
