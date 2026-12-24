"""Desktop acceptance: synthetic schedule, real loopback media, no system changes."""

import dataclasses
import hashlib
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tests._qt_helpers import destroy_window
from tests._tiers import slow_integration

from desktop.core import Episode, Planner, Result, capacity, match, power_plan
from desktop.engine import record
from desktop.source import enrich, extract, parse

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


class Isolated(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.db = self.root / "plan.json"
        self.p = Planner(self.db)
        self.a = show(live=True)
        self.p.update([self.a], NOW)


class Business(Isolated):
    def test_cross_script_works_on_guest(self):
        self.assertEqual(match(show(cast="大熊和奏/薮島 朱音"), "薮岛朱音"), "cast")
        self.assertFalse(match(show(), "    "))
        self.assertEqual(
            match(show(cast="嘉賓", description="ゲスト 薮島朱音"), "薮岛朱音"),
            "mention",
        )

    def test_notice_no_booking(self):
        self.p.follow("薮岛朱音")
        ep = show("2", cast="", description="ゲスト：薮島朱音")
        for t in (NOW, NOW + 5):
            self.p.update([ep], t)
        found = [n for n in self.p.notices if n["eid"] == "2"]
        self.assertEqual(len(found), 1)
        self.assertIn("待确认", found[0]["title"])
        self.assertIn("ゲスト：薮島朱音", found[0]["body"])
        self.assertFalse(self.p.tasks)
        self.p.read_all()
        self.assertTrue(all(n["read"] for n in Planner(self.db).notices))

    def test_schedule_and_login(self):
        self.p.update([show()], NOW)
        self.p.book("18326", True, "unknown")
        self.p.update([show(start=NOW + 1800)], NOW)
        p = Planner(self.db)
        self.assertEqual(p.episodes["18326"].start, NOW + 1800)
        self.assertEqual(p.tick(NOW + 1810, 1), [])
        p.update([self.a], NOW + 1900)
        self.assertEqual(p.tick(NOW + 1900, 1), [("live", "18326")])
        self.assertEqual(p.tick(NOW + 1901, 2), [])
        p = Planner(self.db)
        self.assertFalse(p.tick(NOW + 1903, 2))
        p.update([self.a], NOW + 1904)
        self.assertEqual(p.tick(NOW + 1904, 1), [("live", "18326")])

    @staticmethod
    def saved_manual_replay(p: Planner) -> bool:
        import json

        return json.loads(p.path.read_text(encoding="utf-8"))["tasks"]["18326"]["manual_replay"]

    def test_unknown_loss_requires_explicit_action(self):
        for state in ("PARTIAL", "FATAL", "MISSED"):
            with self.subTest(state=state):
                p = Planner(self.root / f"{state}.json")
                p.update([self.a], NOW)
                p.book("18326")
                if state != "MISSED":
                    self.assertEqual(p.tick(NOW, 1), [("live", "18326")])
                    p.finish("18326", Result(state, file="live.ts"), NOW + 3601)
                p.update([], NOW + 4000)
                self.assertEqual(p.tick(NOW + 4000, 1), [])
                self.assertEqual(p.tasks["18326"].phase, "review")
                p.retry("18326")
                p = Planner(p.path)
                self.assertFalse(p.tick(NOW + 4001, 1))
                p.update([], NOW + 4002)
                self.assertEqual(p.tick(NOW + 4002, 1), [("vod", "18326")])
                p.finish("18326", Result("FATAL"), NOW + 4003)
                p.update([], NOW + 5000)
                self.assertFalse(p.tick(NOW + 5000, 1))
                self.assertFalse(self.saved_manual_replay(p))

        for outcome in ("BUSY", "preempt", "cancel", "VERIFIED", "cancel_before_start"):
            with self.subTest(outcome=outcome):
                p = Planner(self.root / f"manual-{outcome}.json")
                p.update([self.a], NOW)
                p.book("18326")
                p.update([], NOW + 4000)
                self.assertFalse(p.tick(NOW + 4000, 1))
                p.retry("18326")
                self.assertTrue(p.tasks["18326"].manual_replay)
                if outcome == "cancel_before_start":
                    p.cancel("18326")
                else:
                    self.assertEqual(p.tick(NOW + 4001, 1), [("vod", "18326")])
                    if outcome == "cancel":
                        p.cancel("18326")
                        self.assertFalse(self.saved_manual_replay(p))
                    elif outcome == "preempt":
                        p.tasks["18326"].stopping = "preempt"
                    result = "INTERRUPTED" if outcome in ("preempt", "cancel") else outcome
                    p.finish("18326", Result(result), NOW + 4002)
                retrying = outcome in ("BUSY", "preempt")
                self.assertIs(self.saved_manual_replay(p), retrying)
                self.assertEqual(p.tick(NOW + 4017, 1), [("vod", "18326")] if retrying else [])

    def test_restart_waits_for_fresh_schedule_and_resumes_live_first(self):
        for replay, expected in (("unknown", "review"), ("no", "failed")):
            for live in (True, False):
                with self.subTest(replay=replay, live=live):
                    p = Planner(self.root / f"resume-{replay}-{live}.json")
                    p.update([self.a], NOW)
                    p.book("18326", replay=replay)
                    p.update([], NOW + 4000)
                    self.assertFalse(p.tick(NOW + 4000, 1))
                    p.retry("18326")
                    self.assertTrue(p.tasks["18326"].manual_replay)
                    p = Planner(p.path)
                    p.update([show(live=live)], NOW + 4001)
                    actions = p.tick(NOW + 4001, 1)
                    self.assertEqual(actions, [("live", "18326")] if live else [])
                    saved_flag = self.saved_manual_replay(p)
                    if live:
                        p.finish("18326", Result("PARTIAL"), NOW + 4002)
                    p.update([], NOW + 4003)
                    self.assertEqual(p.tick(NOW + 4003, 1), [])
                    self.assertEqual(p.tasks["18326"].phase, expected)
                    self.assertIs(saved_flag, False)

        p = self.p
        p.book("18326", replay="yes")
        p.update([], NOW + 4000)
        self.assertEqual(p.tick(NOW + 4000, 1), [("vod", "18326")])
        p = Planner(self.db)
        self.assertEqual(p.tick(NOW + 4001, 1), [])
        p.update([show(start=NOW + 4010)], NOW + 4002)
        self.assertEqual(p.tick(NOW + 4002, 1), [])
        p.update([self.a], NOW + 4012)
        self.assertEqual(p.tick(NOW + 4012, 1), [("live", "18326")])
        p.finish("18326", Result("PARTIAL", file="partial.ts"), NOW + 4020)
        p.update([], NOW + 4030)
        self.assertFalse(p.tick(NOW + 4120, 1))
        p.update([], NOW + 4121)
        self.assertEqual(p.tick(NOW + 4121, 1), [("vod", "18326")])

    def test_old_unknown_backup_is_not_user_consent(self):
        self.p.book("18326")
        self.p.tasks["18326"].phase = "backup"
        self.p.save()
        p = Planner(self.db)
        p.update([], NOW + 5000)
        self.assertFalse(p.tick(NOW + 5000, 1))
        self.assertEqual(p.tasks["18326"].phase, "review")

    def test_malformed_page_is_not_an_empty_schedule(self):
        for invalid in ({}, "", None):
            with self.subTest(edges=invalid), self.assertRaises(ValueError):
                parse({"onAirEpisodes": {"edges": invalid}, "scheduledEpisodes": {"edges": []}})

    def test_confirmed_loss_keeps_both(self):
        self.p.book("18326", replay="yes")
        self.p.tick(NOW, 2)
        self.p.finish("18326", Result("PARTIAL", "丢段", "live.ts"), NOW + 100)
        self.p.update([], NOW + 3700)
        self.assertEqual(self.p.tick(NOW + 3700, 1), [("vod", "18326")])
        self.p.finish("18326", Result("VERIFIED", "已核验", "vod.ts"), NOW + 3710)
        t = Planner(self.db).tasks["18326"]
        self.assertEqual((t.phase, t.files), ("done", ["live.ts", "vod.ts"]))

    def test_ambiguous_no_auto_replay(self):
        self.p.book("18326")
        self.p.tick(NOW, 1)
        self.p.finish("18326", Result("UNKNOWN"), NOW + 3600)
        self.p.update([], NOW + 3800)
        self.assertFalse(self.p.tick(NOW + 3800, 2))
        self.assertEqual(self.p.tasks["18326"].phase, "review")
        self.p.retry("18326")
        self.assertEqual(self.p.tick(NOW + 3800, 2), [("vod", "18326")])

    def test_no_replay_beats_important(self):
        p = self.p
        p.book("18326", True, "yes")
        p.tick(NOW, 1)
        p.update([self.a, show("2", live=True)], NOW + 5)
        p.book("2", False, "no")
        self.assertEqual(p.tick(NOW + 5, 1), [("stop", "18326")])
        self.assertFalse(p.tick(NOW + 6, 1))
        p.finish("18326", Result("INTERRUPTED"), NOW + 7)
        self.assertEqual(p.tick(NOW + 8, 1), [("live", "2")])

    def test_unknown_and_no_capacity_do_not_kill(self):
        p = self.p
        p.book("18326", True, "unknown")
        p.tick(NOW, 1)
        p.update([self.a, show("2", live=True)], NOW + 2)
        p.book("2", True, "yes")
        self.assertFalse(p.tick(NOW + 3, 0))
        self.assertFalse(p.tick(NOW + 4, 1))
        self.assertEqual(p.tick(NOW + 5, 2), [("live", "2")])

    def test_missed_and_retry_bounded(self):
        p = self.p
        p.book("18326", replay="yes")
        attempts = 0
        for i in range(12):
            t = NOW + 4000 + i * 86400
            p.update([], t)
            if p.tick(t, 1):
                attempts += 1
                p.finish("18326", Result("FATAL"), t)
        self.assertEqual(attempts, 6)
        self.assertEqual(p.tasks["18326"].phase, "failed")
        self.assertFalse(p.tick(t + 86400, 1))

    def test_cancel_is_not_a_miss(self):
        p = self.p
        p.book("18326")
        p.tick(NOW, 1)
        p.cancel("18326")
        self.assertEqual(p.tick(NOW + 1, 1), [("stop", "18326")])
        p.finish("18326", Result("INTERRUPTED"), NOW + 3)
        self.assertFalse(p.tick(NOW + 5000, 2))

    def test_load(self):
        self.assertGreater(capacity(2, 20, 30, 100, 0, 100), 2)
        self.assertEqual(capacity(2, 95, 30, 100, 0, 100), 2)
        self.assertEqual(capacity(2, 20, 30, 0.1, 0, 100), 0)
        self.assertEqual(capacity(2, 20, 30, 100, 99, 100), 2)

    def test_power(self):
        self.assertEqual(power_plan([NOW + 600], False, False, NOW), (False, NOW + 300))
        self.assertEqual(power_plan([NOW + 600], False, True, NOW), (True, None))
        self.assertEqual(power_plan([], True, False, NOW), (True, None))
        self.assertEqual(power_plan([], False, False, NOW), (False, None))

    def test_schedule_parser(self):
        data = {
            "scheduledEpisodes": {
                "edges": [
                    {
                        "node": {
                            "id": "RXBpc29kZS0xODI4Ng==",
                            "title": "#32",
                            "startsAt": "2026-12-23T19:00:00+09:00",
                        }
                    }
                ]
            },
            "onAirEpisodes": {"edges": []},
        }
        e = parse(data)[0]
        self.assertEqual(e.eid, "18286")
        html = '<title>薮島朱音「#32」ピリッとやぶちゃん飯 | NATSLIVE</title><a href="/programs/10513"><b>薮島朱音</b><p>ピリッとやぶちゃん飯</p><div>ゲスト登場</div></a>'
        self.assertEqual(enrich(e, extract(html)).cast, "薮島朱音")
        self.assertIn("ゲスト", enrich(e, extract(html)).description)
        data["scheduledEpisodes"]["edges"][0]["node"]["id"] = "../x"
        with self.assertRaises(ValueError):
            parse(data)


class LocalChain(Isolated):
    @slow_integration("4 real Streamlink/VOD + ffmpeg loopback captures")
    def test_real_loopback(self):
        from tests import test_recording as fx

        server = ThreadingHTTPServer(("127.0.0.1", 0), fx.Fixture)
        server.base = f"http://127.0.0.1:{server.server_port}"
        server.manifest = (
            (fx.FIXTURE / "ok.m3u8")
            .read_text()
            .replace(
                "#EXTINF:2.0,\ns0.ts",
                "#EXT-X-PROGRAM-DATE-TIME:" + fx.START + "\n#EXTINF:2.0,\ns0.ts",
            )
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        cfg = {
            "paths": {"media_root": str(self.root / "media")},
            "supervisor": {
                "streamlink_pythonpath": str(fx.SL),
                "n_m3u8dl_exe": str(fx.NM),
                "restart_max": 0,
                "max_runtime_s": 30,
                "startup_timeout_s": 10,
                "stall_timeout_s": 10,
            },
        }
        client = fx.Source(server.base, (fx.START, fx.FINISH))

        def dispatch(p, now):
            [(kind, key)] = p.tick(now, 2)
            out = record(p.episodes[key], kind, 2, threading.Event(), cfg, client)
            p.finish(key, out, now)
            return out

        p = self.p
        p.book("18326")
        result = dispatch(p, NOW)
        self.assertEqual(result.state, "VERIFIED", result)
        ref = hashlib.sha256((fx.FIXTURE / "ok.ts").read_bytes()).hexdigest()
        self.assertEqual(
            hashlib.sha256(Path(result.file).read_bytes()).hexdigest(), ref
        )
        client.bounds = (None, None)
        p.update([show("2", live=True)], NOW)
        p.book("2")
        self.assertEqual(dispatch(p, NOW).state, "UNKNOWN")
        client.bounds = ("2026-12-09T07:59:00+00:00", fx.FINISH)
        p.update([show("3", live=True)], NOW)
        p.book("3", replay="yes")
        self.assertEqual(dispatch(p, NOW).state, "PARTIAL")
        p.update([], NOW + 3700)

        def cmd(*args, **kw):
            return [sys.executable, "-B", str(fx.MOCK), "normal", str(fx.FIXTURE)]

        with patch("recorder.backend.build_nm3u8dl_cmd", cmd):
            final = dispatch(p, NOW + 3700)
        self.assertEqual(final.state, "VERIFIED", final)
        self.assertEqual(len(p.tasks["3"].files), 2)
        self.assertEqual(hashlib.sha256(Path(final.file).read_bytes()).hexdigest(), ref)
        self.assertEqual(Planner(self.db).tasks["2"].phase, "review")
        self.assertTrue(
            all(Path(f).exists() for t in p.tasks.values() for f in t.files)
        )


class Gui(Isolated):
    def test_window(self):
        from PySide6.QtWidgets import QApplication

        from desktop.window import Window

        app = QApplication.instance() or QApplication([])
        w = Window(self.p, offline=True)
        self.addCleanup(destroy_window, w)
        w.show()
        w.search.setText("薮岛朱音")
        app.processEvents()
        self.assertEqual(w.table.rowCount(), 1)
        w.book_btn.click()
        app.processEvents()
        self.assertIn("18326", Planner(self.db).tasks)


class Integration(Isolated):
    def test_cancel_after_restart(self):
        p = self.p
        p.book("18326")
        p.tick(NOW, 1)
        p.cancel("18326")
        p.tick(NOW + 1, 1)
        p = Planner(self.db)
        p.update([self.a], NOW + 2)
        self.assertFalse(p.tick(NOW + 3, 2))

    def test_delayed_schedule_is_not_a_miss(self):
        p = self.p
        p.book("18326")
        p.update([show()], NOW + 4000)
        self.assertFalse(p.tick(NOW + 4000, 1))
        self.assertEqual(p.tasks["18326"].phase, "wait")

    def test_warning_and_no_replay(self):
        p = self.p
        p.book("18326", False, "no")
        p.update([], NOW + 4000)
        self.assertFalse(p.tick(NOW + 4000, 1))
        self.assertEqual(p.tasks["18326"].phase, "failed")

    def test_power_control(self):
        from unittest.mock import Mock

        from desktop.windows import Power

        driver = Mock()
        power = Power(driver)
        power.apply(False, NOW)
        power.apply(False, NOW)
        driver.arm.assert_called_once_with(NOW)
        power.apply(True, None)
        driver.disarm.assert_called_once()
        driver.hold.assert_called_with(True)
        power.close()
        driver.hold.assert_called_with(False)

    def test_runtime(self):
        from unittest.mock import Mock

        from desktop.runtime import Runtime

        p = self.p
        p.book("18326")
        meter = Mock()
        meter.measure.return_value = (2, "空闲")
        power = Mock()
        rt = Runtime(p, {}, None, power, meter)
        rt.next_fetch = NOW + 100
        rt.next_info["18326"] = NOW + 100
        with patch("desktop.runtime.background") as start:
            rt.step(NOW)
            self.assertIn("18326", rt.running)
            self.assertTrue(start.called)
            p.cancel("18326")
            rt.step(NOW + 2)
            self.assertTrue(rt.running["18326"].is_set())
            rt.events.put(("finish", "18326", Result("INTERRUPTED")))
            rt.step(NOW + 3)
            self.assertFalse(rt.running)
            self.assertEqual(p.tasks["18326"].phase, "cancelled")

    def test_startup_cmd(self):
        from desktop.windows import startup_command

        cmd = startup_command()
        self.assertIn("pythonw.exe", cmd)
        self.assertIn("NATSLIVE.pyw", cmd)
        self.assertIn("--tray", cmd)


class Entry(Isolated):
    def test_instance_lock_and_preview(self):
        from PySide6.QtWidgets import QApplication

        from desktop.app import Instance, preview

        app = QApplication.instance() or QApplication([])
        a = Instance(self.root)
        b = Instance(self.root)
        self.addCleanup(a.close)
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())
        app.processEvents()
        preview(self.p, NOW)
        self.assertTrue(any(match(e, "薮岛朱音") for e in self.p.episodes.values()))
        self.assertTrue((ROOT / "NATSLIVE.pyw").is_file())

    def test_follow_click_no_auto_and_quit(self):
        from PySide6.QtWidgets import QApplication, QMessageBox

        from desktop.window import Window

        app = QApplication.instance() or QApplication([])
        w = Window(self.p, offline=True)
        self.addCleanup(destroy_window, w)
        w.search.setText("薮岛朱音")
        w.follow_btn.click()
        app.processEvents()
        self.assertFalse(self.p.tasks)
        w.switch(3)
        self.assertTrue(w.table.rowCount())
        w.book_btn.click()
        w.switch(1)
        self.assertTrue(w.table.rowCount())
        self.assertEqual(self.p.tasks["18326"].phase, "wait")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            w.cancel_btn.click()
        self.assertEqual(Planner(self.db).tasks["18326"].phase, "cancelled")


class Recovery(Isolated):
    def test_stale_poll_on_resume(self):
        from unittest.mock import Mock

        from desktop.runtime import Runtime

        p = self.p
        p.book("18326")
        p.air.clear()
        meter = Mock()
        meter.measure.return_value = (2, "正常")
        r = Runtime(p, {}, None, Mock(), meter)
        with patch("desktop.runtime.background"):
            r.step(NOW)
            r.events.put(("schedule", "", [self.a]))
            r.step(NOW + 600)
            self.assertFalse(r.running)
            self.assertTrue(r.pending)

    def test_worker_failure_is_reported_without_secrets(self):
        import queue

        from desktop.runtime import background

        def fail():
            raise OSError("private-address-in-exception")

        events = queue.Queue()
        background(events, "info", "2", fail)
        self.assertEqual(events.get(timeout=3), ("info_error", "2", "OSError"))

    def test_preview_uses_separate_plan(self):
        from desktop.app import preview

        p = Planner(self.root / "isolated.json")
        preview(p, NOW)
        p.follow("薮岛朱音")
        self.assertEqual(len(p.notices), 3)
        self.assertFalse(Planner(self.db).follows)

    def test_three_streams_stop_only_one(self):
        from unittest.mock import Mock

        from desktop.runtime import Runtime

        p = self.p
        p.update([show(str(i), live=True) for i in range(3)], NOW)
        for k in ("0", "1", "2"):
            p.book(k)
        meter = Mock()
        meter.measure.return_value = (3, "正常")
        rt = Runtime(p, {}, None, Mock(), meter)
        with patch("desktop.runtime.background"):
            rt.step(NOW)
            self.assertEqual(len(rt.running), 3)
            p.cancel("1")
            rt.step(NOW + 1)
            self.assertEqual([k for k, v in rt.running.items() if v.is_set()], ["1"])


class Compact(Isolated):
    def test_buttons_visible_without_scrolling(self):
        from PySide6 import QtCore as C
        from PySide6.QtWidgets import QApplication

        from desktop.window import Window

        app = QApplication.instance() or QApplication([])
        w = Window(self.p, offline=True)
        self.addCleanup(destroy_window, w)
        w.setAttribute(C.Qt.WA_DontShowOnScreen, True)
        w.resize(820, 540)
        w.show()
        w.book_btn.click()
        app.processEvents()
        for action in (w.book_btn, w.cancel_btn):
            self.assertTrue(
                action.visibleRegion().contains(action.rect().center()), action.text()
            )
