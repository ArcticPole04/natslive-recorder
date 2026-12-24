"""End-to-end offscreen PySide6 button click & wiring verification suite."""
from __future__ import annotations

import faulthandler
import os
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore as C
from PySide6 import QtTest as T
from PySide6 import QtWidgets as W

from desktop import dialogs, widgets
from desktop.app import preview
from desktop.core import Episode, Planner
from desktop.window import Window
from tests._qt_helpers import destroy_window


class GuiButtonsEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.media = self.root / "media"
        self.media.mkdir(parents=True, exist_ok=True)
        self.uncaught: list[str] = []
        self._orig_hook = sys.excepthook

        def _capture_hook(exc_type, exc_val, exc_tb):
            self.uncaught.append("".join(traceback.format_exception(exc_type, exc_val, exc_tb)))

        sys.excepthook = _capture_hook
        watchdog_file = sys.__stderr__ if sys.__stderr__ is not None else sys.stderr
        if watchdog_file is not None:
            faulthandler.dump_traceback_later(60, repeat=False, file=watchdog_file)

    def tearDown(self):
        faulthandler.cancel_dump_traceback_later()
        sys.excepthook = self._orig_hook
        self.app.processEvents()
        self._td.cleanup()
        self.assertEqual(self.uncaught, [], f"Uncaught Qt slot exceptions: {self.uncaught}")

    def _make_window(self, *, offline: bool = True, with_preview: bool = True) -> tuple[Window, Planner]:
        p = Planner(self.root / "plan.json")
        if with_preview:
            preview(p, 1_800_000_000)
        win = Window(p, offline=True)
        win.show()
        self.app.processEvents()
        if not offline:
            win.offline = False
            win.auth_btn.setEnabled(True)
            win.doctor_btn.setEnabled(True)
            win.refresh.setEnabled(True)
            win.add_ep_btn.setEnabled(True)
        self.addCleanup(destroy_window, win)
        return win, p

    def test_add_episode_button_does_not_pass_bool_parent_and_guards_non_widget_parent(self):
        win, _p = self._make_window(offline=False)
        seen_parents: list[object] = []

        def spy_add(w, parent=None):
            seen_parents.append(parent)

        with patch("desktop.window.dialogs.add_episode_dialog", side_effect=spy_add):
            win.add_ep_btn.click()
            self.app.processEvents()
        self.assertEqual(seen_parents, [None])

        # Direct defensive guard when a bool is passed to parent-taking dialog helpers
        with patch.object(W.QDialog, "exec", return_value=0) as mock_exec:
            dialogs.add_episode_dialog(win, parent=False)
        mock_exec.assert_called_once()

        fake_cfg = {"paths": {"media_root": str(self.media)}}
        fake_sto = {
            "media_root": str(self.media),
            "ledger_status": "ok",
            "verified_bytes": 0,
            "active_bytes": 0,
            "reclaimable_bytes": 0,
            "free_bytes": 10**10,
            "retention_note": "note",
            "candidates": [],
        }
        with (
            patch.object(win, "_load_p1_config", return_value={}),
            patch.object(W.QMessageBox, "warning") as mock_warn,
        ):
            dialogs.reconcile_ledger(win, parent=False)
        mock_warn.assert_called_once()
        self.assertIs(mock_warn.call_args.args[0], win)

        with (
            patch.object(win, "_load_p1_config", return_value=fake_cfg),
            patch("desktop.services.inspect_storage", return_value=fake_sto),
            patch.object(W.QDialog, "exec", return_value=0) as mock_sto_exec,
        ):
            dialogs.storage_dialog(win, parent=False)
        mock_sto_exec.assert_called_once()

    def test_outputs_button_handles_offline_fallback_media_root_missing_and_openurl_failure(self):
        win, p = self._make_window(offline=True)
        eid = next(iter(p.episodes))
        rid = "a" * 32
        run_dir = self.media / "runs" / rid
        run_dir.mkdir(parents=True)
        p.book(eid)
        p.tasks[eid].runs.append(rid)
        win.render()
        self.assertTrue(win.files.isVisible())

        # 1. Offline mode: clicking 查看录制素材 gives clear status feedback instead of silent no-op.
        win.files.click()
        self.app.processEvents()
        self.assertIn("离线预览", win.status.text())

        # 2. Production mode with runtime=None (startup/auth failed): falls back to config media_root!
        win.offline = False
        win.runtime = None
        opened_urls: list[str] = []

        class TriggerFirstActionMenu(W.QMenu):
            def exec(self, *_args, **_kwargs):
                for act in self.actions():
                    if act.isEnabled():
                        act.trigger()
                        return act
                return None

        fake_cfg = {"paths": {"media_root": str(self.media)}}
        with (
            patch.object(win, "_load_p1_config", return_value=fake_cfg),
            patch("desktop.window.W.QMenu", TriggerFirstActionMenu),
            patch("desktop.window.G.QDesktopServices.openUrl", side_effect=lambda u: opened_urls.append(u.toString()) or False),
        ):
            win.files.click()
            self.app.processEvents()
        self.assertEqual(len(opened_urls), 1)
        self.assertIn("无法打开素材路径", win.status.text())

        # 3. Production mode with runtime=None and empty config: shows warning dialog instead of silent return.
        with (
            patch.object(win, "_load_p1_config", return_value={}),
            patch.object(W.QMessageBox, "warning") as mock_warn,
        ):
            win.files.click()
            self.app.processEvents()
        mock_warn.assert_called_once()
        self.assertIn("无法定位媒体目录", mock_warn.call_args.args[1])

    def test_theme_button_reports_persistence_failure_instead_of_swallowing(self):
        win, p = self._make_window(offline=False)
        with (
            patch.object(p, "update_settings", side_effect=OSError("disk full")),
            self.assertLogs("desktop.window", level="WARNING") as logs,
        ):
            T.QTest.mouseClick(win.theme_btn, C.Qt.LeftButton)
            self.app.processEvents()
        self.assertIn("无法保存到预约计划", win.status.text())
        self.assertTrue(any("ui_theme" in m for m in logs.output))

    def test_storage_dialog_buttons_handle_empty_selection_errors_and_missing_dir(self):
        win, _p = self._make_window(offline=False)
        fake_cfg = {"paths": {"media_root": str(self.media)}}
        fake_sto = {
            "media_root": str(self.media),
            "ledger_status": "ok",
            "verified_bytes": 0,
            "active_bytes": 0,
            "reclaimable_bytes": 2048,
            "free_bytes": 10**10,
            "retention_note": "note",
            "candidates": [{"run_id": "b" * 32, "state": "VERIFIED", "bytes": 2048, "reason": "ok"}],
        }
        infos: list[tuple] = []
        warns: list[tuple] = []

        def drive_storage(dlg: W.QDialog):
            reclaim_btn = next(b for b in dlg.findChildren(W.QPushButton) if "回收所选" in b.text())
            refresh_btn = next(b for b in dlg.findChildren(W.QPushButton) if b.text() == "刷新列表")
            open_btn = next(b for b in dlg.findChildren(W.QPushButton) if b.text() == "打开媒体根目录")
            lst = dlg.findChild(W.QListWidget)

            # 1. Click reclaim with 0 items selected -> informative dialog instead of dead click
            reclaim_btn.click()
            self.app.processEvents()

            # 2. Click refresh when inspect_storage raises OSError -> warning dialog, 0 uncaught errors
            with patch("desktop.services.inspect_storage", side_effect=OSError("io fail")):
                refresh_btn.click()
                self.app.processEvents()

            # 3. Select item & click reclaim when reclaim_runs raises OSError -> warning dialog
            lst.item(0).setSelected(True)
            with (
                patch.object(W.QMessageBox, "question", return_value=W.QMessageBox.Yes),
                patch("desktop.services.reclaim_runs", side_effect=OSError("recycle error")),
            ):
                reclaim_btn.click()
                self.app.processEvents()

            # 4. Click open_media_root when openUrl returns False -> warning dialog
            with patch("desktop.dialogs.G.QDesktopServices.openUrl", return_value=False):
                open_btn.click()
                self.app.processEvents()
            return 0

        with (
            patch.object(win, "_load_p1_config", return_value=fake_cfg),
            patch("desktop.services.inspect_storage", return_value=fake_sto),
            patch.object(W.QMessageBox, "information", side_effect=lambda *a: infos.append(a[1:3])),
            patch.object(W.QMessageBox, "warning", side_effect=lambda *a: warns.append(a[1:3])),
            patch.object(W.QDialog, "exec", drive_storage),
        ):
            win.storage_dialog()

        self.assertTrue(any("未选择项目" in title for title, _ in infos), infos)
        self.assertTrue(any("刷新存储失败" in title for title, _ in warns), warns)
        self.assertTrue(any("回收执行失败" in title for title, _ in warns), warns)
        self.assertTrue(any("无法打开媒体目录" in title for title, _ in warns), warns)

    def test_settings_remove_follow_button_tracks_selection_state(self):
        win, p = self._make_window(offline=True)
        p.follows = ["Alice", "Bob"]
        states: list[tuple[str, bool, int]] = []

        def drive_settings(dlg: W.QDialog):
            rm_btn = next(b for b in dlg.findChildren(W.QPushButton) if "移除选中的关注" in b.text())
            lst = dlg.findChild(W.QListWidget)
            states.append(("initial", rm_btn.isEnabled(), lst.count()))
            lst.setCurrentRow(0)
            self.app.processEvents()
            states.append(("selected", rm_btn.isEnabled(), lst.count()))
            rm_btn.click()
            self.app.processEvents()
            states.append(("after_remove_one", rm_btn.isEnabled(), lst.count()))
            lst.setCurrentRow(0)
            rm_btn.click()
            self.app.processEvents()
            states.append(("after_remove_all", rm_btn.isEnabled(), lst.count()))
            return 0

        with patch.object(W.QDialog, "exec", drive_settings):
            win.settings_btn.click()
        self.assertEqual(states[0], ("initial", False, 2))
        self.assertEqual(states[1], ("selected", True, 2))
        self.assertEqual(states[2][2], 1)
        self.assertEqual(states[3], ("after_remove_all", False, 0))

    def test_auth_login_and_watch_browser_actions_report_openurl_failure(self):
        win, p = self._make_window(offline=False)
        fake_cfg = {"paths": {"media_root": str(self.media), "auth_state": str(self.root / "auth.json")}}
        hints: list[str] = []

        def drive_auth(dlg: W.QDialog):
            login_btn = next(b for b in dlg.findChildren(W.QPushButton) if "打开官方登录页" in b.text())
            with patch("desktop.dialogs.G.QDesktopServices.openUrl", return_value=False):
                login_btn.click()
                self.app.processEvents()
            for lbl in dlg.findChildren(W.QLabel):
                if lbl.objectName() == "alert" and lbl.text():
                    hints.append(lbl.text())
            return 0

        with (
            patch.object(win, "_load_p1_config", return_value=fake_cfg),
            patch("desktop.services.inspect_auth_file", return_value={"status": "missing"}),
            patch.object(W.QDialog, "exec", drive_auth),
        ):
            win.auth_btn.click()
        self.assertTrue(any("无法自动打开系统浏览器" in h for h in hints), hints)

        # Live watch browser action openUrl=False reports status guidance
        eid = next(iter(p.episodes))
        p.book(eid)
        p.tasks[eid].phase = "live"
        run_dir = self.media / "runs" / ("c" * 32)
        run_dir.mkdir(parents=True)
        win.runtime = SimpleNamespace(
            cfg=fake_cfg,
            meter=SimpleNamespace(root=self.media, max_concurrent=2),
            folders={eid: run_dir},
            running={eid: True},
            live_alerts={},
            next_fetch=100,
            next_info={},
            source_ids=[],
            shutdown=lambda: None,
        )
        win.key = eid

        class TriggerBrowserMenu(W.QMenu):
            def exec(self, *_args, **_kwargs):
                act = self.actions()[0]
                act.trigger()
                return act

        with (
            patch("desktop.watch_bridge.discover_players", return_value={}),
            patch("desktop.watch_bridge.W.QMenu", TriggerBrowserMenu),
            patch("desktop.watch_bridge.G.QDesktopServices.openUrl", return_value=False),
        ):
            win.watch_btn.click()
            self.app.processEvents()
        self.assertIn("无法自动打开浏览器", win.status.text())

    def test_monitor_bar_cards_inspector_valueerror_and_core_toolbar_clicks(self):
        win, p = self._make_window(offline=True)
        # 1. MonitorBar cards in offline mode (disk card reports status instead of silent no-op)
        T.QTest.mouseClick(win.monitor_bar.card_active, C.Qt.LeftButton)
        self.assertEqual(win.mode, 1)
        T.QTest.mouseClick(win.monitor_bar.card_error._value_lbl, C.Qt.LeftButton)
        self.assertEqual(win.mode, 2)
        T.QTest.mouseClick(win.monitor_bar.card_disk, C.Qt.LeftButton)
        self.assertIn("离线预览", win.status.text())

        # Collapse & expand
        T.QTest.mouseClick(win.monitor_bar._collapse_btn, C.Qt.LeftButton)
        self.assertTrue(win.monitor_bar._collapsed)
        T.QTest.mouseClick(win.monitor_bar._expand_btn, C.Qt.LeftButton)
        self.assertFalse(win.monitor_bar._collapsed)

        # 2. Tab switch, search -> follow -> unfollow, SwitchCheckBox, advanced_toggle
        win.tabs[0].click()
        self.assertEqual(win.mode, 0)
        win.search.setText("Tester")
        self.app.processEvents()
        self.assertTrue(win.follow_btn.isEnabled())
        win.follow_btn.click()
        self.assertIn("Tester", p.follows)
        win.follow_btn.click()
        self.assertNotIn("Tester", p.follows)
        win.search.clear()
        self.app.processEvents()

        # 3. Inspector book_btn catches ValueError cleanly (no uncaught slot error)
        win.table.setCurrentCell(0, 1)
        self.app.processEvents()
        with patch.object(p, "book", side_effect=ValueError("bad camera")):
            win.book_btn.click()
            self.app.processEvents()
        self.assertIn("预约参数无效", win.status.text())

        # 4. EmptyStateWidget button click triggers _on_empty_action -> switches back to tab 0
        win.switch(1)
        self.assertTrue(win.empty.isVisible())
        win.empty._btn.click()
        self.app.processEvents()
        self.assertEqual(win.mode, 0)

        # 5. add_password_toggle action toggles echoMode cleanly
        edit = W.QLineEdit()
        self.addCleanup(destroy_window, edit)
        edit.setEchoMode(W.QLineEdit.Password)
        widgets.add_password_toggle(edit)
        edit.actions()[0].trigger()
        self.assertEqual(edit.echoMode(), W.QLineEdit.Normal)
        edit.actions()[0].trigger()
        self.assertEqual(edit.echoMode(), W.QLineEdit.Password)

        # 6. add_episode_dialog Enter key triggers lookup
        win.offline = False
        win.runtime = SimpleNamespace(
            client=object(),
            cfg={},
            meter=SimpleNamespace(root=self.media, max_concurrent=2),
            next_fetch=100,
            next_info={},
            source_ids=[],
            shutdown=lambda: None,
        )
        ep = Episode("18399", "EnterTest", "", "", "", 1_800_001_000, 1_800_004_600, "RXBpc29kZS0xODM5OQ==")
        looked_up: list[str] = []

        def fake_lookup(_c, raw):
            looked_up.append(raw)
            return {"episode": ep, "has_live": True, "has_archive": False, "live_cameras": ("main",), "archive_cameras": ()}

        def drive_add(dlg: W.QDialog):
            edit_ref = dlg.findChild(W.QLineEdit)
            edit_ref.setText("18399")
            edit_ref.returnPressed.emit()
            for _ in range(40):
                self.app.processEvents()
                if looked_up:
                    break
                T.QTest.qWait(15)
            return 0

        with (
            patch("desktop.dialogs.lookup_episode", side_effect=fake_lookup),
            patch.object(W.QDialog, "exec", drive_add),
        ):
            win.add_ep_btn.setEnabled(True)
            win.add_ep_btn.click()
        self.assertEqual(looked_up, ["18399"])


if __name__ == "__main__":
    unittest.main()
