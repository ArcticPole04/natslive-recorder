"""Batch 2A: transactional planner saves (F-02), runtime event persistence (H-02),
and plan-file recovery / UI save-failure handling (H-07)."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from desktop.core import Episode, Planner, Result
from desktop.runtime import Runtime
from tests._qt_helpers import destroy_window

ROOT = Path(__file__).resolve().parents[1]
NOW = 1800000000


def show(eid="18326", **changes):
    e = Episode(
        eid,
        "#32 coming soon",
        "ピリッとやぶちゃん飯",
        "薮島朱音",
        "辛いもの好きのやぶちゃん",
        NOW,
        NOW + 3600,
    )
    return dataclasses.replace(e, **changes)


def read_plan(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class PlannerSaveFailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "plan.json"
        self.p = Planner(self.path)
        self.a = show(live=True)
        self.p.update([self.a], NOW)

    def test_start_save_failure_rolls_back_and_replays_once(self):
        p = self.p
        p.book("18326")
        with patch.object(p, "save", side_effect=OSError("disk full")):
            for _ in range(3):
                with self.assertRaises(OSError):
                    p.tick(NOW, 1)
                self.assertEqual(p.tasks["18326"].phase, "wait")
                self.assertEqual(read_plan(self.path)["tasks"]["18326"]["phase"], "wait")
        self.assertEqual(p.tick(NOW, 1), [("live", "18326")])
        self.assertEqual(p.tasks["18326"].phase, "live")
        self.assertEqual(read_plan(self.path)["tasks"]["18326"]["phase"], "live")
        self.assertEqual(p.tick(NOW + 1, 1), [])

    def test_exit_before_recovery_leaves_persisted_wait_state(self):
        p = self.p
        p.book("18326")
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.tick(NOW, 1)
        self.assertEqual(read_plan(self.path)["tasks"]["18326"]["phase"], "wait")
        p2 = Planner(self.path)
        self.assertEqual(p2.tasks["18326"].phase, "wait")
        p2.update([self.a], NOW)
        self.assertEqual(p2.tick(NOW, 1), [("live", "18326")])

    def test_stop_save_failure_keeps_cancel_intent_and_replays(self):
        p = self.p
        p.book("18326")
        p.tick(NOW, 1)
        p.cancel("18326")
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.tick(NOW + 1, 1)
        self.assertEqual(p.tasks["18326"].phase, "live")
        self.assertEqual(p.tasks["18326"].stopping, "cancel")
        self.assertEqual(read_plan(self.path)["tasks"]["18326"]["stopping"], "cancel")
        self.assertEqual(p.tick(NOW + 2, 1), [("stop", "18326")])
        self.assertEqual(p.tasks["18326"].stopping, "cancel_sent")
        self.assertEqual(p.tick(NOW + 3, 1), [])

    def test_preempt_save_failure_does_not_apply_stop(self):
        p = self.p
        p.update([show("1", live=True), show("2", live=True)], NOW)
        p.book("1", False, "no")
        p.book("2", True, "unknown")
        p.tasks["1"].phase = "vod"
        p.save()
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.tick(NOW + 1, 1)
        self.assertEqual(p.tasks["1"].stopping, "")
        self.assertEqual(p.tasks["2"].phase, "wait")
        self.assertEqual(p.tick(NOW + 1, 1), [("stop", "1")])
        self.assertEqual(p.tasks["1"].stopping, "preempt")

    def test_book_and_settings_save_failures_roll_back_memory(self):
        p = self.p
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.book("18326")
        self.assertNotIn("18326", p.tasks)
        self.assertNotIn("18326", read_plan(self.path)["tasks"])
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.update_settings(True, ["new"])
        self.assertFalse(p.stay)
        self.assertEqual(p.follows, [])
        self.assertFalse(read_plan(self.path)["stay"])
        p.update_settings(True, ["new"])
        self.assertTrue(read_plan(self.path)["stay"])
        self.assertEqual(read_plan(self.path)["follows"], ["new"])


class RuntimeSaveFailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "plan.json"
        self.p = Planner(self.path)
        self.a = show(live=True)
        self.p.update([self.a], NOW)
        self.meter = Mock()
        self.meter.measure.return_value = (2, "空闲")
        self.rt = Runtime(self.p, {}, None, Mock(), self.meter)
        self.rt.next_fetch = NOW + 100000
        self.rt.next_meta = NOW + 100000

    def test_schedule_save_failure_keeps_event_and_throttles_fetch(self):
        new = show("2", live=True)
        self.rt.pending = True
        self.rt.request_at = NOW - 2
        self.rt.events.put(("schedule", "", [self.a, new]))
        with patch.object(self.p, "save", side_effect=OSError("disk full")), patch(
            "desktop.runtime.background"
        ) as bg:
            for i in range(4):
                with self.assertRaises(OSError):
                    self.rt.step(NOW + i)
                self.assertTrue(self.rt.pending)
            self.assertEqual(bg.call_count, 0)
            self.assertNotIn("2", self.p.episodes)
        with patch("desktop.runtime.background") as bg:
            self.rt.step(NOW + 5)
        self.assertIn("2", self.p.episodes)
        self.assertFalse(self.rt.pending)
        self.assertEqual(self.rt.next_fetch, NOW + 5 + 120)
        self.assertEqual(read_plan(self.path)["episodes"]["2"]["eid"], "2")
        self.assertEqual(bg.call_count, 0)
        with patch("desktop.runtime.background") as bg:
            for i in range(1, 10):
                self.rt.step(NOW + 5 + i)
            self.assertEqual(bg.call_count, 0)

    def test_finish_save_failure_retains_running_and_result_until_recovery(self):
        p = self.p
        p.book("18326")
        with patch("desktop.runtime.background"):
            self.rt.step(NOW)
        self.assertIn("18326", self.rt.running)
        self.assertEqual(p.tasks["18326"].phase, "live")
        self.rt.events.put(("finish", "18326", Result("VERIFIED", "ok", "x.ts")))
        with patch.object(p, "save", side_effect=OSError("disk full")):
            for i in range(3):
                with self.assertRaises(OSError):
                    self.rt.step(NOW + 1 + i)
                self.assertIn("18326", self.rt.running)
                self.assertEqual(p.tasks["18326"].phase, "live")
                self.assertEqual(read_plan(self.path)["tasks"]["18326"]["phase"], "live")
        self.rt.step(NOW + 10)
        self.assertNotIn("18326", self.rt.running)
        self.assertEqual(p.tasks["18326"].phase, "done")
        self.assertEqual(read_plan(self.path)["tasks"]["18326"]["phase"], "done")


class PlanRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_corrupt_and_truncated_plan_preserved_then_recovered(self):
        samples = (
            b'{"episodes": {',
            b"[1, 2, 3]",
            b'{"tasks": "not-an-object"}',
            b"\xff\xfe\x00",
        )
        for i, raw in enumerate(samples):
            with self.subTest(sample=raw):
                path = self.root / f"plan{i}.json"
                path.write_bytes(raw)
                p = Planner(path)
                self.assertTrue(p.recovery_needed)
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(p.episodes, {})
                self.assertEqual(p.tasks, {})
                backup = p.backup_corrupt_plan()
                self.assertTrue(backup.is_file())
                self.assertEqual(backup.read_bytes(), raw)
                self.assertFalse(p.recovery_needed)
                self.assertEqual(read_plan(path)["tasks"], {})
                p2 = Planner(path)
                p2.update([show(live=True)], NOW)
                p2.book("18326")
                self.assertEqual(p2.tick(NOW, 1), [("live", "18326")])

    def test_read_only_plan_loads_and_failed_book_keeps_original(self):
        path = self.root / "readonly.json"
        p = Planner(path)
        p.update([show(live=True)], NOW)
        raw = path.read_bytes()
        os.chmod(path, stat.S_IREAD)
        self.addCleanup(lambda: os.chmod(path, stat.S_IWRITE | stat.S_IREAD))
        p2 = Planner(path)
        self.assertFalse(p2.recovery_needed)
        with self.assertRaises(OSError):
            p2.book("18326")
        self.assertNotIn("18326", p2.tasks)
        self.assertEqual(path.read_bytes(), raw)


class WindowErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "plan.json"
        self.p = Planner(self.path)
        self.p.update([show(live=True)], NOW)

    def test_book_save_failure_is_visible_and_not_successful(self):
        from desktop.window import Window

        w = Window(self.p, offline=True)
        self.addCleanup(destroy_window, w)
        w.search.setText("薮岛朱音")
        self.app.processEvents()
        self.assertEqual(w.table.rowCount(), 1)
        with patch.object(self.p, "save", side_effect=OSError("disk full")):
            w.book_btn.click()
            self.app.processEvents()
        self.assertIn("保存失败", w.status.text())
        self.assertNotIn("18326", self.p.tasks)
        self.assertNotIn("18326", read_plan(self.path)["tasks"])

    def test_cancel_save_failure_is_visible_and_keeps_task(self):
        from PySide6.QtWidgets import QMessageBox

        from desktop.window import Window

        self.p.book("18326")
        w = Window(self.p, offline=True)
        self.addCleanup(destroy_window, w)
        w.search.setText("薮岛朱音")
        self.app.processEvents()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), patch.object(
            self.p, "save", side_effect=OSError("disk full")
        ):
            w.cancel_btn.click()
            self.app.processEvents()
        self.assertIn("保存失败", w.status.text())
        self.assertEqual(self.p.tasks["18326"].phase, "wait")
        self.assertEqual(read_plan(self.path)["tasks"]["18326"]["phase"], "wait")

    def test_corrupt_plan_exposes_recovery_button(self):
        from desktop.window import Window

        raw = b'{"episodes": {'
        path = self.root / "corrupt.json"
        path.write_bytes(raw)
        p = Planner(path)
        w = Window(p, offline=True)
        self.addCleanup(destroy_window, w)
        self.assertFalse(w.recover_btn.isHidden())
        w.recover_btn.click()
        self.app.processEvents()
        self.assertFalse(p.recovery_needed)
        self.assertTrue(w.recover_btn.isHidden())
        backups = list(self.root.glob("corrupt.json.corrupt-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), raw)
        self.assertEqual(read_plan(path)["tasks"], {})
        self.assertIn("已备份", w.status.text())


@unittest.skipUnless(os.name == "nt", "Windows launcher")
class LauncherErrorTests(unittest.TestCase):
    def test_startup_error_message_mentions_plan_file(self):
        spec = importlib.util.spec_from_file_location(
            "natslive_launcher_batch2_test", ROOT / "NATSLIVE.pyw"
        )
        self.assertIsNotNone(spec)
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        box = Mock(return_value=0)
        with patch("desktop.app.main", side_effect=PermissionError("denied")), patch.object(
            launcher.ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(MessageBoxW=box))
        ):
            self.assertEqual(launcher.launch(), 1)
        self.assertEqual(box.call_count, 1)
        message = box.call_args.args[1]
        self.assertIn("plan.json", message)
        self.assertIn("PermissionError", message)


if __name__ == "__main__":
    unittest.main()
