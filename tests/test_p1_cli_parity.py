"""P1 desktop parity acceptance tests: quality, onAirEpisodes cameras, max_runtime_s."""
from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from desktop.core import (
    DEFAULT_MAX_RUNTIME_S,
    MAX_MAX_RUNTIME_S,
    MIN_MAX_RUNTIME_S,
    QUALITY_CHOICES,
    Episode,
    Planner,
    Result,
    Task,
    is_protected_task,
    normalize_cfg_max_runtime_s,
    validate_max_runtime_s,
    validate_quality,
)
from desktop.engine import record as engine_record
from desktop.runtime import Power, Runtime
from desktop.source import QUERY, lookup_episode, parse_with_meta

NOW = 1_700_000_000


def _make_ep(eid="18326", *, live=True, cameras=(), **extra) -> Episode:
    data = {
        "eid": eid,
        "title": f"测试节目 {eid}",
        "series": "测试系列",
        "cast": "出演者A",
        "description": "简介",
        "start": NOW - 60,
        "end": NOW + 3600,
        "gid": base64.b64encode(f"Episode-{eid}".encode("ascii")).decode("ascii"),
        "live": live,
        "cameras": cameras,
    }
    data.update(extra)
    return Episode(**data)


def _close_window(win) -> None:
    win.offline = True
    win.runtime = None
    try:
        win.timer.stop()
    except Exception:
        pass
    win.close()


class P1ValidationAndPlannerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.plan_path = self.root / "plan.json"

    def test_quality_and_runtime_validators_and_ordering(self):
        self.assertEqual(QUALITY_CHOICES, ("best", "1080p", "720p", "480p", "360p"))
        self.assertEqual(MIN_MAX_RUNTIME_S, 60)
        self.assertEqual(MAX_MAX_RUNTIME_S, 86400)

        for ok_q in ("best", "1080p", "720p", "480p", "360p", "240p"):
            self.assertEqual(validate_quality(ok_q), ok_q)
        self.assertIsNone(validate_quality(None, allow_none=True))
        for bad_q in (None, "", "BEST", "1080", "0p", "01080p", "1080P", "auto", 1080, True, False):
            with self.subTest(bad_q=bad_q):
                with self.assertRaises(ValueError):
                    validate_quality(bad_q)

        for ok_rt in (60, 1800, 14400, 86400):
            self.assertEqual(validate_max_runtime_s(ok_rt), ok_rt)
        self.assertIsNone(validate_max_runtime_s(None, allow_none=True))
        for bad_rt in (None, 0, -1, 59, 86401, True, False, 3600.0, "3600"):
            with self.subTest(bad_rt=bad_rt):
                with self.assertRaises(ValueError):
                    validate_max_runtime_s(bad_rt)

    def test_legacy_plan_compat_persistence_and_corrupt_recovery(self):
        legacy = {
            "episodes": {
                "100": {
                    "eid": "100",
                    "title": "旧节目",
                    "series": "",
                    "cast": "",
                    "description": "",
                    "start": NOW,
                    "end": NOW + 3600,
                    "gid": "RXBpc29kZS0xMDA=",
                    "live": False,
                }
            },
            "tasks": {
                "100": {"important": False, "replay": "unknown", "phase": "wait"}
            },
            "follows": [],
            "notices": [],
            "seen": [],
            "stay": False,
            "tip": False,
        }
        self.plan_path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        p = Planner(self.plan_path)
        self.assertFalse(p.recovery_needed)
        self.assertIsNone(p.quality)
        self.assertIsNone(p.max_runtime_s)
        self.assertEqual(p.episodes["100"].cameras, ())
        self.assertIsNone(p.tasks["100"].quality)
        self.assertIsNone(p.tasks["100"].max_runtime_s)

        # Save global quality + max_runtime_s and per-task overrides, reload cleanly.
        p.update_settings(
            True,
            ["出演者A"],
            download_threads=3,
            max_concurrent=4,
            quality="720p",
            max_runtime_s=7200,
        )
        p.book("100", quality="1080p", max_runtime_s=3600)
        p.update([_make_ep("100", live=True, cameras=("main", "sub"))], NOW)

        reloaded = Planner(self.plan_path)
        self.assertFalse(reloaded.recovery_needed)
        self.assertEqual(reloaded.quality, "720p")
        self.assertEqual(reloaded.max_runtime_s, 7200)
        self.assertEqual(reloaded.tasks["100"].quality, "1080p")
        self.assertEqual(reloaded.tasks["100"].max_runtime_s, 3600)
        self.assertEqual(reloaded.episodes["100"].cameras, ("main", "sub"))

        # Reset global fields back to None explicitly; omitting leaves unchanged.
        reloaded.update_settings(True, ["出演者A"], quality=None, max_runtime_s=None)
        self.assertIsNone(reloaded.quality)
        self.assertIsNone(reloaded.max_runtime_s)
        reloaded.update_settings(False, ["出演者A"], quality="480p")
        self.assertEqual(reloaded.quality, "480p")
        reloaded.update_settings(False, ["出演者A"])
        self.assertEqual(reloaded.quality, "480p")

        # Corrupt values in plan.json trigger recovery_needed instead of crashing.
        raw_ok = json.loads(self.plan_path.read_text(encoding="utf-8"))
        corrupt_mutations = [
            ("quality", "BEST"),
            ("quality", 1080),
            ("max_runtime_s", True),
            ("max_runtime_s", 59),
            ("max_runtime_s", 86401),
            ("max_runtime_s", "3600"),
        ]
        for idx, (field, bad) in enumerate(corrupt_mutations):
            mutated = json.loads(json.dumps(raw_ok))
            mutated[field] = bad
            bad_path = self.root / f"corrupt_global_{idx}.json"
            bad_path.write_text(json.dumps(mutated), encoding="utf-8")
            self.assertTrue(Planner(bad_path).recovery_needed, f"{field}={bad!r}")

        task_corrupt = [
            ("quality", "bad"),
            ("max_runtime_s", False),
            ("max_runtime_s", 10),
        ]
        for idx, (field, bad) in enumerate(task_corrupt):
            mutated = json.loads(json.dumps(raw_ok))
            mutated["tasks"]["100"][field] = bad
            bad_path = self.root / f"corrupt_task_{idx}.json"
            bad_path.write_text(json.dumps(mutated), encoding="utf-8")
            self.assertTrue(Planner(bad_path).recovery_needed, f"task.{field}={bad!r}")

        ep_corrupt = [
            "main",
            ["unknown"],
            ["bad camera!"],
            [123],
        ]
        for idx, bad_cams in enumerate(ep_corrupt):
            mutated = json.loads(json.dumps(raw_ok))
            mutated["episodes"]["100"]["cameras"] = bad_cams
            bad_path = self.root / f"corrupt_ep_{idx}.json"
            bad_path.write_text(json.dumps(mutated), encoding="utf-8")
            self.assertTrue(Planner(bad_path).recovery_needed, f"ep.cameras={bad_cams!r}")

    def test_update_settings_and_book_atomicity_and_effective_precedence(self):
        p = Planner(self.plan_path)
        p.update([_make_ep("200", live=True, cameras=("main", "sub"))], NOW)
        p.update_settings(
            False, ["旧"], download_threads=2, max_concurrent=3, quality="720p", max_runtime_s=7200
        )

        # Validation failure on 6th arg must leave ALL 6 fields untouched.
        with self.assertRaises(ValueError):
            p.update_settings(
                True, ["新"], download_threads=5, max_concurrent=6, quality="1080p", max_runtime_s=30
            )
        self.assertFalse(p.stay)
        self.assertEqual(p.follows, ["旧"])
        self.assertEqual(p.download_threads, 2)
        self.assertEqual(p.max_concurrent, 3)
        self.assertEqual(p.quality, "720p")
        self.assertEqual(p.max_runtime_s, 7200)

        # Save OSError rolls back all 6 fields together.
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.update_settings(
                    True, ["新"], download_threads=5, max_concurrent=6, quality="1080p", max_runtime_s=3600
                )
        self.assertEqual(p.quality, "720p")
        self.assertEqual(p.max_runtime_s, 7200)
        self.assertEqual(p.download_threads, 2)
        self.assertEqual(p.max_concurrent, 3)

        # Book with invalid quality/max_runtime_s leaves Planner unchanged.
        snap = p._snapshot_state()
        with self.assertRaises(ValueError):
            p.book("200", cameras="both", quality="BAD")
        self.assertEqual(p._snapshot_state(), snap)
        with self.assertRaises(ValueError):
            p.book("200", cameras="both", max_runtime_s=True)
        self.assertEqual(p._snapshot_state(), snap)

        # Precedence: Task override > Planner global > default.
        p.book("200", cameras="both", quality="480p", max_runtime_s=1800)
        self.assertEqual(p.effective_quality(p.tasks["200"]), "480p")
        self.assertEqual(p.effective_quality(p.tasks["200::secondary"]), "480p")
        self.assertEqual(p.effective_max_runtime_s(p.tasks["200"]), 1800)

        p.book("200", cameras="both", quality=None, max_runtime_s=None)
        self.assertEqual(p.effective_quality(p.tasks["200"]), "720p")
        self.assertEqual(p.effective_max_runtime_s(p.tasks["200"]), 7200)

        p.update_settings(False, ["旧"], quality=None, max_runtime_s=None)
        self.assertEqual(p.effective_quality(p.tasks["200"]), "best")
        self.assertIsNone(p.effective_max_runtime_s(p.tasks["200"]))

        # Active/done/pending_check_run tasks must NOT have settings overwritten or cleared by book/add_manual_episode.
        p.tasks["200"].phase = "live"
        p.tasks["200"].quality = "1080p"
        p.tasks["200"].max_runtime_s = 3600
        p.tasks["200::secondary"].phase = "wait"
        p.book("200", cameras="both", quality="360p", max_runtime_s=900)
        self.assertEqual(p.tasks["200"].quality, "1080p")
        self.assertEqual(p.tasks["200"].max_runtime_s, 3600)
        self.assertEqual(p.tasks["200::secondary"].quality, "360p")
        self.assertEqual(p.tasks["200::secondary"].max_runtime_s, 900)

        # H1: Recovered live task (phase="wait" with pending_check_run) is protected across ALL book() paths.
        p.episodes["205"] = _make_ep("205", live=True)
        p.tasks["205"] = Task(
            phase="live", active_run="a" * 32, quality="720p", max_runtime_s=5400, camera="main", version=3
        )
        p.save()
        p_rec = Planner(self.plan_path)
        self.assertEqual(p_rec.tasks["205"].phase, "wait")
        self.assertEqual(p_rec.tasks["205"].pending_check_run, "a" * 32)
        self.assertTrue(is_protected_task(p_rec.tasks["205"]))
        snap_rec = p_rec._snapshot_state()
        p_rec.book("205", important=True, replay="no", quality="360p", max_runtime_s=600)
        self.assertEqual(p_rec._snapshot_state(), snap_rec)
        p_rec.book("205", cameras="both", quality="360p", max_runtime_s=600)
        self.assertEqual(p_rec.tasks["205"].quality, "720p")
        self.assertEqual(p_rec.tasks["205"].max_runtime_s, 5400)
        self.assertEqual(p_rec.tasks["205"].pending_check_run, "a" * 32)
        self.assertEqual(p_rec.tasks["205::secondary"].quality, "360p")
        # Reducing cameras to secondary must NOT cancel or clear pending_check_run on protected main task!
        p_rec.book("205", cameras="secondary", quality="480p", max_runtime_s=1200)
        self.assertEqual(p_rec.tasks["205"].phase, "wait")
        self.assertEqual(p_rec.tasks["205"].pending_check_run, "a" * 32)
        self.assertEqual(p_rec.tasks["205"].quality, "720p")

        # L2: book() strictly validates important is bool before any mutation.
        snap_l2 = p._snapshot_state()
        with self.assertRaises(ValueError):
            p.book("200", important="no")  # type: ignore[arg-type]
        self.assertEqual(p._snapshot_state(), snap_l2)

        # When episode leaves air in Planner.update, cameras are cleared.
        p.update([], NOW + 10)
        self.assertEqual(p.episodes["200"].cameras, ())

        # M1: add_manual_episode preserves existing overrides when omitted; explicit None clears them.
        ep_new = _make_ep("201", live=False, start=NOW - 7200, end=NOW - 3600, cameras=("main", "sub"))
        snap_before = p._snapshot_state()
        with self.assertRaises(ValueError):
            p.add_manual_episode(ep_new, mode="vod", quality="WRONG")
        self.assertEqual(p._snapshot_state(), snap_before)
        touched = p.add_manual_episode(ep_new, mode="vod", quality="720p", max_runtime_s=5400, now=NOW)
        self.assertEqual(touched, ["201"])
        self.assertEqual(p.tasks["201"].quality, "720p")
        self.assertEqual(p.tasks["201"].max_runtime_s, 5400)
        self.assertEqual(p.episodes["201"].cameras, ("main", "sub"))
        p.add_manual_episode(ep_new, mode="live", now=NOW)
        self.assertEqual(p.tasks["201"].quality, "720p")
        self.assertEqual(p.tasks["201"].max_runtime_s, 5400)
        p.add_manual_episode(ep_new, mode="live", quality=None, max_runtime_s=None, now=NOW)
        self.assertIsNone(p.tasks["201"].quality)
        self.assertIsNone(p.tasks["201"].max_runtime_s)

        # M2 helper: normalize_cfg_max_runtime_s preserves valid int/integer-float and falls back safely.
        self.assertEqual(DEFAULT_MAX_RUNTIME_S, 14400)
        self.assertEqual(normalize_cfg_max_runtime_s(5400), 5400)
        self.assertEqual(normalize_cfg_max_runtime_s(7200.0), 7200)
        for bad_cfg_rt in (True, False, 59, 86401, 60.5, "bad", None, float("inf")):
            self.assertEqual(normalize_cfg_max_runtime_s(bad_cfg_rt), 14400)


class P1SourceCamerasTests(unittest.TestCase):
    def test_query_requests_live_streamings_and_parse_extracts_cameras(self):
        self.assertIn("liveStreamings", QUERY)
        self.assertIn("streamingType", QUERY)
        self.assertIn("streamingUrl", QUERY)

        gid1 = base64.b64encode(b"Episode-18400").decode("ascii")
        gid2 = base64.b64encode(b"Episode-18401").decode("ascii")
        gid3 = base64.b64encode(b"Episode-18402").decode("ascii")
        payload = {
            "onAirEpisodes": {
                "edges": [
                    {
                        "node": {
                            "id": gid1,
                            "title": "双机位直播",
                            "startedAt": "2026-01-01T10:00:00+09:00",
                            "liveStreamings": [
                                {"streamingType": "MAIN", "streamingUrl": "https://x/main.m3u8"},
                                {"streamingType": "sub_cam", "streamingUrl": "https://x/sub.m3u8"},
                                {"streamingType": "sub_cam", "streamingUrl": "https://x/sub2.m3u8"},
                                {"streamingType": "ghost", "streamingUrl": "   "},
                                {"streamingType": "unknown", "streamingUrl": "https://x/u.m3u8"},
                                {"streamingType": True, "streamingUrl": "https://x/bool.m3u8"},
                                {"streamingType": 123, "streamingUrl": "https://x/int.m3u8"},
                            ],
                        }
                    },
                    {
                        "node": {
                            "id": gid2,
                            "title": "旧格式无liveStreamings字段",
                            "startedAt": "2026-01-01T10:00:00+09:00",
                        }
                    },
                ]
            },
            "scheduledEpisodes": {
                "edges": [
                    {
                        "node": {
                            "id": gid3,
                            "title": "待开播",
                            "startsAt": "2026-01-02T10:00:00+09:00",
                        }
                    }
                ]
            },
        }
        eps, _meta = parse_with_meta(payload)
        by_id = {e.eid: e for e in eps}
        self.assertEqual(by_id["18400"].cameras, ("main", "sub-cam"))
        self.assertEqual(by_id["18401"].cameras, ())
        self.assertEqual(by_id["18402"].cameras, ())

        # lookup_episode also populates normalized cameras on Episode.
        class Client:
            def _graphql(self, _q, _v=None):
                return 200, {
                    "data": {
                        "node": {
                            "id": gid1,
                            "title": "查播双机位",
                            "startedAt": "2026-01-01T10:00:00+09:00",
                            "endedAt": None,
                            "liveStreamings": [
                                {"streamingType": "main", "streamingUrl": "https://x/a"},
                                {"streamingType": "sub", "streamingUrl": "https://x/b"},
                            ],
                            "archiveStreamings": [],
                        }
                    }
                }

        looked = lookup_episode(Client(), "18400")
        self.assertEqual(looked["episode"].cameras, ("main", "sub"))


class P1EngineAndRuntimeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.plan_path = self.root / "plan.json"

    def test_engine_record_validates_and_forwards_quality_and_max_runtime(self):
        import threading

        ep = _make_ep("18500", live=True)
        cancel = threading.Event()
        cfg = {"paths": {"media_root": str(self.media)}, "supervisor": {"max_concurrent": 2}}
        captured = {}

        def fake_cli_record(settings, kind, target, **kwargs):
            captured["settings"] = settings
            captured["kind"] = kind
            captured["target"] = target
            captured["kwargs"] = kwargs
            return {"verify": {"status": "VERIFIED", "reasons": [], "product": "", "run_id": "a" * 32}}

        with patch("desktop.engine.service.record", side_effect=fake_cli_record):
            res = engine_record(
                ep, "live", 2, cancel, cfg, quality="720p", max_runtime_s=3600
            )
        self.assertEqual(res.state, "VERIFIED")
        self.assertEqual(captured["kwargs"]["quality"], "720p")
        self.assertEqual(captured["kwargs"]["max_runtime_s"], 3600)

        for bad_q in ("BEST", "0p", 1080):
            with self.assertRaises(ValueError):
                engine_record(ep, "live", 2, cancel, cfg, quality=bad_q)
        for bad_rt in (0, -5, 1, 59, 60.5, 86401, True, False, float("inf"), float("nan"), "3600"):
            with self.assertRaises(ValueError):
                engine_record(ep, "live", 2, cancel, cfg, max_runtime_s=bad_rt)

    def test_runtime_dispatch_precedence_and_snapshot_isolation(self):
        p = Planner(self.plan_path)
        ep1 = _make_ep("600", live=True)
        ep2 = _make_ep("601", live=True)
        p.update([ep1, ep2], NOW)
        p.update_settings(False, [], quality="720p", max_runtime_s=7200)
        # ep1 inherits global (720p, 7200); ep2 overrides per-task (1080p, 1800)
        p.book("600")
        p.book("601", quality="1080p", max_runtime_s=1800)

        base_cfg = {
            "paths": {"media_root": str(self.media)},
            "supervisor": {"max_concurrent": 4, "max_runtime_s": 14400},
        }
        meter = Mock()
        meter.root = self.media
        meter.max_concurrent = 4
        meter.measure.return_value = (4, "ok")
        rt = Runtime(p, base_cfg, None, Power(), meter)

        deferred = []
        captured = {}

        def fake_record(
            ep_arg, rk, sl, st, cf, cl, nt,
            on_event=None, camera="main", on_camera=None,
            quality="best", max_runtime_s=None,
        ):
            captured[ep_arg.eid] = {
                "quality": quality,
                "max_runtime_s": max_runtime_s,
                "cfg_max_runtime_s": cf["supervisor"].get("max_runtime_s"),
            }
            return None

        def defer_bg(_events, topic, k, fn, *args):
            if topic == "finish":
                deferred.append((k, fn, args))

        with (
            patch("desktop.runtime.record", side_effect=fake_record),
            patch("desktop.runtime.background", side_effect=defer_bg),
        ):
            rt.step(NOW)
            self.assertEqual(len(deferred), 2)
            # Mutate global settings AFTER dispatch but BEFORE background threads run.
            p.update_settings(False, [], quality="360p", max_runtime_s=900)
            for _k, fn, args in deferred:
                fn(*args)

        self.assertEqual(captured["600"]["quality"], "720p")
        self.assertEqual(captured["600"]["max_runtime_s"], 7200)
        self.assertEqual(captured["600"]["cfg_max_runtime_s"], 7200)
        self.assertEqual(captured["601"]["quality"], "1080p")
        self.assertEqual(captured["601"]["max_runtime_s"], 1800)
        self.assertEqual(captured["601"]["cfg_max_runtime_s"], 1800)
        # Base cfg must remain untouched.
        self.assertEqual(base_cfg["supervisor"]["max_runtime_s"], 14400)

        # M2: When neither Task nor Planner overrides max_runtime_s, bad cfg values fall back to 14400
        # in the dispatched shallow copy while keeping base_cfg untouched, and valid cfg values pass through.
        for idx, (raw_cfg_rt, expected_rt) in enumerate((
            (True, 14400),
            (86401, 14400),
            ("bad", 14400),
            (5400, 5400),
        )):
            with self.subTest(raw_cfg_rt=raw_cfg_rt):
                pm = Planner(self.root / f"plan_m2_{idx}.json")
                ep_m2 = _make_ep(str(650 + idx), live=True)
                pm.update([ep_m2], NOW)
                pm.book(ep_m2.eid)
                raw_cfg = {
                    "paths": {"media_root": str(self.media)},
                    "supervisor": {"max_concurrent": 2, "max_runtime_s": raw_cfg_rt},
                }
                m2 = Mock()
                m2.root = self.media
                m2.max_concurrent = 2
                m2.measure.return_value = (2, "ok")
                rt_m2 = Runtime(pm, raw_cfg, None, Power(), m2)
                seen_cfg_rt = []

                def cap_rec(
                    ep_arg, rk, sl, st, cf, cl, nt,
                    on_event=None, camera="main", on_camera=None,
                    quality="best", max_runtime_s=None,
                    _out=seen_cfg_rt,
                ):
                    _out.append((cf["supervisor"].get("max_runtime_s"), max_runtime_s))
                    return None

                def run_bg(_ev, topic, _k, fn, *args):
                    if topic == "finish":
                        fn(*args)

                with (
                    patch("desktop.runtime.record", side_effect=cap_rec),
                    patch("desktop.runtime.background", side_effect=run_bg),
                ):
                    rt_m2.step(NOW)
                self.assertEqual(seen_cfg_rt, [(expected_rt, None)])
                self.assertEqual(raw_cfg["supervisor"]["max_runtime_s"], raw_cfg_rt)


class P1WindowUiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    def _window(self, p, *, offline=True):
        from PySide6 import QtWidgets as W
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        if offline:
            win = Window(p, offline=True)
        else:
            with (
                patch.object(Window, "install_tray"),
                patch.object(Window, "reload"),
                patch("desktop.dialogs.startup", return_value=False),
            ):
                win = Window(p, offline=False)
        self.addCleanup(_close_window, win)
        return win

    def test_settings_dialog_quality_and_runtime_high_to_low_and_offline_isolation(self):
        from PySide6 import QtWidgets as W

        plan_path = self.root / "plan_settings.json"
        p = Planner(plan_path)
        win_off = self._window(p, offline=True)
        observed = {}

        def drive_offline(dlg):
            # Must keep exactly 2 QSpinBox (threads + max_concurrent) for P0 compatibility.
            self.assertEqual(len(dlg.findChildren(W.QSpinBox)), 2)
            q_combo = dlg.findChild(W.QComboBox, "quality_combo")
            rt_combo = dlg.findChild(W.QComboBox, "max_runtime_combo")
            self.assertIsNotNone(q_combo)
            self.assertIsNotNone(rt_combo)
            q_values = [q_combo.itemData(i) for i in range(q_combo.count())]
            rt_values = [rt_combo.itemData(i) for i in range(rt_combo.count())]
            observed["q_values"] = q_values
            observed["rt_values"] = rt_values
            observed["q_init"] = q_combo.currentData()
            observed["rt_init"] = rt_combo.currentData()
            q_combo.setCurrentIndex(q_values.index("720p"))
            rt_combo.setCurrentIndex(rt_values.index(7200))
            save_btn = next(b for b in dlg.findChildren(W.QPushButton) if "保存设置" in b.text())
            save_btn.click()
            return 0

        with (
            patch.object(win_off, "_load_p1_config") as load_cfg,
            patch.object(W.QDialog, "exec", drive_offline),
            patch("desktop.dialogs.set_startup"),
        ):
            win_off.settings()

        load_cfg.assert_not_called()
        self.assertEqual(observed["q_values"], ["best", "1080p", "720p", "480p", "360p"])
        # Duration presets strictly descending (high to low) and include 14400 default & 7200.
        self.assertEqual(observed["rt_values"], sorted(observed["rt_values"], reverse=True))
        self.assertIn(14400, observed["rt_values"])
        self.assertIn(7200, observed["rt_values"])
        self.assertEqual(observed["q_init"], "best")
        self.assertEqual(observed["rt_init"], 14400)
        self.assertEqual(p.quality, "720p")
        self.assertEqual(p.max_runtime_s, 7200)
        reloaded = Planner(plan_path)
        self.assertEqual(reloaded.quality, "720p")
        self.assertEqual(reloaded.max_runtime_s, 7200)

        # Production mode reads supervisor.max_runtime_s (including custom value) and safely falls back on bad config.
        p2 = Planner(self.root / "plan_prod.json")
        win_prod = self._window(p2, offline=False)
        prod_rts = []

        def drive_prod(dlg):
            rt_combo = dlg.findChild(W.QComboBox, "max_runtime_combo")
            prod_rts.append(rt_combo.currentData())
            return 0

        with patch.object(W.QDialog, "exec", drive_prod), patch("desktop.dialogs.set_startup"):
            with patch.object(win_prod, "_load_p1_config", return_value={"supervisor": {"max_runtime_s": 5400}}):
                win_prod.settings()
            with patch.object(win_prod, "_load_p1_config", return_value={"supervisor": {"max_runtime_s": True}}):
                win_prod.settings()
            with patch.object(win_prod, "_load_p1_config", side_effect=ValueError("corrupt")):
                win_prod.settings()
        self.assertEqual(prod_rts, [5400, 14400, 14400])

        # M4: Non-preset valid quality (e.g. "240p") is preserved in global settings dialog when saved.
        p_custom = Planner(self.root / "plan_custom_q.json")
        p_custom.update_settings(False, [], quality="240p", max_runtime_s=5400)
        win_custom = self._window(p_custom, offline=True)
        seen_custom = {}

        def drive_custom(dlg):
            q_combo = dlg.findChild(W.QComboBox, "quality_combo")
            rt_combo = dlg.findChild(W.QComboBox, "max_runtime_combo")
            seen_custom["q"] = q_combo.currentData()
            seen_custom["rt"] = rt_combo.currentData()
            save_btn = next(b for b in dlg.findChildren(W.QPushButton) if "保存设置" in b.text())
            save_btn.click()
            return 0

        with (
            patch.object(W.QDialog, "exec", drive_custom),
            patch("desktop.dialogs.set_startup"),
        ):
            win_custom.settings()
        self.assertEqual(seen_custom, {"q": "240p", "rt": 5400})
        self.assertEqual(p_custom.quality, "240p")
        self.assertEqual(p_custom.max_runtime_s, 5400)

    def test_inspector_collapsible_advanced_options_and_camera_hints(self):
        from PySide6 import QtWidgets as W

        plan_path = self.root / "plan_ui.json"
        p = Planner(plan_path)
        ep_dual = _make_ep("800", live=True, title="双机位场次", cameras=("main", "sub"))
        ep_single = _make_ep("801", live=True, title="单机位场次", cameras=("main",))
        ep_sched = _make_ep("802", live=False, title="待开播场次", start=NOW + 3600, end=NOW + 7200, cameras=())
        p.update([ep_dual, ep_single, ep_sched], NOW)

        win = self._window(p, offline=True)
        win.show()
        W.QApplication.instance().processEvents()

        # Table marks unbooked multi-camera live episode clearly.
        states_by_eid = {k: vals[2] for k, vals, _n in win.rows}
        self.assertIn("双机位", states_by_eid["800"])
        self.assertNotIn("双机位", states_by_eid["801"])

        # Select dual-camera episode: camera hint visible, advanced panel collapsed by default.
        idx_800 = next(i for i, (k, _v, _n) in enumerate(win.rows) if k == "800")
        win.table.setCurrentCell(idx_800, 1)
        win.select(idx_800)
        W.QApplication.instance().processEvents()
        self.assertTrue(win.cameras_hint.isVisible())
        self.assertIn("sub", win.cameras_hint.text())
        self.assertTrue(win.advanced_toggle.isVisible())
        self.assertFalse(win.advanced_toggle.isChecked())
        self.assertFalse(win.advanced_panel.isVisible())

        # Expand advanced options, pick per-episode 480p and 3600s, book -> persists to task!
        win.advanced_toggle.click()
        W.QApplication.instance().processEvents()
        self.assertTrue(win.advanced_panel.isVisible())
        q_items = [win.quality_box.itemData(i) for i in range(win.quality_box.count())]
        rt_items = [win.runtime_box.itemData(i) for i in range(win.runtime_box.count())]
        self.assertEqual(q_items, [None, "best", "1080p", "720p", "480p", "360p"])
        self.assertIsNone(rt_items[0])
        self.assertEqual(rt_items[1:], sorted(rt_items[1:], reverse=True))
        win.quality_box.setCurrentIndex(q_items.index("480p"))
        win.runtime_box.setCurrentIndex(rt_items.index(3600))
        win.book_btn.click()
        W.QApplication.instance().processEvents()

        self.assertEqual(p.tasks["800"].quality, "480p")
        self.assertEqual(p.tasks["800"].max_runtime_s, 3600)

        # Switch to scheduled episode (no cameras -> hint hidden, overrides reset to follow global).
        idx_802 = next(i for i, (k, _v, _n) in enumerate(win.rows) if k == "802")
        win.table.setCurrentCell(idx_802, 1)
        win.select(idx_802)
        W.QApplication.instance().processEvents()
        self.assertFalse(win.cameras_hint.isVisible())
        self.assertIsNone(win.quality_box.currentData())
        self.assertIsNone(win.runtime_box.currentData())

        # Switch back to 800 -> restores 480p / 3600s in controls.
        win.table.setCurrentCell(idx_800, 1)
        win.select(idx_800)
        W.QApplication.instance().processEvents()
        self.assertEqual(win.quality_box.currentData(), "480p")
        self.assertEqual(win.runtime_box.currentData(), 3600)

        # Non-editable done task hides advanced toggle & panel.
        p.tasks["800"].phase = "done"
        win.render()
        W.QApplication.instance().processEvents()
        self.assertFalse(win.advanced_toggle.isVisible())
        self.assertFalse(win.advanced_panel.isVisible())

        # L1: Single secondary-only camera must NOT claim dual-camera, and non-live archive hint says archive.
        ep_sub_only = _make_ep("803", live=True, title="仅副机位直播", cameras=("sub",))
        ep_archive_cam = _make_ep("804", live=False, title="回放双机位", start=NOW - 7200, end=NOW - 3600, cameras=("main", "sub"))
        p_l1 = Planner(self.root / "plan_l1.json")
        p_l1.update([ep_sub_only], NOW)
        p_l1.add_manual_episode(ep_archive_cam, mode="vod", now=NOW)
        win_l1 = self._window(p_l1, offline=True)
        win_l1.show()
        W.QApplication.instance().processEvents()
        l1_states = {k: vals[2] for k, vals, _n in win_l1.rows}
        self.assertNotIn("双机位", l1_states["803"])
        idx_803 = next(i for i, (k, _v, _n) in enumerate(win_l1.rows) if k == "803")
        win_l1.table.setCurrentCell(idx_803, 1)
        win_l1.select(idx_803)
        W.QApplication.instance().processEvents()
        self.assertTrue(win_l1.cameras_hint.isVisible())
        self.assertIn("sub", win_l1.cameras_hint.text())
        self.assertNotIn("双机位", win_l1.cameras_hint.text())
        win_l1.switch(1)
        idx_804 = next(i for i, (k, _v, _n) in enumerate(win_l1.rows) if k == "804")
        win_l1.table.setCurrentCell(idx_804, 1)
        win_l1.select(idx_804)
        W.QApplication.instance().processEvents()
        self.assertIn("回放", win_l1.cameras_hint.text())

        # Duplicate camera names ("main", "main") must be deduplicated and NOT claim dual-camera.
        ep_dup = _make_ep("805", live=True, title="重复机位名", cameras=("main", "main"))
        p_dup = Planner(self.root / "plan_dup_cam.json")
        p_dup.add_manual_episode(ep_dup, mode="live", now=NOW)
        win_dup = self._window(p_dup, offline=True)
        win_dup.show()
        W.QApplication.instance().processEvents()
        self.assertIn("仅主机位", win_dup.cameras_hint.text())
        self.assertNotIn("双机位", win_dup.cameras_hint.text())

    def test_inspector_h2_async_cancel_m4_custom_quality_and_m5_unsaved_drafts(self):
        from PySide6 import QtWidgets as W

        # H2: Main (live, 720p/7200) + Secondary (wait, 360p/1800).
        # After main finishes async cancel, Inspector MUST resync to secondary (360p/1800),
        # so saving does NOT overwrite secondary with cancelled main's 720p/7200!
        p_h2 = Planner(self.root / "plan_h2_ui.json")
        ep = _make_ep("900", live=True, title="异步取消测试", cameras=("main", "sub"))
        p_h2.update([ep], NOW)
        p_h2.book("900", cameras="main", quality="720p", max_runtime_s=7200)
        self.assertEqual(p_h2.tick(NOW, 1), [("live", "900")])
        p_h2.book("900", cameras="both", quality="360p", max_runtime_s=1800)
        win = self._window(p_h2, offline=True)
        win.show()
        W.QApplication.instance().processEvents()
        self.assertEqual(win.quality_box.currentData(), "720p")
        self.assertEqual(win.runtime_box.currentData(), 7200)

        p_h2.cancel("900")
        p_h2.finish("900", Result("INTERRUPTED", "停止"), NOW + 5)
        win.render()
        W.QApplication.instance().processEvents()
        self.assertEqual(win.quality_box.currentData(), "360p")
        self.assertEqual(win.runtime_box.currentData(), 1800)
        win.book_btn.click()
        W.QApplication.instance().processEvents()
        self.assertEqual(p_h2.tasks["900::secondary"].quality, "360p")
        self.assertEqual(p_h2.tasks["900::secondary"].max_runtime_s, 1800)

        # M4 + M5: Task with custom quality "240p" and 5400s preserves "240p" on save;
        # unsaved edits (480p / 3600s) survive partial cancel of waiting secondary AND switching episodes.
        p_m = Planner(self.root / "plan_m45_ui.json")
        ep1 = _make_ep("901", live=True, title="编辑场次", cameras=("main", "sub"))
        ep2 = _make_ep("902", live=True, title="其他场次", cameras=("main",))
        p_m.update([ep1, ep2], NOW)
        p_m.book("901", cameras="both", quality="240p", max_runtime_s=5400)
        win_m = self._window(p_m, offline=True)
        win_m.show()
        W.QApplication.instance().processEvents()
        idx_901 = next(i for i, (k, _v, _n) in enumerate(win_m.rows) if k == "901")
        idx_902 = next(i for i, (k, _v, _n) in enumerate(win_m.rows) if k == "902")
        win_m.table.setCurrentCell(idx_901, 1)
        win_m.select(idx_901)
        W.QApplication.instance().processEvents()
        self.assertEqual(win_m.quality_box.currentData(), "240p")
        self.assertEqual(win_m.runtime_box.currentData(), 5400)
        win_m.book_btn.click()
        W.QApplication.instance().processEvents()
        self.assertEqual(p_m.tasks["901"].quality, "240p")
        self.assertEqual(p_m.tasks["901"].max_runtime_s, 5400)

        # Unsaved edit to 480p / 3600s
        q_vals = [win_m.quality_box.itemData(i) for i in range(win_m.quality_box.count())]
        rt_vals = [win_m.runtime_box.itemData(i) for i in range(win_m.runtime_box.count())]
        win_m.quality_box.setCurrentIndex(q_vals.index("480p"))
        win_m.runtime_box.setCurrentIndex(rt_vals.index(3600))
        W.QApplication.instance().processEvents()

        # Switch to 902 and back to 901 -> unsaved draft preserved AND saved custom 240p/5400s remain selectable!
        win_m.table.setCurrentCell(idx_902, 1)
        win_m.select(idx_902)
        win_m.table.setCurrentCell(idx_901, 1)
        win_m.select(idx_901)
        W.QApplication.instance().processEvents()
        self.assertEqual(win_m.quality_box.currentData(), "480p")
        self.assertEqual(win_m.runtime_box.currentData(), 3600)
        self.assertGreaterEqual(win_m.quality_box.findData("240p"), 0)
        self.assertGreaterEqual(win_m.runtime_box.findData(5400), 0)

        # Changing quality alone back to None refreshes advanced_toggle title when runtime is also None.
        win_m.runtime_box.setCurrentIndex(0)
        self.assertIn("已自定义", win_m.advanced_toggle.text())
        win_m.quality_box.setCurrentIndex(0)
        self.assertNotIn("已自定义", win_m.advanced_toggle.text())
        self.assertIn("画质 / 时长", win_m.advanced_toggle.text())
        # Restore unsaved 480p / 3600s before partial cancel test.
        q_vals = [win_m.quality_box.itemData(i) for i in range(win_m.quality_box.count())]
        rt_vals = [win_m.runtime_box.itemData(i) for i in range(win_m.runtime_box.count())]
        win_m.quality_box.setCurrentIndex(q_vals.index("480p"))
        win_m.runtime_box.setCurrentIndex(rt_vals.index(3600))
        W.QApplication.instance().processEvents()

        # Partial cancel of waiting secondary -> camera syncs to main, unsaved 480p/3600s preserved!
        sec = p_m.tasks["901::secondary"]
        with patch.object(W.QMessageBox, "question", return_value=W.QMessageBox.Yes):
            win_m._confirm_cancel_tasks([("901::secondary", sec.version, sec.phase, "副机位")])
        W.QApplication.instance().processEvents()
        self.assertEqual(win_m.camera_box.currentIndex(), 0)
        self.assertEqual(win_m.quality_box.currentData(), "480p")
        self.assertEqual(win_m.runtime_box.currentData(), 3600)


if __name__ == "__main__":
    unittest.main()
