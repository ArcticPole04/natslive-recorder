"""Batch 2B: delayed runtime exit cleanup (H-05), cancel/complete race (H-06),
and long live reconnect based on fresh on-air facts (H-03)."""

from __future__ import annotations

import dataclasses
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from desktop.core import Episode, Planner, Result
from desktop.runtime import Runtime
from tests._qt_helpers import destroy_window

ROOT = Path(__file__).resolve().parents[1]
NOW = 1800000000


def episode(eid: str = "18326", **changes) -> Episode:
    value = Episode(
        eid,
        "#32 coming soon",
        "ピリッとやぶちゃん飯",
        "薮島朱音",
        "辛いもの好きのやぶちゃん",
        NOW,
        NOW + 3600,
    )
    return dataclasses.replace(value, **changes)


class RuntimeExitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_runtime_shutdown_is_idempotent_and_stops_worker(self):
        p = Planner(self.root / "plan.json")
        p.update([episode(live=True)], NOW)
        p.book("18326")
        meter = Mock()
        meter.measure.return_value = (1, "空闲")
        power = Mock()
        rt = Runtime(p, {}, None, power, meter)
        rt.next_fetch = NOW + 100000
        rt.next_meta = NOW + 100000
        started = threading.Event()
        seen = []

        def fake_record(ep, kind, limit, stop, cfg, client, progress=None):
            seen.append(threading.current_thread())
            started.set()
            stop.wait(2)
            return Result("INTERRUPTED", "stopped")

        with patch("desktop.runtime.record", fake_record):
            rt.step(NOW)
            self.assertTrue(started.wait(2))
        worker = seen[0]
        rt.shutdown()
        rt.shutdown()
        rt.shutdown()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(rt.closing)
        self.assertTrue(rt.running["18326"].is_set())
        power.close.assert_called_once_with()

    def test_window_quit_and_exit_handler_release_current_runtime_once(self):
        from PySide6.QtWidgets import QApplication

        from desktop.window import Window

        app = QApplication.instance() or QApplication([])
        p = Planner(self.root / "plan.json")
        power = Mock()
        rt = Runtime(p, {}, None, power, Mock())
        window = Window(p, offline=True)
        self.addCleanup(destroy_window, window)
        self.addCleanup(app.processEvents)
        window.runtime = rt
        with patch(
            "desktop.window.W",
            SimpleNamespace(QApplication=SimpleNamespace(quit=Mock())),
        ):
            window.quit_app()
            self.assertTrue(window.quitting)
            window.shutdown_runtime()
        window.runtime.shutdown()
        power.close.assert_called_once_with()

    def test_main_registers_dynamic_exit_handler_for_lazy_runtime(self):
        from PySide6.QtWidgets import QApplication

        from desktop import app as app_module
        from desktop.window import Window

        qapp = QApplication.instance() or QApplication([])
        self.addCleanup(qapp.processEvents)
        power = Mock()
        state = {}

        class FakeWindow(Window):
            def __init__(self, planner, offline=False):
                self.p = planner
                self.offline = offline
                self.runtime = None
                self.tray = None
                self.shown = False
                self.restore_calls = 0
                state["window"] = self

            def show(self):
                self.shown = True

            def restore(self):
                self.restore_calls += 1

            def shutdown_runtime(self):
                if self.runtime is not None:
                    self.runtime.shutdown()

        class Signal:
            def __init__(self):
                self.slots = []

            def connect(self, slot):
                self.slots.append(slot)

        class FakeApp:
            def __init__(self, argv):
                self.aboutToQuit = Signal()
                self.exec_calls = 0

            def setApplicationName(self, value):
                pass

            def setStyle(self, value):
                pass

            def setQuitOnLastWindowClosed(self, value):
                pass

            def exec(self):
                self.exec_calls += 1
                window = state["window"]
                window.runtime = Runtime(window.p, {}, None, power, Mock())
                return 0

        fake_app = FakeApp([])
        guard = Mock()
        guard.acquire.return_value = True
        with patch.object(app_module, "W", SimpleNamespace(QApplication=lambda argv: fake_app)), patch.object(
            app_module,
            "C",
            SimpleNamespace(
                QStandardPaths=SimpleNamespace(
                    AppLocalDataLocation=1,
                    writableLocation=lambda key: str(self.root),
                )
            ),
        ), patch.object(app_module, "Instance", return_value=guard), patch.object(
            app_module, "Window", FakeWindow
        ):
            self.assertEqual(app_module.main(["--tray"]), 0)
        window = state["window"]
        self.assertTrue(window.shown)
        self.assertIsNotNone(window.runtime)
        self.assertEqual(len(fake_app.aboutToQuit.slots), 1)
        for slot in fake_app.aboutToQuit.slots:
            slot()
            slot()
        power.close.assert_called_once_with()


class CancelConfirmationTests(unittest.TestCase):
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
        self.p.update([episode(live=True)], NOW)
        self.p.book("18326")

    def test_completion_during_confirmation_is_not_overwritten(self):
        from PySide6.QtWidgets import QMessageBox

        from desktop.window import Window

        meter = Mock()
        meter.measure.return_value = (2, "空闲")
        rt = Runtime(self.p, {}, None, Mock(), meter)
        rt.next_fetch = NOW + 100000
        rt.next_meta = NOW + 100000
        with patch("desktop.runtime.background"):
            rt.step(NOW)
        self.assertIn("18326", rt.running)
        w = Window(self.p, offline=True)
        self.addCleanup(destroy_window, w)
        w.runtime = rt
        w.search.setText("薮岛朱音")
        self.app.processEvents()
        self.assertEqual(w.key, "18326")

        def during(*args, **kwargs):
            rt.events.put(
                ("finish", "18326", Result("VERIFIED", "归档已核验", "live.ts"))
            )
            w.pulse()
            self.assertEqual(self.p.tasks["18326"].phase, "done")
            self.assertNotIn("18326", rt.running)
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=during):
            w.cancel_btn.click()
            self.app.processEvents()

        task = self.p.tasks["18326"]
        self.assertEqual(task.phase, "done")
        self.assertEqual(task.files, ["live.ts"])
        persisted = Planner(self.path).tasks["18326"]
        self.assertEqual(persisted.phase, "done")
        self.assertEqual(persisted.files, ["live.ts"])

    def test_cancel_then_rebook_rejects_stale_confirmation(self):
        from PySide6.QtWidgets import QMessageBox

        from desktop.window import Window

        w = Window(self.p, offline=True)
        self.addCleanup(destroy_window, w)
        w.search.setText("薮岛朱音")
        self.app.processEvents()
        self.assertEqual(w.key, "18326")

        def cancel_and_rebook(*args, **kwargs):
            self.p.cancel("18326")
            self.p.book("18326")
            self.assertEqual(self.p.tasks["18326"].phase, "wait")
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=cancel_and_rebook):
            w.cancel_btn.click()
            self.app.processEvents()
        self.assertEqual(self.p.tasks["18326"].phase, "wait")

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            w.cancel_btn.click()
            self.app.processEvents()
        self.assertEqual(self.p.tasks["18326"].phase, "cancelled")
        self.assertEqual(Planner(self.path).tasks["18326"].phase, "cancelled")


class LongLiveReconnectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.counter = 0

    def planner(self, replay: str = "unknown") -> Planner:
        self.counter += 1
        p = Planner(self.root / f"plan-{self.counter}.json")
        p.update([episode(live=True)], NOW)
        p.book("18326", replay=replay)
        return p

    def test_still_live_reconnects_on_interrupt_and_preempt_at_any_estimate(self):
        for mode in ("interrupted", "preempt"):
            for when in (NOW + 3599, NOW + 3600, NOW + 3601, NOW + 5400):
                with self.subTest(mode=mode, when=when - NOW):
                    p = self.planner()
                    self.assertEqual(p.tick(NOW, 1), [("live", "18326")])
                    p.update([episode(live=True)], when)
                    if mode == "preempt":
                        p.tasks["18326"].stopping = "preempt"
                        p.save()
                    p.finish("18326", Result("INTERRUPTED"), when)
                    task = p.tasks["18326"]
                    self.assertEqual(task.phase, "wait")
                    self.assertEqual(task.retries, 1)
                    self.assertEqual(task.after, when + 5)
                    self.assertEqual(p.tick(when + 5, 1), [("live", "18326")])
                    self.assertEqual(p.tasks["18326"].phase, "live")
                    self.assertEqual(p.tasks["18326"].retries, 1)

    def test_confirmed_end_uses_replay_policy_before_at_after_estimate(self):
        for when in (NOW + 100, NOW + 3600, NOW + 3700):
            for replay, expected in (
                ("yes", "backup"),
                ("unknown", "review"),
                ("no", "failed"),
            ):
                with self.subTest(when=when - NOW, replay=replay):
                    p = self.planner(replay=replay)
                    self.assertEqual(p.tick(NOW, 1), [("live", "18326")])
                    p.update([], when)
                    p.finish("18326", Result("INTERRUPTED"), when)
                    task = p.tasks["18326"]
                    self.assertEqual(task.phase, expected)
                    self.assertEqual(task.retries, 0)
                    actions = p.tick(when, 1)
                    if replay == "yes":
                        self.assertEqual(task.phase, "vod")
                        self.assertEqual(actions, [("vod", "18326")])
                    else:
                        self.assertEqual(actions, [])
                        self.assertEqual(p.tasks["18326"].phase, expected)

    def test_confirmed_end_after_interruption_routes_replay(self):
        for when in (NOW + 100, NOW + 3600, NOW + 3700):
            for replay, expected in (
                ("yes", "vod"),
                ("unknown", "review"),
                ("no", "failed"),
            ):
                with self.subTest(when=when - NOW, replay=replay):
                    p = self.planner(replay=replay)
                    self.assertEqual(p.tick(NOW, 1), [("live", "18326")])
                    p.finish("18326", Result("INTERRUPTED"), when)
                    self.assertEqual(p.tasks["18326"].phase, "wait")
                    p.update([], when)
                    actions = p.tick(when, 1)
                    if replay == "yes":
                        self.assertEqual(actions, [("vod", "18326")])
                    else:
                        self.assertEqual(actions, [])
                    self.assertEqual(p.tasks["18326"].phase, expected)

    def test_stale_schedule_is_unknown_not_ended(self):
        p = self.planner(replay="yes")
        self.assertEqual(p.tick(NOW, 1), [("live", "18326")])
        when = NOW + 3700
        p.finish("18326", Result("INTERRUPTED"), when)
        task = p.tasks["18326"]
        self.assertEqual(task.phase, "wait")
        self.assertEqual(task.retries, 1)
        self.assertEqual(p.tick(when + 5, 1), [])
        p.update([episode(live=True)], when + 10)
        self.assertEqual(p.tick(when + 15, 1), [("live", "18326")])
        self.assertEqual(p.tasks["18326"].phase, "live")

    def test_live_retries_remain_bounded_after_estimate(self):
        p = self.planner()
        self.assertEqual(p.tick(NOW, 1), [("live", "18326")])
        starts = 1
        last_when = NOW
        for i in range(4):
            last_when = NOW + 3700 + i * 20
            p.update([episode(live=True)], last_when)
            p.finish("18326", Result("INTERRUPTED"), last_when)
            if i < 3:
                task = p.tasks["18326"]
                self.assertEqual(task.phase, "wait")
                self.assertGreater(task.after, last_when)
                self.assertEqual(p.tick(task.after, 1), [("live", "18326")])
                starts += 1
        self.assertEqual(starts, 4)
        self.assertEqual(p.tasks["18326"].phase, "review")
        self.assertEqual(p.tick(last_when + 5, 1), [])

    def test_restart_recovery_prefers_live_after_estimate(self):
        p = self.planner()
        self.assertEqual(p.tick(NOW, 1), [("live", "18326")])
        restarted = Planner(p.path)
        self.assertEqual(restarted.tasks["18326"].phase, "wait")
        when = NOW + 5400
        restarted.update([episode(live=True)], when)
        self.assertEqual(restarted.tick(when, 1), [("live", "18326")])
        self.assertEqual(restarted.tasks["18326"].phase, "live")


if __name__ == "__main__":
    unittest.main()
