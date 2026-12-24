"""Offscreen PySide6 E2E tests for V2 zero-internal-path desktop UI."""

from __future__ import annotations

import ast
import faulthandler
import gc
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from desktop import dialogs, services, theme, window as win_mod
from tests._qt_helpers import destroy_window

REPO_ROOT = Path(__file__).resolve().parents[1]


def _get_app() -> W.QApplication:
    app = W.QApplication.instance()
    if app is None:
        app = W.QApplication([sys.argv[0]])
        app.setStyle("Fusion")
    return app


class _DummySource:
    def close(self) -> None:
        return None


class _DummyOrchestrator:
    def __init__(self, out_dir: Path, active_views: list[object] | None = None, db=None) -> None:
        self._out_dir = out_dir
        self._active_views = list(active_views or [])
        self._db = db
        self.added_refs: list[dict] = []

    def startup_recovery(self) -> None:
        return None

    def sync_schedule(self, *, enrich_public: bool = True) -> None:
        return None

    def tick(self) -> list[str]:
        return []

    def active_watch_streams(self) -> list[object]:
        return list(self._active_views)

    def output_dir(self) -> Path:
        return self._out_dir

    def book_episode(
        self,
        eid: str,
        *,
        cameras=("main",),
        mode: str = "live",
        important: bool = False,
        auto_replay: bool = True,
        quality_override: str | None = None,
        max_runtime_override: int | None = None,
    ) -> list[dict]:
        if mode not in ("live", "vod"):
            raise ValueError(f"unsupported mode: {mode}")
        if self._db is None:
            return []
        jobs = []
        for cam in cameras:
            jobs.append(
                self._db.upsert_job(
                    eid,
                    camera=cam,
                    mode=mode,
                    state="BOOKED",
                    important=important,
                    auto_replay=auto_replay,
                    quality_override=quality_override,
                    max_runtime_override=max_runtime_override,
                )
            )
        return jobs

    def cancel_job(self, job_id: str) -> bool:
        if self._db is None:
            return False
        return self._db.transition_job(job_id, ("BOOKED", "HEALING_WAIT", "INTERRUPTED"), "CANCELLED")

    def add_episode_by_ref(self, raw_ref: str, **kwargs) -> dict:
        mode = str(kwargs.get("mode") or "auto")
        if mode not in ("auto", "live", "vod"):
            raise ValueError(f"unsupported mode: {mode}")
        chosen_mode = "vod" if mode == "vod" else "live"
        self.added_refs.append({"raw_ref": raw_ref, **kwargs})
        ep_dict = {
            "eid": "900099",
            "gid": "gid-900099",
            "title": "手动添加场次",
            "program_id": "prog-manual",
            "series": "手动系列",
            "cast_name": "ゲスト",
            "description": "",
            "start_ts": 1700000000,
            "end_ts": 1700003600,
            "is_live": chosen_mode == "live",
            "cameras": list(kwargs.get("cameras") or ("main",)),
            "has_archive": chosen_mode == "vod",
        }
        if self._db is not None:
            self._db.upsert_episodes([ep_dict])
        return {"episode": ep_dict, "jobs": [], "mode": chosen_mode}

    def shutdown(self) -> None:
        return None


class TestV2DesktopUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _get_app()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.data_dir = self.tmp_path / "data"
        self.out_dir = self.tmp_path / "recordings"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir.mkdir(parents=True, exist_ok=True)

        self._unhandled_errors: list[BaseException] = []
        self._orig_excepthook = sys.excepthook

        def _capture_exc(exc_type, exc_val, exc_tb):
            self._unhandled_errors.append(exc_val)

        self._windows: list[W.QWidget] = []
        sys.excepthook = _capture_exc
        if sys.__stderr__ is not None:
            faulthandler.dump_traceback_later(60, repeat=False, file=sys.__stderr__)

    def tearDown(self) -> None:
        faulthandler.cancel_dump_traceback_later()
        sys.excepthook = self._orig_excepthook
        for w in reversed(self._windows):
            destroy_window(w)
        self._windows.clear()
        for stray in list(W.QApplication.topLevelWidgets()):
            destroy_window(stray)
        self._tmp.cleanup()
        self.assertEqual(W.QApplication.topLevelWidgets(), [])
        self.assertEqual(self._unhandled_errors, [], f"Unhandled slot errors: {self._unhandled_errors}")

    def _track(self, widget: W.QWidget):
        self._windows.append(widget)
        return widget

    def _make_preview_window(self) -> tuple[win_mod.Window, services.DesktopBackend]:
        backend = services.DesktopBackend(self.data_dir, offline=True, repo_root=REPO_ROOT)
        backend.seed_preview()
        theme.apply_theme(self.app, "light")
        win = self._track(win_mod.Window(backend, offline=True))
        return win, backend

    def _make_online_window(
        self,
        *,
        active_views: list[object] | None = None,
        recycle_fn=None,
    ) -> tuple[win_mod.Window, services.DesktopBackend, _DummyOrchestrator]:
        orch = _DummyOrchestrator(self.out_dir, active_views=active_views)
        backend = services.DesktopBackend(
            self.data_dir,
            offline=False,
            repo_root=REPO_ROOT,
            source=_DummySource(),  # type: ignore[arg-type]
            orchestrator=orch,  # type: ignore[arg-type]
            recycle_fn=recycle_fn or (lambda _p: None),
        )
        orch._db = backend.db
        backend.db.set_settings({"output_dir": str(self.out_dir)})
        theme.apply_theme(self.app, "light")
        win = self._track(win_mod.Window(backend, offline=False))
        return win, backend, orch

    def test_00_architecture_import_boundaries(self) -> None:
        forbidden_prefixes = (
            "recorder",
            "desktop.core",
            "desktop.engine",
            "desktop.runtime",
            "desktop.source",
        )
        for rel in ("desktop/dialogs.py", "desktop/window.py", "desktop/app.py"):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        for prefix in forbidden_prefixes:
                            self.assertFalse(
                                alias.name == prefix or alias.name.startswith(prefix + "."),
                                f"{rel} imports forbidden module {alias.name}",
                            )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    for prefix in forbidden_prefixes:
                        self.assertFalse(
                            mod == prefix or mod.startswith(prefix + "."),
                            f"{rel} imports from forbidden module {mod}",
                        )
                    if node.level > 0:
                        for alias in node.names:
                            self.assertNotIn(
                                alias.name,
                                {"core", "engine", "runtime", "source"},
                                f"{rel} relatively imports forbidden legacy module {alias.name}",
                            )

    def test_01_preview_window_tabs_search_theme_booking_and_overrides(self) -> None:
        win, backend = self._make_preview_window()
        win.show()
        self.app.processEvents()

        # 4 tabs switch cleanly
        for tab_key in ("schedule", "booked", "library", "notices", "schedule"):
            win.set_tab(tab_key)
            self.app.processEvents()
            self.assertEqual(win.tab, tab_key)

        # Search filter
        self.assertGreaterEqual(win.table.rowCount(), 4)
        win.search_edit.setText("ベーカリー")
        self.app.processEvents()
        self.assertEqual(win.table.rowCount(), 1)
        win.search_edit.clear()
        self.app.processEvents()

        # Theme toggle persists
        before_mode = theme.current_mode()
        win._toggle_theme()
        self.assertNotEqual(theme.current_mode(), before_mode)
        self.assertEqual(backend.db.get_setting("ui_theme"), theme.current_mode())

        # Advanced override panel starts collapsed and expands on toggle
        win.select_episode("900001")
        self.app.processEvents()
        self.assertTrue(win.adv_panel.isHidden())
        win.adv_toggle.click()
        self.app.processEvents()
        self.assertFalse(win.adv_panel.isHidden())

        # Book with override then cancel
        qi = win.quality_override_combo.findData("720p")
        win.quality_override_combo.setCurrentIndex(qi)
        win.book_btn.click()
        self.app.processEvents()
        jobs = [j for j in backend.db.list_jobs(eid="900001") if j.get("state") == "BOOKED"]
        self.assertTrue(jobs)
        self.assertEqual(jobs[0].get("quality_override"), "720p")

        win.cancel_btn.click()
        self.app.processEvents()
        active = [j for j in backend.db.list_jobs(eid="900001") if j.get("state") == "BOOKED"]
        self.assertEqual(active, [])

    def test_02_settings_dialog_four_tabs_persist(self) -> None:
        win, backend, _orch = self._make_online_window()
        dlg = self._track(dialogs.build_settings_dialog(win, win))
        self.assertEqual(len(dlg.nav_buttons), 4)
        self.assertEqual(dlg.pages.count(), 4)

        custom_out = str((self.tmp_path / "custom_out").resolve())
        dlg.out_dir_edit.setText(custom_out)
        dlg.quality_combo.setCurrentIndex(dlg.quality_combo.findData("720p"))
        dlg.runtime_combo.setCurrentIndex(dlg.runtime_combo.findData(7200))
        dlg.max_concurrent_spin.setValue(3)
        dlg.segment_threads_spin.setValue(6)
        dlg.container_combo.setCurrentIndex(dlg.container_combo.findData("ts"))
        dlg.auto_vod_heal_chk.setChecked(False)
        dlg.keep_live_chk.setChecked(True)
        dlg.theme_combo.setCurrentIndex(dlg.theme_combo.findData("dark"))

        dlg.save_btn.click()
        self.app.processEvents()

        saved = backend.db.get_all_settings()
        self.assertEqual(saved["output_dir"], custom_out)
        self.assertEqual(saved["quality"], "720p")
        self.assertEqual(saved["max_runtime_s"], 7200)
        self.assertEqual(saved["max_concurrent"], 3)
        self.assertEqual(saved["segment_threads"], 6)
        self.assertEqual(saved["container"], "ts")
        self.assertFalse(saved["auto_vod_heal"])
        self.assertTrue(saved["keep_live_after_vod_heal"])
        self.assertEqual(saved["ui_theme"], "dark")

    def test_03_library_dialog_human_readable_open_and_recycle(self) -> None:
        recycled: list[Path] = []
        win, backend, _orch = self._make_online_window(recycle_fn=lambda p: recycled.append(p))

        backend.db.upsert_episodes(
            [
                {
                    "eid": "900010",
                    "gid": "gid-10",
                    "title": "夏の特別配信",
                    "program_id": "prog-summer",
                    "series": "季節キッチン",
                    "cast": "佐藤あおい",
                    "description": "完成済みサンプル",
                    "start_ts": 1700000000,
                    "end_ts": 1700003600,
                    "is_live": False,
                    "cameras": ["main"],
                    "has_archive": True,
                }
            ]
        )
        job = backend.db.upsert_job("900010", camera="main", mode="live", state="DONE")
        media_dir = self.out_dir / "季節キッチン"
        media_dir.mkdir(parents=True, exist_ok=True)
        video_file = media_dir / "夏の特別配信_2026-01-01.mp4"
        video_file.write_bytes(b"mp4-demo-bytes" * 100)
        fake_hash = "deadbeefcafebabe0123456789abcdef"
        backend.db.record_artifact(
            job_id=job["job_id"],
            eid="900010",
            camera="main",
            mode="live",
            file_path=str(video_file),
            container="mp4",
            grade="COMPLETE",
            bytes_size=video_file.stat().st_size,
            height=1080,
            fps=30.0,
            note=f"internal-{fake_hash}",
        )

        dlg = self._track(dialogs.build_library_dialog(win, win))
        self.assertEqual(dlg.items_list.count(), 1)
        row_text = dlg.items_list.item(0).text()
        self.assertIn("季節キッチン", row_text)
        self.assertIn("夏の特別配信", row_text)
        self.assertIn("1080p", row_text)
        self.assertNotIn("runs/", row_text)
        self.assertNotIn("capture.ts", row_text)
        self.assertIsNone(re.search(r"[0-9a-f]{32}", row_text))

        # Play video & open folder invoke QDesktopServices.openUrl; failure updates status
        with mock.patch.object(G.QDesktopServices, "openUrl", return_value=True) as open_mock:
            dlg.play_btn.click()
            dlg.folder_btn.click()
            self.assertEqual(open_mock.call_count, 2)

        with mock.patch.object(G.QDesktopServices, "openUrl", return_value=False):
            dlg.play_btn.click()
            self.assertIn("无法打开", win.status.text())

        # Recycle moves to recycle bin and removes row
        with mock.patch.object(W.QMessageBox, "question", return_value=W.QMessageBox.Yes):
            dlg.recycle_btn.click()
        self.assertEqual(recycled, [video_file])
        self.assertEqual(dlg.items_list.count(), 0)

    def test_04_diagnostics_dialog_three_cards_and_collapsed_drawer(self) -> None:
        win, backend, _orch = self._make_online_window()
        fake_secret = "SUPER_SECRET_REFRESH_TOKEN_XYZ"
        fake_report = {
            "ok": True,
            "summary": "ok",
            "checks": [
                {"key": "auth", "label": "账号凭据", "status": "ok", "summary": "凭据正常", "hint": ""},
                {"key": "ffmpeg", "label": "FFmpeg 封装工具", "status": "ok", "summary": "已检测到可用工具", "hint": ""},
                {"key": "output", "label": "成片输出目录", "status": "ok", "summary": "目录可写且空间充足", "hint": ""},
            ],
            "bundle": "Natslive V2 Diagnostics\nauth=ok\ntoken=***REDACTED***\n",
        }
        with mock.patch.object(backend, "run_diagnostics", return_value=fake_report):
            dlg = self._track(dialogs.build_diagnostics_dialog(win, win))

        self.assertEqual(len(dlg.check_cards), 3)
        self.assertTrue(dlg.tech_box.isHidden())
        dlg.tech_toggle.click()
        self.app.processEvents()
        self.assertFalse(dlg.tech_box.isHidden())
        self.assertIn("REDACTED", dlg.tech_box.toPlainText())
        self.assertNotIn(fake_secret, dlg.tech_box.toPlainText())

    def test_05_auth_and_add_episode_dialogs_and_parent_false_guard(self) -> None:
        win, backend, orch = self._make_online_window()
        self.assertIsNone(dialogs._safe_parent(False))

        # Auth dialog with parent=False (simulating QPushButton.clicked(bool))
        auth_dlg = self._track(dialogs.build_auth_setup_dialog(win, False))  # type: ignore[arg-type]
        auth_dlg.refresh_edit.setText("demo-refresh-token")
        auth_dlg.api_key_edit.setText("demo-api-key")
        with mock.patch.object(backend, "save_auth", return_value={"status": "saved"}) as save_mock:
            auth_dlg.save_btn.click()
            save_mock.assert_called_once_with("demo-refresh-token", "demo-api-key", verify=True)

        # Add episode dialog with parent=False
        add_dlg = self._track(dialogs.build_add_episode_dialog(win, False))  # type: ignore[arg-type]
        add_dlg.ref_edit.setText("https://natslive.jp/episodes/900099")
        add_dlg.submit_btn.click()
        self.assertEqual(len(orch.added_refs), 1)
        self.assertEqual(orch.added_refs[0]["raw_ref"], "https://natslive.jp/episodes/900099")

    def test_06_finished_artifact_open_buttons_and_live_watch_button(self) -> None:
        staging_file = self.out_dir / "staging_live.ts"
        staging_file.write_bytes(b"ts-data")
        live_view = SimpleNamespace(
            eid="900020",
            camera="main",
            title="正在直播节目",
            staging_path=staging_file,
            output_dir=self.out_dir,
            bytes_written=4096,
            segment_index=3,
            run_token="tok-1",
        )
        win, backend, _orch = self._make_online_window(active_views=[live_view])

        backend.db.upsert_episodes(
            [
                {
                    "eid": "900020",
                    "gid": "gid-20",
                    "title": "正在直播节目",
                    "program_id": "prog-live",
                    "series": "直播系列",
                    "cast": "出演A",
                    "description": "",
                    "start_ts": 1700000000,
                    "end_ts": 1700003600,
                    "is_live": True,
                    "cameras": ["main"],
                    "has_archive": False,
                },
                {
                    "eid": "900021",
                    "gid": "gid-21",
                    "title": "已完工节目",
                    "program_id": "prog-done",
                    "series": "完工系列",
                    "cast": "出演B",
                    "description": "",
                    "start_ts": 1700000000,
                    "end_ts": 1700003600,
                    "is_live": False,
                    "cameras": ["main"],
                    "has_archive": True,
                },
            ]
        )
        done_job = backend.db.upsert_job("900021", camera="main", mode="live", state="DONE")
        done_file = self.out_dir / "done.mp4"
        done_file.write_bytes(b"mp4-done")
        backend.db.record_artifact(
            job_id=done_job["job_id"],
            eid="900021",
            camera="main",
            mode="live",
            file_path=str(done_file),
            container="mp4",
            grade="COMPLETE",
            bytes_size=done_file.stat().st_size,
            height=1080,
            fps=30.0,
        )

        win.render()
        win.select_episode("900020")
        self.app.processEvents()
        self.assertFalse(win.watch_btn.isHidden())

        win.select_episode("900021")
        self.app.processEvents()
        self.assertFalse(win.open_video_btn.isHidden())
        self.assertFalse(win.open_folder_btn.isHidden())

    def test_07_h1_cast_name_and_empty_only_follows(self) -> None:
        win, backend = self._make_preview_window()
        win.show()
        win.select_episode("900001")
        self.app.processEvents()
        self.assertIn("佐藤", win.cast_lbl.text())
        self.assertNotIn("未知", win.cast_lbl.text())

        # Search by cast_name hits >= 1 row
        win.search_edit.setText("佐藤")
        self.app.processEvents()
        self.assertGreaterEqual(win.table.rowCount(), 1)
        win.search_edit.clear()
        self.app.processEvents()

        # Click follow_btn toggles follow state
        win.select_episode("900001")
        before = list(backend.get_follows())
        win.follow_btn.click()
        self.app.processEvents()
        after = list(backend.get_follows())
        self.assertNotEqual(before, after)

        # Empty follows + only_follows checked => 0 rows + clear hint
        backend.set_follows([])
        win.only_follows_chk.setChecked(True)
        self.app.processEvents()
        self.assertEqual(win.table.rowCount(), 0)
        self.assertIn("尚未关注", win.status.text())

        # Non-empty follows + only_follows checked => only matching rows
        backend.set_follows(["佐藤あおい"])
        win.render()
        self.app.processEvents()
        self.assertGreaterEqual(win.table.rowCount(), 1)
        for kind, payload in win._rows:
            self.assertEqual(kind, "episode")
            cast_text = str(payload.get("cast_name") or payload.get("cast") or "")
            self.assertIn("佐藤あおい", cast_text)

    def test_08_h2_add_episode_vod_and_cross_tab_select(self) -> None:
        win, _backend, orch = self._make_online_window()
        win.set_tab("library")
        self.app.processEvents()

        add_dlg = self._track(dialogs.build_add_episode_dialog(win, win))
        add_dlg.ref_edit.setText("https://natslive.jp/episodes/900099")
        vod_idx = add_dlg.mode_combo.findData("vod")
        self.assertGreaterEqual(vod_idx, 0)
        add_dlg.mode_combo.setCurrentIndex(vod_idx)
        add_dlg.submit_btn.click()
        self.app.processEvents()

        self.assertEqual(len(orch.added_refs), 1)
        self.assertEqual(orch.added_refs[0]["mode"], "vod")
        self.assertEqual(win.tab, "schedule")
        self.assertEqual(win.key, "900099")

    def test_09_h3_no_tray_clean_exit_subprocess(self) -> None:
        data_dir = str((self.tmp_path / "no_tray_data").resolve())
        script = (
            "import os\n"
            "os.environ['QT_QPA_PLATFORM'] = 'offscreen'\n"
            "from PySide6 import QtCore as C, QtWidgets as W\n"
            "W.QSystemTrayIcon.isSystemTrayAvailable = staticmethod(lambda: False)\n"
            "from desktop import app as dapp, services as dsvc, window as dwin\n"
            "dsvc.DesktopBackend.refresh_schedule_async = lambda self, enrich_public=True: False\n"
            "orig_show = dwin.Window.show\n"
            "def _show_and_close(self):\n"
            "    orig_show(self)\n"
            "    C.QTimer.singleShot(300, self.close)\n"
            "dwin.Window.show = _show_and_close\n"
            f"raise SystemExit(dapp.main(['--data-dir', {data_dir!r}]))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")

    def test_10_m1_running_locked_and_camera_switch_cancels_old_booked(self) -> None:
        win, backend = self._make_preview_window()
        win.show()

        # RUNNING job locks inspector controls and disables save button
        backend.db.upsert_job("900001", camera="main", mode="live", state="RUNNING")
        win.render()
        win.select_episode("900001")
        self.app.processEvents()
        self.assertFalse(win.book_btn.isEnabled())
        self.assertIn("不可修改", win.book_btn.text())
        self.assertFalse(win.cam_combo.isEnabled())

        # BOOKED main -> switch to secondary cancels old main
        win.select_episode("900002")
        self.app.processEvents()
        sec_idx = win.cam_combo.findData("secondary")
        win.cam_combo.setCurrentIndex(sec_idx)
        win.book_btn.click()
        self.app.processEvents()
        jobs = backend.jobs_for_episode("900002")
        booked_cams = {j["camera"] for j in jobs if j["state"] == "BOOKED"}
        cancelled_cams = {j["camera"] for j in jobs if j["state"] == "CANCELLED"}
        self.assertEqual(booked_cams, {"secondary"})
        self.assertIn("main", cancelled_cams)

    def test_11_m2_auto_mode_resolves_vod_for_archived_episode(self) -> None:
        win, backend = self._make_preview_window()
        win.show()
        win.select_episode("900004")  # is_live=False, has_archive=True
        self.app.processEvents()
        self.assertEqual(win.mode_box.currentData(), "auto")
        win.book_btn.click()
        self.app.processEvents()
        jobs = [j for j in backend.jobs_for_episode("900004") if j["state"] == "BOOKED"]
        self.assertTrue(jobs)
        self.assertEqual(jobs[0]["mode"], "vod")

    def test_12_m6_auth_choose_json_file(self) -> None:
        win, _backend, _orch = self._make_online_window()
        cred_file = self.tmp_path / "cred.json"
        cred_file.write_text(
            json.dumps({"refresh_token": "rt-from-file", "api_key": "ak-from-file"}),
            encoding="utf-8",
        )
        dlg = self._track(dialogs.build_auth_setup_dialog(win, win))
        with mock.patch.object(
            W.QFileDialog, "getOpenFileName", return_value=(str(cred_file), "JSON")
        ):
            dlg.choose_file_btn.click()
            self.app.processEvents()
        self.assertEqual(dlg.refresh_edit.text(), "rt-from-file")
        self.assertEqual(dlg.api_key_edit.text(), "ak-from-file")

    def test_13_l1_dialogs_deleted_on_close(self) -> None:
        win, _backend, _orch = self._make_online_window()
        for _ in range(3):
            dlg = dialogs.build_settings_dialog(win, win)
            dlg.show()
            self.app.processEvents()
            dlg.close()
            C.QCoreApplication.sendPostedEvents(None, C.QEvent.DeferredDelete)
            self.app.processEvents()
        gc.collect()
        self.assertEqual(win.findChildren(W.QDialog, "settings_dialog"), [])

    def test_14_l2_settings_rejects_relative_output_dir(self) -> None:
        win, backend, _orch = self._make_online_window()
        before = backend.get_setting("output_dir")
        dlg = self._track(dialogs.build_settings_dialog(win, win))
        dlg.out_dir_edit.setText("./relative_out")
        with mock.patch.object(W.QMessageBox, "warning") as warn_mock:
            dlg.save_btn.click()
            self.app.processEvents()
            warn_mock.assert_called_once()
        self.assertEqual(backend.get_setting("output_dir"), before)

    def test_15_dialog_wrappers_real_exec_close_without_runtime_error(self) -> None:
        win, _backend, _orch = self._make_online_window()
        wrappers = [
            ("settings_dialog", dialogs.settings_dialog),
            ("library_dialog", dialogs.library_dialog),
            ("diagnostics_dialog", dialogs.diagnostics_dialog),
            ("auth_setup_dialog", dialogs.auth_setup_dialog),
            ("add_episode_dialog", dialogs.add_episode_dialog),
        ]
        orig_exec = W.QDialog.exec
        for obj_name, fn in wrappers:
            for action in ("close", "reject", "accept"):
                def _auto_exec(dlg_self, _action=action):
                    C.QTimer.singleShot(0, getattr(dlg_self, _action))
                    return orig_exec(dlg_self)

                with mock.patch.object(W.QDialog, "exec", _auto_exec):
                    res = fn(win, win)
                self.assertEqual(res, action == "accept")
                C.QCoreApplication.sendPostedEvents(None, C.QEvent.DeferredDelete)
                self.app.processEvents()
                gc.collect()
                self.assertEqual(win.findChildren(W.QDialog, obj_name), [])

    def test_16_hidden_tray_close_quits_app_and_booked_select_switches_to_schedule(self) -> None:
        win_prev, _backend_prev = self._make_preview_window()
        win_prev.set_tab("booked")
        win_prev.select_episode("900002")
        self.app.processEvents()
        self.assertEqual(win_prev.tab, "schedule")
        self.assertEqual(win_prev.key, "900002")

        win_on, _backend_on, _orch = self._make_online_window()
        fake_tray = mock.Mock()
        fake_tray.isVisible.return_value = False
        win_on.tray = fake_tray
        with mock.patch.object(W.QApplication, "quit") as quit_mock:
            win_on.close()
            self.app.processEvents()
            quit_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
