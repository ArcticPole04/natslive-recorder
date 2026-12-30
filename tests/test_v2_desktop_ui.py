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
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtTest
from PySide6 import QtWidgets as W

from desktop import dialogs, services, theme, widgets, window as win_mod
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
        if self._db is not None:
            raw = str(self._db.get_setting("output_dir") or "").strip()
            if raw:
                return Path(raw).resolve()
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
        return self._db.transition_job(
            job_id, ("BOOKED", "RUNNING", "HEALING_WAIT", "INTERRUPTED"), "CANCELLED"
        )

    def retry_job(self, job_id: str) -> dict:
        if self._db is None:
            raise LookupError(job_id)
        ok = self._db.transition_job(
            job_id,
            ("FAILED", "INTERRUPTED", "CANCELLED"),
            "BOOKED",
            retries=0,
            next_retry_at=None,
            last_error="",
        )
        if not ok:
            raise RuntimeError("JOB_NOT_RETRYABLE")
        job = self._db.get_job(job_id)
        if job is None:
            raise AssertionError(f"job not found after retry: {job_id}")
        return job

    def dismiss_job(self, job_id: str) -> bool:
        if self._db is None:
            return False
        return self._db.transition_job(job_id, ("FAILED", "INTERRUPTED"), "CANCELLED")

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

    def _wait_dialog_idle(self, dlg: W.QDialog, *, timeout_s: float = 3.0) -> None:
        deadline = time.monotonic() + timeout_s
        while getattr(dlg, "is_busy", lambda: False)():
            self.app.processEvents()
            if time.monotonic() >= deadline:
                raise AssertionError(f"Dialog {dlg.objectName()} stayed busy past {timeout_s}s")
            time.sleep(0.01)
        self.app.processEvents()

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

        # 5 tabs switch cleanly
        self.assertEqual(
            list(win.tab_buttons.keys()),
            ["schedule", "past", "booked", "library", "notices"],
        )
        for tab_key in ("schedule", "past", "booked", "library", "notices", "schedule"):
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

        with (
            mock.patch.object(G.QDesktopServices, "openUrl", return_value=False),
            mock.patch.object(dialogs, "_warn") as warn_mock,
        ):
            dlg.play_btn.click()
            self.assertIn("无法打开", win.status.text())
            warn_mock.assert_called_once()

        # Recycle moves to recycle bin and removes row
        with mock.patch.object(dialogs, "confirm_dialog", return_value=True):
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
            self._wait_dialog_idle(dlg)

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
            self._wait_dialog_idle(auth_dlg)
            save_mock.assert_called_once_with("demo-refresh-token", "demo-api-key", verify=True)

        # Add episode dialog with parent=False
        add_dlg = self._track(dialogs.build_add_episode_dialog(win, False))  # type: ignore[arg-type]
        add_dlg.ref_edit.setText("https://natslive.jp/episodes/900099")
        add_dlg.submit_btn.click()
        self._wait_dialog_idle(add_dlg)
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

        # Single stateful follow_btn toggles between 关注 and 已关注 accurately (FB-FEAT-02)
        self.assertFalse(hasattr(win, "unfollow_btn"))
        win.select_episode("900001")
        self.app.processEvents()
        self.assertIn("佐藤あおい", backend.get_follows())
        self.assertTrue(win.follow_btn.isEnabled())
        self.assertEqual(win.follow_btn.text(), "已关注")
        self.assertEqual(win.follow_btn.property("followed"), "true")
        win.follow_btn.click()
        self.app.processEvents()
        self.assertNotIn("佐藤あおい", backend.get_follows())
        self.assertEqual(win.follow_btn.text(), "关注")
        self.assertEqual(win.follow_btn.property("followed"), "false")
        win.follow_btn.click()
        self.app.processEvents()
        self.assertIn("佐藤あおい", backend.get_follows())
        self.assertEqual(win.follow_btn.text(), "已关注")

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
        self._wait_dialog_idle(add_dlg)

        self.assertEqual(len(orch.added_refs), 1)
        self.assertEqual(orch.added_refs[0]["mode"], "vod")
        # Dummy episode has historical end_ts <= now and is_live=False, so it opens in "past"
        self.assertEqual(win.tab, "past")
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
        dlg.save_btn.click()
        self.app.processEvents()
        self.assertEqual(dlg.msg_lbl.severity(), "error")
        self.assertIn("绝对路径", dlg.msg_lbl.text())
        self.assertEqual(dlg.out_dir_edit.property("invalid"), "true")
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

    def test_17_monitor_bar_booked_card_and_sync_error_visible_in_notices(self) -> None:
        win, backend, _orch = self._make_online_window()
        # MonitorBar uses Task Hub labels (no V1 「待核对」) and top nav shows 「任务中心」.
        self.assertEqual(win.monitor_bar.card_pending._title_lbl.text(), "待录/排队")
        self.assertEqual(win.tab_buttons["booked"].text(), "任务中心")
        self.assertNotIn("待核对", win.monitor_bar._summary_lbl.text())

        backend.db.upsert_episodes([
            {"eid": "880001", "gid": "g880001", "title": "Booked Show", "cast": "Alice", "series": "S1"},
            {"eid": "880002", "gid": "g880002", "title": "Running Show", "cast": "Bob", "series": "S2"},
            {"eid": "880003", "gid": "g880003", "title": "Interrupted Show", "cast": "Carol", "series": "S3"},
        ])
        backend.book_episode("880001", cameras=("main", "secondary"))
        backend.db.upsert_job("880002", camera="main", mode="live", state="RUNNING")
        backend.db.upsert_job("880003", camera="main", mode="live", state="INTERRUPTED")
        with backend._state_lock:
            backend._sync_error = "HTTP 502 upstream"
        win.render()
        self.app.processEvents()

        # 1 active RUNNING, 2 pending BOOKED (main + secondary), 1 attention task (strict 1:1 with Task Hub)
        self.assertEqual(win.monitor_bar.card_active._value_lbl.text(), "1")
        self.assertEqual(win.monitor_bar.card_pending._value_lbl.text(), "2")
        self.assertEqual(win.monitor_bar.card_error._value_lbl.text(), "1")
        self.assertFalse(win.alert_banner.isHidden())
        self.assertIn("服务暂时繁忙", win.alert_banner.summary_text())
        self.assertNotIn("HTTP 502", win.alert_banner.summary_text())
        self.assertEqual(win.diag_btn.property("alert"), "true")

        # Clicking 「待录/排队」 opens Task Hub -> scheduled sub-tab with exact 2 booked tasks.
        win.monitor_bar.card_clicked.emit("pending")
        self.app.processEvents()
        self.assertEqual(win.tab, "booked")
        self.assertEqual(win._task_subtab, "scheduled")
        self.assertEqual(win.table.rowCount(), 2)

        # Clicking 「异常」 opens Task Hub -> attention sub-tab when attention tasks exist.
        win.monitor_bar.card_clicked.emit("error")
        self.app.processEvents()
        self.assertEqual(win.tab, "booked")
        self.assertEqual(win._task_subtab, "attention")
        self.assertEqual(win.table.rowCount(), 1)

        # Notices tab still displays humanized sync error without raw HTTP code in main body.
        win.set_tab("notices")
        self.app.processEvents()
        self.assertGreaterEqual(win.table.rowCount(), 1)
        self.assertIn("服务暂时繁忙", win.table.item(0, 1).text())
        self.assertNotIn("HTTP_502", win.table.item(0, 1).text())

    def test_18_diagnostics_scroll_area_and_cards_not_squished(self) -> None:
        win, backend, _orch = self._make_online_window()
        fake_report = {
            "ok": False,
            "summary": "warn",
            "checks": [
                {
                    "key": "auth",
                    "label": "账号凭据",
                    "status": "fail",
                    "summary": "尚未接入凭据，请先完成登录导出",
                    "hint": "点击左下角打开账号接入完成设置",
                },
                {
                    "key": "ffmpeg",
                    "label": "FFmpeg 封装工具",
                    "status": "ok",
                    "summary": "已检测到可用 FFmpeg",
                    "hint": "",
                },
                {
                    "key": "output",
                    "label": "成片输出目录",
                    "status": "warn",
                    "summary": "目录尚未创建，首次录制时将自动创建",
                    "hint": "可在设置中自定义保存位置",
                },
            ],
            "bundle": "diag line\n" * 100,
        }
        with mock.patch.object(backend, "run_diagnostics", return_value=fake_report):
            dlg = self._track(dialogs.build_diagnostics_dialog(win, win))
            dlg.show()
            self._wait_dialog_idle(dlg)
            self.app.processEvents()
            scrolls = dlg.findChildren(W.QScrollArea)
            self.assertTrue(scrolls)
            before_card_heights = [card.height() for card in dlg.check_cards]
            dlg.tech_toggle.click()
            self.app.processEvents()
            self.assertFalse(dlg.tech_box.isHidden())
            # P1-12 + P1-9: dialog stays within max height grid, single outer scrollbar,
            # and full 100-line tech_box has zero clipped inner vertical overflow
            self.assertLessEqual(dlg.height(), widgets.MAX_DIALOG_HEIGHT)
            self.assertEqual(
                dlg.tech_box.verticalScrollBarPolicy(),
                C.Qt.ScrollBarAlwaysOff,
            )
            self.assertEqual(dlg.tech_box.verticalScrollBar().maximum(), 0)
            for card, prev_h in zip(dlg.check_cards, before_card_heights, strict=True):
                expected_h = (
                    card.heightForWidth(card.width())
                    if card.hasHeightForWidth()
                    else card.sizeHint().height()
                )
                self.assertGreaterEqual(card.height(), prev_h)
                self.assertGreaterEqual(card.height(), expected_h)
            dlg.tech_toggle.click()
            self.app.processEvents()
            self.assertTrue(dlg.tech_box.isHidden())

    def test_19_follow_and_unfollow_buttons_sync_and_click(self) -> None:
        win, backend = self._make_preview_window()
        win.show()
        backend.set_follows([])
        win.render()
        win.select_episode("900001")
        self.app.processEvents()

        self.assertFalse(hasattr(win, "unfollow_btn"))
        self.assertTrue(win.follow_btn.isEnabled())
        self.assertEqual(win.follow_btn.text(), "关注")
        self.assertEqual(win.follow_btn.property("followed"), "false")

        win.follow_btn.click()
        self.app.processEvents()
        self.assertIn("佐藤あおい", backend.get_follows())
        self.assertTrue(win.follow_btn.isEnabled())
        self.assertEqual(win.follow_btn.text(), "已关注")
        self.assertEqual(win.follow_btn.property("followed"), "true")

        win.follow_btn.click()
        self.app.processEvents()
        self.assertNotIn("佐藤あおい", backend.get_follows())
        self.assertEqual(win.follow_btn.text(), "关注")
        self.assertEqual(win.follow_btn.property("followed"), "false")

    def test_20_inline_star_replaces_inspector_important_chk(self) -> None:
        win, backend = self._make_preview_window()
        win.show()
        self.app.processEvents()
        self.assertFalse(hasattr(win, "important_chk"))

        # Find unstarred row for 900003
        target_row = -1
        for i, (kind, payload) in enumerate(win._rows):
            if kind == "episode" and str(payload.get("eid") or "") == "900003":
                target_row = i
                break
        self.assertGreaterEqual(target_row, 0)
        self.assertFalse(bool(win.table.item(target_row, 1).data(C.Qt.UserRole + 1)))

        idx = win.table.model().index(target_row, 1)
        vis_rect = win.table.visualRect(idx)
        star_center = widgets.EpisodeDelegate.star_rect(vis_rect).center()

        # Simulate clicking the star hit area directly on table viewport
        press = G.QMouseEvent(
            C.QEvent.MouseButtonPress,
            C.QPointF(star_center),
            C.QPointF(star_center),
            C.Qt.LeftButton,
            C.Qt.LeftButton,
            C.Qt.NoModifier,
        )
        handled = win.eventFilter(win.table.viewport(), press)
        self.assertTrue(handled)
        self.app.processEvents()

        self.assertIn("900003", backend.get_starred_eids())
        self.assertTrue(bool(win.table.item(target_row, 1).data(C.Qt.UserRole + 1)))

        # Booking automatically inherits important=True from star
        win.select_episode("900003")
        win.book_btn.click()
        self.app.processEvents()
        jobs = [j for j in backend.jobs_for_episode("900003") if j["state"] == "BOOKED"]
        self.assertTrue(jobs)
        self.assertTrue(bool(jobs[0].get("important")))

    def test_21_past_tab_lists_ended_desc_and_books_vod(self) -> None:
        win, backend = self._make_preview_window()
        import time as _time

        now = int(_time.time())
        backend.db.upsert_episodes(
            [
                {
                    "eid": "910001",
                    "gid": "gid-910001",
                    "title": "较早结束场次",
                    "program_id": "prog-p1",
                    "series": "过往系列",
                    "cast": "出演甲",
                    "start_ts": now - 20000,
                    "end_ts": now - 16000,
                    "is_live": False,
                    "cameras": ["main"],
                    "has_archive": True,
                },
                {
                    "eid": "910002",
                    "gid": "gid-910002",
                    "title": "最新结束场次",
                    "program_id": "prog-p2",
                    "series": "过往系列",
                    "cast": "出演乙",
                    "start_ts": now - 5000,
                    "end_ts": now - 1000,
                    "is_live": False,
                    "cameras": ["main"],
                    "has_archive": True,
                },
            ]
        )
        win.set_tab("past")
        self.app.processEvents()
        eids = [str(payload.get("eid") or "") for _k, payload in win._rows]
        self.assertIn("910001", eids)
        self.assertIn("910002", eids)
        self.assertLess(eids.index("910002"), eids.index("910001"))

        win.select_episode("910002")
        self.assertEqual(win.tab, "past")
        self.assertEqual(win.mode_box.currentData(), "auto")
        win.book_btn.click()
        self.app.processEvents()
        jobs = [j for j in backend.jobs_for_episode("910002") if j["state"] == "BOOKED"]
        self.assertTrue(jobs)
        self.assertEqual(jobs[0]["mode"], "vod")

    def test_22_splitter_min_width_and_not_collapsible(self) -> None:
        win, _backend = self._make_preview_window()
        win.show()
        self.app.processEvents()
        splitters = win.findChildren(W.QSplitter)
        self.assertTrue(splitters)
        sp = splitters[0]
        self.assertFalse(sp.childrenCollapsible())
        left = sp.widget(0)
        right = sp.widget(1)
        self.assertGreaterEqual(left.minimumWidth(), 480)
        self.assertGreaterEqual(right.minimumWidth(), 340)
        self.assertLessEqual(right.maximumWidth(), 680)

    def test_23_time_column_width_and_size_hint(self) -> None:
        win, _backend = self._make_preview_window()
        win.show()
        win.set_tab("schedule")
        self.app.processEvents()
        self.assertGreaterEqual(win.table.columnWidth(0), 116)
        self.assertEqual(
            win.table.horizontalHeader().sectionResizeMode(0),
            W.QHeaderView.Fixed,
        )
        delegate = win.table.itemDelegateForColumn(0)
        self.assertIsInstance(delegate, widgets.TimeOrReadDelegate)
        opt = W.QStyleOptionViewItem()
        idx = win.table.model().index(0, 0)
        hint = delegate.sizeHint(opt, idx)
        self.assertGreaterEqual(hint.width(), 116)
        self.assertGreaterEqual(hint.height(), 52)
        self.assertIn("JST", str(win.table.item(0, 0).toolTip() or ""))

        win.set_tab("library")
        self.app.processEvents()
        self.assertGreaterEqual(win.table.columnWidth(0), 118)
        win.set_tab("notices")
        self.app.processEvents()
        self.assertEqual(win.table.columnWidth(0), 100)

    def test_24_library_open_root_creates_missing_dir(self) -> None:
        missing_dir = self.tmp_path / "not_created_yet_recordings"
        self.assertFalse(missing_dir.exists())
        win, backend, orch = self._make_online_window()
        orch._out_dir = missing_dir
        backend.db.set_settings({"output_dir": str(missing_dir)})
        dlg = self._track(dialogs.build_library_dialog(win, win))

        with mock.patch.object(G.QDesktopServices, "openUrl", return_value=True) as open_mock:
            dlg.open_root_btn.click()
            self.app.processEvents()

        self.assertTrue(missing_dir.is_dir())
        open_mock.assert_called_once()
        called_url = open_mock.call_args[0][0]
        self.assertEqual(Path(called_url.toLocalFile()).resolve(), missing_dir.resolve())

    def test_25_bug05_enter_in_line_edit_never_triggers_header_close(self) -> None:
        win, _backend, _orch = self._make_online_window()

        for builder, edits_attr in (
            (dialogs.build_settings_dialog, ("out_dir_edit", "ffmpeg_edit")),
            (dialogs.build_auth_setup_dialog, ("refresh_edit", "api_key_edit")),
            (dialogs.build_add_episode_dialog, ("ref_edit",)),
        ):
            dlg = self._track(builder(win, win))
            dlg.show()
            self.app.processEvents()

            # UX-05: No redundant inner dialog_header / second close button.
            self.assertIsNone(dlg.findChild(W.QFrame, "dialog_header"))
            if builder is dialogs.build_auth_setup_dialog:
                dlg.manual_toggle.click()
                self.app.processEvents()

            rejected_calls: list[bool] = []
            dlg.rejected.connect(lambda _c=rejected_calls: _c.append(True))

            for attr in edits_attr:
                edit = getattr(dlg, attr)
                edit.setFocus()
                self.app.processEvents()
                # Empty / invalid submit should NOT trigger reject/close
                if attr == "out_dir_edit":
                    edit.setText("./relative_invalid")
                elif attr in ("refresh_edit", "api_key_edit", "ref_edit"):
                    edit.setText("")
                QtTest.QTest.keyClick(edit, C.Qt.Key_Return)
                self.app.processEvents()
                self.assertEqual(rejected_calls, [], f"Enter in {attr} triggered reject()")
            if builder is dialogs.build_settings_dialog:
                self.assertEqual(dlg.msg_lbl.severity(), "error")
                self.assertIn("绝对路径", dlg.msg_lbl.text())

    def test_26_bug03_bug12_2_add_episode_error_redacted_and_truncated(self) -> None:
        win, _backend, orch = self._make_online_window()
        dlg = self._track(dialogs.build_add_episode_dialog(win, win))
        long_noise = "x" * 4000
        raw_err = f"https://user:SUPER_PASS@example.com/path?token=SECRET_TOK {long_noise}"

        def _boom(_raw, **_kwargs):
            raise RuntimeError(raw_err)

        with mock.patch.object(orch, "add_episode_by_ref", side_effect=_boom):
            dlg.ref_edit.setText("900099")
            dlg.submit_btn.click()
            self._wait_dialog_idle(dlg)

        txt = dlg.msg_lbl.text()
        self.assertNotIn("SUPER_PASS", txt)
        self.assertNotIn("SECRET_TOK", txt)
        self.assertLessEqual(len(txt), 180)
        self.assertTrue(bool(dlg.msg_lbl.toolTip()))

    def test_27_bug04_auth_file_and_paste_clear_plaintext(self) -> None:
        win, _backend, _orch = self._make_online_window()
        cred_file = self.tmp_path / "cred_safe.json"
        cred_file.write_text(
            json.dumps({"refresh_token": "rt-secret-1", "api_key": "ak-secret-1"}),
            encoding="utf-8",
        )
        dlg = self._track(dialogs.build_auth_setup_dialog(win, win))
        with mock.patch.object(
            W.QFileDialog, "getOpenFileName", return_value=(str(cred_file), "JSON")
        ):
            dlg.choose_file_btn.click()
            self.app.processEvents()

        self.assertEqual(dlg.paste_edit.toPlainText(), "")
        self.assertEqual(dlg.refresh_edit.text(), "rt-secret-1")
        self.assertEqual(dlg.api_key_edit.text(), "ak-secret-1")
        self.assertIn("已识别并填入凭据", dlg.msg_lbl.text())

        # Manual paste + auto-parse clears paste area too
        dlg.refresh_edit.clear()
        dlg.api_key_edit.clear()
        dlg.paste_edit.setPlainText(
            json.dumps({"refresh_token": "rt-secret-2", "api_key": "ak-secret-2"})
        )
        parse_btn = next(
            b for b in dlg.findChildren(W.QPushButton) if b.text() == "自动识别"
        )
        parse_btn.click()
        self.app.processEvents()
        self.assertEqual(dlg.paste_edit.toPlainText(), "")
        self.assertEqual(dlg.refresh_edit.text(), "rt-secret-2")
        self.assertEqual(dlg.api_key_edit.text(), "ak-secret-2")
        self.assertIn("已识别并填入凭据", dlg.msg_lbl.text())

        # P1-4: Partial/invalid auto-parse preserves paste_edit so user can inspect & fix typos,
        # while closing/rejecting the dialog always wipes plaintext secrets.
        partial_text = '{"refresh_token": "ONLY_RT_SECRET_123456"}'
        dlg.paste_edit.setPlainText(partial_text)
        parse_btn.click()
        self.app.processEvents()
        self.assertEqual(dlg.paste_edit.toPlainText(), partial_text)
        self.assertIn(dlg.msg_lbl.severity(), ("error", "warning"))

        bad_json = '{"refresh_token": "BROKEN_TYPO'
        dlg.paste_edit.setPlainText(bad_json)
        parse_btn.click()
        self.app.processEvents()
        self.assertEqual(dlg.paste_edit.toPlainText(), bad_json)
        self.assertEqual(dlg.msg_lbl.severity(), "error")

        dlg.reject()
        self.app.processEvents()
        self.assertEqual(dlg.paste_edit.toPlainText(), "")
        self.assertEqual(dlg.refresh_edit.text(), "")
        self.assertEqual(dlg.api_key_edit.text(), "")

    def test_27b_m1_parse_episode_ref_no_raw_echo_for_non_url_or_bad_port(self) -> None:
        from recorder.metadata import parse_episode_ref

        for bad, secret in (
            ("abc?token=QUERY_SECRET_12345", "QUERY_SECRET_12345"),
            ("https://natslive.jp:token=PORT_SECRET_7788/episodes/123", "PORT_SECRET_7788"),
        ):
            with self.assertRaises(ValueError) as ctx:
                parse_episode_ref(bad)
            self.assertNotIn(secret, str(ctx.exception))

    def test_28_bug02_diagnostics_hides_healthy_db_card_and_surfaces_faults(self) -> None:
        win, backend, _orch = self._make_online_window()
        ok_report = {
            "ok": True,
            "summary": "ready",
            "checks": [
                {"key": "auth", "label": "账号凭据", "status": "ok", "summary": "ok", "hint": ""},
                {"key": "ffmpeg", "label": "FFmpeg 封装工具", "status": "ok", "summary": "ok", "hint": ""},
                {"key": "output_dir", "label": "成片输出目录", "status": "ok", "summary": "ok", "hint": ""},
                {"key": "database", "label": "节目表与本地记录", "status": "ok", "summary": "ok", "hint": ""},
            ],
            "bundle": "diag bundle with db_writable: True",
        }
        with mock.patch.object(backend, "run_diagnostics", return_value=ok_report):
            dlg_ok = self._track(dialogs.build_diagnostics_dialog(win, win))
            self._wait_dialog_idle(dlg_ok)
        self.assertEqual(len(dlg_ok.check_cards), 3)
        self.assertIn("db_writable", dlg_ok.tech_box.toPlainText())

        warn_report = {
            "ok": True,
            "summary": "limited",
            "checks": [
                {"key": "auth", "label": "账号凭据", "status": "ok", "summary": "ok", "hint": ""},
                {"key": "ffmpeg", "label": "FFmpeg 封装工具", "status": "ok", "summary": "ok", "hint": ""},
                {"key": "output_dir", "label": "成片输出目录", "status": "ok", "summary": "ok", "hint": ""},
                {"key": "database", "label": "节目表与本地记录", "status": "warn", "summary": "最近一次获取节目表失败", "hint": "稍后重试"},
            ],
            "bundle": "diag bundle warn",
        }
        with mock.patch.object(backend, "run_diagnostics", return_value=warn_report):
            dlg_warn = self._track(dialogs.build_diagnostics_dialog(win, win))
            self._wait_dialog_idle(dlg_warn)
        self.assertEqual(len(dlg_warn.check_cards), 4)
        self.assertTrue(
            any("节目表与本地记录" in lbl.text() for lbl in dlg_warn.check_cards[3].findChildren(W.QLabel))
        )

    def test_28b_icon_visual_buttons_have_tooltips_and_clean_icons(self) -> None:
        win, _backend = self._make_preview_window()
        for btn, tip_kw in (
            (win.custom_folder_btn, "自定义系列目录名"),
            (win.diag_btn, "环境自检"),
            (win.library_btn, "成片与存储"),
            (win.settings_btn, "设置"),
            (win.refresh_btn, "刷新节目表"),
        ):
            self.assertEqual(btn.text(), "")
            self.assertIn(tip_kw, btn.toolTip())
            self.assertFalse(btn.icon().isNull())

    def test_28c_vod_replay_uses_replay_terminology_not_booking(self) -> None:
        win, backend = self._make_preview_window()
        win.set_tab("past")
        self.app.processEvents()
        # Select archived past episode 900004 (unbooked)
        win.select_episode("900004")
        self.app.processEvents()
        self.assertEqual(win.booking_title_lbl.text(), "回放补录配置")
        self.assertEqual(win.book_btn.text(), "开始补录回放")
        self.assertTrue(win.auto_replay_chk.isHidden())
        self.assertEqual(win.status_pill.text(), "可补录回放")

        # Click to start VOD replay -> status becomes 等待补录, cancel button says 取消补录
        win.book_btn.click()
        self.app.processEvents()
        self.assertIn("回放补录", win.status.text())
        self.assertEqual(win.cancel_btn.text(), "取消补录")
        self.assertEqual(win.status_pill.text(), "等待补录")

        # Upcoming unbooked episode still says 预约录制
        win.set_tab("schedule")
        win.select_episode("900005")
        self.app.processEvents()
        self.assertEqual(win.booking_title_lbl.text(), "预约录制配置")
        self.assertEqual(win.book_btn.text(), "预约录制")
        self.assertFalse(win.auto_replay_chk.isHidden())

        # Switching upcoming episode's mode_box to vod updates button immediately
        win.mode_box.setCurrentIndex(win.mode_box.findData("vod"))
        self.app.processEvents()
        self.assertEqual(win.book_btn.text(), "开始补录回放")
        self.assertTrue(win.auto_replay_chk.isHidden())

        # Ended episode without archive shows 无可用回放, hides booking form, and offers async re-check
        win_on, backend_on, _orch = self._make_online_window()
        now_ts = int(time.time())
        backend_on.db.upsert_episodes(
            [
                {
                    "eid": "900100",
                    "gid": "gid-900100",
                    "title": "已结束无归档场次",
                    "program_id": "prog-e1",
                    "series": "过往系列",
                    "cast": "出演E",
                    "start_ts": now_ts - 7200,
                    "end_ts": now_ts - 3600,
                    "is_live": False,
                    "cameras": [],
                    "has_archive": False,
                    "live_status": "ENDED",
                    "archive_status": "unavailable",
                }
            ]
        )
        win_on.set_tab("past")
        win_on.select_episode("900100")
        self.app.processEvents()
        self.assertEqual(win_on.status_pill.text(), "无可用回放")
        self.assertTrue(win_on.booking_group.isHidden())
        self.assertTrue(win_on.book_btn.isHidden())
        self.assertFalse(win_on.check_archive_btn.isHidden())
        self.assertFalse(win_on.auto_replay_chk.isVisible())

    def test_29_bug07_bug08_notices_no_star_mark_read_local_time_and_jump(self) -> None:
        win, backend, _orch = self._make_online_window()
        backend.db.upsert_episodes(
            [
                {
                    "eid": "920001",
                    "gid": "gid-920001",
                    "title": "通知关联节目",
                    "program_id": "prog-n1",
                    "series": "通知系列",
                    "cast": "出演N",
                    "start_ts": 1900000000,
                    "end_ts": 1900003600,
                    "is_live": False,
                    "cameras": ["main"],
                    "has_archive": False,
                }
            ]
        )
        job = backend.db.upsert_job("920001", camera="main", mode="live", state="BOOKED")
        backend.db.add_notice(
            "info",
            "测试通知",
            "这是关联任务的通知内容",
            job_id=job["job_id"],
        )
        win.set_tab("notices")
        self.app.processEvents()
        self.assertGreaterEqual(win.table.rowCount(), 1)
        # No fake star on notice rows
        self.assertIs(win.table.item(0, 1).data(C.Qt.UserRole + 3), False)
        self.assertEqual(win.table.item(0, 0).text(), "未读")

        # Selecting unread notice marks it read and formats local time
        win.table.selectRow(0)
        self.app.processEvents()
        self.assertEqual(win.table.item(0, 0).text(), "已读")
        self.assertNotIn("T", win.time_lbl.text())
        self.assertNotIn("Z", win.time_lbl.text())
        self.assertEqual(win.tab_buttons["notices"].text(), "通知")

        # If backend enriches eid, view_episode_btn jumps to episode
        if win._selected_notice is not None and win._selected_notice.get("eid"):
            self.assertFalse(win.view_episode_btn.isHidden())
            win.view_episode_btn.click()
            self.app.processEvents()
            self.assertEqual(win.tab, "schedule")
            self.assertEqual(win.key, "920001")

    def test_30_bug09_bug10_bug11_bug12_polish(self) -> None:
        win, backend = self._make_preview_window()
        win.resize(1100, 560)
        win.show()
        self.app.processEvents()

        # BUG-12.4: No selection hides inspector_actions
        win.key = ""
        win._selected_library_item = None
        win._selected_notice = None
        win._render_inspector()
        self.app.processEvents()
        self.assertFalse(win.inspector_actions.isVisible())

        # BUG-12.3: 3-state theme cycle system -> dark -> light -> system
        backend.update_settings({"ui_theme": "system"})
        win.refresh_theme()
        win._toggle_theme()
        self.assertEqual(backend.get_setting("ui_theme"), "dark")
        win._toggle_theme()
        self.assertEqual(backend.get_setting("ui_theme"), "light")
        win._toggle_theme()
        self.assertEqual(backend.get_setting("ui_theme"), "system")

        # BUG-10: live + booked => "直播中 · 等待启动" with live semantic
        status_txt = win_mod._episode_status_text(
            {"is_live": True},
            [{"state": "BOOKED"}],
            [],
        )
        self.assertEqual(status_txt, "直播中 · 等待启动")
        self.assertEqual(widgets.semantic_for_status(status_txt).semantic, "live")

        # BUG-09: expanding adv_panel scrolls inspector down into view
        win.select_episode("900001")
        self.app.processEvents()
        self.assertTrue(win.adv_panel.isHidden())
        win.adv_toggle.click()
        self.app.processEvents()
        C.QCoreApplication.processEvents()
        self.assertFalse(win.adv_panel.isHidden())
        vbar = win.inspector_scroll.verticalScrollBar()
        self.assertGreaterEqual(vbar.maximum(), 0)

        # BUG-11: add_episode_dialog shows hint and updates button for vod mode
        add_dlg = self._track(dialogs.build_add_episode_dialog(win, win))
        self.assertIn("立即开始录制", add_dlg.hint_lbl.text())
        self.assertEqual(add_dlg.submit_btn.text(), "添加并预约")
        add_dlg.mode_combo.setCurrentIndex(add_dlg.mode_combo.findData("vod"))
        self.app.processEvents()
        self.assertEqual(add_dlg.submit_btn.text(), "添加并开始补录")

    def test_31_wave1_alert_banner_status_ttl_and_stop_running_confirm(self) -> None:
        win, backend, _orch = self._make_online_window()
        win.show()
        self.app.processEvents()

        # Baseline status has no trailing period
        self.assertEqual(win.status.text(), "就绪")

        # Transient status auto-clears back to baseline when timer fires
        win.set_status("已保存设置", level="success", ttl_ms=50)
        self.assertEqual(win.status.text(), "已保存设置")
        self.assertTrue(win._status_timer.isActive())
        win._restore_baseline_status()
        self.assertEqual(win.status.text(), "就绪")

        # SQLite readonly sync error displays humanized Chinese banner (zero raw English)
        with backend._state_lock:
            backend._sync_error = "attempt to write a readonly database"
        win.render()
        self.app.processEvents()
        self.assertFalse(win.alert_banner.isHidden())
        self.assertIn("无法写入", win.alert_banner.summary_text())
        self.assertNotIn("attempt to write", win.alert_banner.summary_text())

        # Dismiss hides banner for same error; race check: newer error B arriving before
        # dismissing displayed error A must NOT be swallowed on next render.
        with backend._state_lock:
            backend._sync_error = "HTTP 503 new outage"
        win.alert_banner._on_dismiss()
        win.render()
        self.app.processEvents()
        self.assertFalse(win.alert_banner.isHidden())
        self.assertIn("服务暂时繁忙", win.alert_banner.summary_text())
        self.assertNotIn("HTTP 503", win.alert_banner.summary_text())

        # Dismissing displayed 503 hides banner for 503; clearing sync_error resets state
        win.alert_banner._on_dismiss()
        win.render()
        self.assertTrue(win.alert_banner.isHidden())
        with backend._state_lock:
            backend._sync_error = ""
            backend._last_sync_at = time.time()
        win.render()
        self.assertTrue(win.alert_banner.isHidden())
        self.assertIn("上次刷新", win.status.text())

        # 2A: Stopping RUNNING job requires Chinese confirmation; cancelling BOOKED does not
        backend.db.upsert_episodes([
            {"eid": "930001", "gid": "g930001", "title": "Live Recording", "cast": "Host", "series": "S"},
            {"eid": "930002", "gid": "g930002", "title": "Queued Show", "cast": "Host", "series": "S"},
        ])
        backend.db.upsert_job("930001", camera="main", mode="live", state="RUNNING")
        backend.db.upsert_job("930002", camera="main", mode="live", state="BOOKED")
        win.render()

        win.select_episode("930001")
        self.app.processEvents()
        self.assertEqual(win.cancel_btn.text(), "停止录制")
        with mock.patch.object(dialogs, "confirm_dialog", return_value=False) as confirm_mock:
            win.cancel_btn.click()
            confirm_mock.assert_called_once()
        # Declining confirmation keeps RUNNING job intact
        self.assertEqual(backend.jobs_for_episode("930001")[0]["state"], "RUNNING")

        with mock.patch.object(dialogs, "confirm_dialog", return_value=True) as confirm_mock:
            win.cancel_btn.click()
            confirm_mock.assert_called_once()
        self.assertEqual(backend.jobs_for_episode("930001")[0]["state"], "CANCELLED")

        # BOOKED job cancels without modal confirmation
        win.select_episode("930002")
        self.app.processEvents()
        with mock.patch.object(dialogs, "confirm_dialog") as confirm_mock:
            win.cancel_btn.click()
            confirm_mock.assert_not_called()
        self.assertEqual(backend.jobs_for_episode("930002")[0]["state"], "CANCELLED")

    def test_32_wave2_context_toolbar_offline_disabled_and_zero_native_msgbox(self) -> None:
        # Offline preview: single disabled paradigm (no duplicate auth_btn, disabled online actions)
        win_prev, _backend_prev = self._make_preview_window()
        win_prev.show()
        self.app.processEvents()
        self.assertTrue(win_prev.auth_btn.isHidden())
        for btn in (win_prev.diag_btn, win_prev.library_btn, win_prev.refresh_btn, win_prev.add_btn):
            self.assertFalse(btn.isEnabled())
            self.assertIn("离线预览", btn.toolTip())
        # Single solid green Primary CTA: toolbar add_btn is NOT #primary
        self.assertNotEqual(win_prev.add_btn.objectName(), "primary")
        self.assertEqual(win_prev.book_btn.objectName(), "primary")

        # Context-driven toolbar per tab
        win_prev.set_tab("library")
        self.app.processEvents()
        self.assertTrue(win_prev.only_follows_chk.isHidden())
        self.assertTrue(win_prev.follow_btn.isHidden())
        self.assertTrue(win_prev.refresh_btn.isHidden())
        self.assertTrue(win_prev.add_btn.isHidden())
        self.assertFalse(win_prev.open_library_root_btn.isHidden())

        win_prev.set_tab("notices")
        self.app.processEvents()
        self.assertTrue(win_prev.only_follows_chk.isHidden())
        self.assertFalse(win_prev.mark_read_btn.isHidden())
        self.assertEqual(win_prev.table.horizontalHeaderItem(2).text(), "时间 / 操作")

        # Cross-tab selection isolation (High #1): selecting row 0 in schedule then switching
        # to notices must clear selection, show inspector_empty (no leaked book_btn), and accept click on row 0
        win_prev.set_tab("schedule")
        self.app.processEvents()
        win_prev.table.selectRow(0)
        self.app.processEvents()
        self.assertIs(win_prev.inspector_stack.currentWidget(), win_prev.inspector_content)
        win_prev.set_tab("notices")
        self.app.processEvents()
        self.assertEqual(win_prev.table.selectionModel().selectedRows(), [])
        self.assertIs(win_prev.inspector_stack.currentWidget(), win_prev.inspector_empty)
        self.assertFalse(win_prev.book_btn.isVisible())
        if win_prev.table.rowCount() > 0:
            rect = win_prev.table.visualRect(win_prev.table.model().index(0, 1))
            QtTest.QTest.mouseClick(win_prev.table.viewport(), C.Qt.LeftButton, pos=rect.center())
            self.app.processEvents()
            self.assertIsNotNone(win_prev._selected_notice)
            self.assertIs(win_prev.inspector_stack.currentWidget(), win_prev.inspector_content)
            self.assertFalse(win_prev.book_btn.isVisible())

        # Unselected inspector displays EmptyStateWidget instead of empty QTextEdit skeleton
        win_prev.set_tab("schedule")
        win_prev.key = ""
        win_prev._render_inspector()
        self.app.processEvents()
        self.assertIs(win_prev.inspector_stack.currentWidget(), win_prev.inspector_empty)

        # Offline settings disables stay_awake_chk with explanation
        s_dlg = self._track(dialogs.build_settings_dialog(win_prev, win_prev))
        stay_chk = s_dlg.findChild(W.QCheckBox, "stay_awake_chk")
        self.assertIsNotNone(stay_chk)
        self.assertFalse(stay_chk.isEnabled())

        # Shared mode/camera options between Inspector & Add Episode dialog (P1-14)
        win_on, _b_on, _o_on = self._make_online_window()
        add_dlg = self._track(dialogs.build_add_episode_dialog(win_on, win_on))
        insp_modes = [win_on.mode_box.itemText(i) for i in range(win_on.mode_box.count())]
        add_modes = [add_dlg.mode_combo.itemText(i) for i in range(add_dlg.mode_combo.count())]
        self.assertEqual(insp_modes, add_modes)

        # Dialog height grid clamp across all 5 builders (P1-12)
        for builder in (
            dialogs.build_settings_dialog,
            dialogs.build_library_dialog,
            dialogs.build_diagnostics_dialog,
            dialogs.build_auth_setup_dialog,
            dialogs.build_add_episode_dialog,
        ):
            dlg = self._track(builder(win_on, win_on))
            dlg.show()
            self.app.processEvents()
            self.assertLessEqual(dlg.height(), widgets.MAX_DIALOG_HEIGHT)

        # AST gate: zero native QMessageBox / QInputDialog calls anywhere in desktop/
        for py_file in (REPO_ROOT / "desktop").glob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr in ("QMessageBox", "QInputDialog"):
                    self.fail(f"Native {node.attr} still referenced in {py_file.name}:{node.lineno}")

    def test_33_wave3_contrast_gate_theme_icons_and_500_row_perf(self) -> None:
        # WCAG AA contrast ratios for both light & dark modes across full surface matrix
        for mode in ("light", "dark"):
            t = theme.TOKENS[mode]
            for bg_key in (
                "bg-canvas",
                "bg-layer",
                "bg-layer-alt",
                "bg-control",
                "bg-control-hover",
                "bg-selected",
            ):
                self.assertGreaterEqual(
                    theme.contrast_ratio(t["text-primary"], t[bg_key]), 7.0, (mode, bg_key)
                )
                self.assertGreaterEqual(
                    theme.contrast_ratio(t["text-secondary"], t[bg_key]), 4.5, (mode, bg_key)
                )
                self.assertGreaterEqual(
                    theme.contrast_ratio(t["text-tertiary"], t[bg_key]), 4.5, (mode, bg_key)
                )
                self.assertGreaterEqual(
                    theme.contrast_ratio(t["text-disabled"], t[bg_key]), 3.0, (mode, bg_key)
                )
        # SpinBox focus rule compensates padding so 2px ring never clips digits
        qss = theme.build_qss("light")
        self.assertIn("QSpinBox:focus", qss)
        self.assertIn("padding: 3px 27px 3px 0px;", qss)
        self.assertIn("QSpinBox QLineEdit", qss)
        sp_probe = self._track(widgets.spinbox(1, 8, 2))
        self.assertEqual(sp_probe.lineEdit().textMargins().left(), 11)

        # 3-state theme icons (sun / moon / dark_theme) are all valid non-null SVGs
        win, backend = self._make_preview_window()
        for pref in ("system", "dark", "light"):
            backend.update_settings({"ui_theme": pref})
            win.refresh_theme()
            self.assertFalse(win.theme_btn.icon().isNull())

        # De-noised 「待开播」 pill has no decorative icon
        self.assertEqual(widgets.semantic_for_status("待开播").icon, "")
        self.assertEqual(widgets.semantic_for_status("已预约").icon, "calendar")

        # 500-episode render performance & time sort toggle (Section 8 blind spot #3 & P2-8)
        win_on, backend_on, _orch = self._make_online_window()
        now_ts = int(time.time())
        bulk_eps = [
            {
                "eid": str(950000 + i),
                "gid": f"gid-{950000 + i}",
                "title": f"节目 #{i}",
                "program_id": f"p-{i % 10}",
                "series": f"系列 {i % 10}",
                "cast": f"出演 {i % 20}",
                "start_ts": now_ts + 3600 + i * 600,
                "end_ts": now_ts + 7200 + i * 600,
                "is_live": False,
                "cameras": ["main"],
                "has_archive": False,
            }
            for i in range(500)
        ]
        backend_on.db.upsert_episodes(bulk_eps)
        t0 = time.perf_counter()
        win_on.render()
        self.app.processEvents()
        elapsed = time.perf_counter() - t0
        self.assertGreaterEqual(win_on.table.rowCount(), 500)
        self.assertLess(elapsed, 2.0, f"500-row render took too long: {elapsed:.2f}s")
        self.assertEqual(win_on.table.horizontalHeaderItem(0).text(), "时间 ↑")
        first_asc = win_on.table.item(0, 1).text()
        win_on._on_header_clicked(0)
        self.app.processEvents()
        self.assertEqual(win_on.table.horizontalHeaderItem(0).text(), "时间 ↓")
        self.assertNotEqual(win_on.table.item(0, 1).text(), first_asc)

    def test_22_notice_folder_jump_and_vod_concurrency_setting(self) -> None:
        win, backend, _orch = self._make_online_window()
        win.show()

        # 1. Settings dialog exposes and saves vod_segment_threads (1..32, default 16)
        dlg = dialogs.build_settings_dialog(win, win)
        try:
            label_texts = [lbl.text() for lbl in dlg.findChildren(W.QLabel)]
            self.assertIn("直播下载并发数（1–10）", label_texts)
            self.assertIn("回放补录下载并发数（1–32）", label_texts)
            self.assertNotIn("VOD", " ".join(label_texts))
            self.assertEqual(dlg.vod_segment_threads_spin.value(), 16)
            self.assertEqual(dlg.vod_segment_threads_spin.maximum(), 32)
            dlg.vod_segment_threads_spin.setValue(24)
            dlg.save_btn.click()
            self.app.processEvents()
        finally:
            dlg.close()
            dlg.deleteLater()
            self.app.processEvents()
        self.assertEqual(backend.get_all_settings()["vod_segment_threads"], 24)

        # 2. Notices tab: cancelled VOD notice with staging cache shows folder button & opens staging dir
        backend.db.upsert_episodes([
            {
                "eid": "960101",
                "gid": "gid-960101",
                "title": "回放取消跳转目录测试",
                "program_id": "p-960",
                "series": "跳转测试系列",
                "cast": "出演A",
                "start_ts": int(time.time()) - 7200,
                "end_ts": int(time.time()) - 3600,
                "is_live": False,
                "cameras": ["main"],
                "has_archive": True,
            }
        ])
        job = backend.db.upsert_job("960101", camera="main", mode="vod", state="CANCELLED")
        staging_dir = backend.output_dir() / ".natslive_staging"
        staging_dir.mkdir(parents=True, exist_ok=True)
        (staging_dir / f"{job['job_id']}.ts").write_bytes(b"partial-vod")
        (staging_dir / f"{job['job_id']}.resume.json").write_text('{"version": 1}', encoding="utf-8")
        backend.db.add_notice(
            "info",
            "已取消回放录制：回放取消跳转目录测试",
            "任务已按用户请求停止，已保留断点续传缓存。",
            job_id=job["job_id"],
        )
        backend.db.add_notice("error", "纯系统异常通知", "无任务关联")

        win.set_tab("notices")
        win.render()
        self.app.processEvents()

        # Select the cancelled VOD notice (row 1 because notices are newest-first)
        cancel_row = -1
        sys_row = -1
        for r in range(win.table.rowCount()):
            title_txt = win.table.item(r, 1).text()
            if "已取消回放录制" in title_txt:
                cancel_row = r
            elif "纯系统异常通知" in title_txt:
                sys_row = r
        self.assertGreaterEqual(cancel_row, 0)
        self.assertGreaterEqual(sys_row, 0)

        win.table.selectRow(cancel_row)
        self.app.processEvents()
        self.assertFalse(win.open_folder_btn.isHidden())
        self.assertEqual(win.open_folder_btn.text(), "打开下载缓存目录")

        opened_urls: list[str] = []
        with mock.patch.object(
            win_mod.G.QDesktopServices,
            "openUrl",
            side_effect=lambda qurl: (opened_urls.append(qurl.toLocalFile()), True)[1],
        ):
            win.open_folder_btn.click()
            self.app.processEvents()
        self.assertEqual(len(opened_urls), 1)
        self.assertEqual(Path(opened_urls[0]).resolve(), staging_dir.resolve())

        # System notice without job_id/eid must keep open_folder_btn hidden
        win.table.selectRow(sys_row)
        self.app.processEvents()
        self.assertTrue(win.open_folder_btn.isHidden())

        # Episode-only notice (no job_id, series dir absent) falls back to existing output root
        eid_only_loc = backend.resolve_notice_location({"eid": "960101"})
        self.assertIsNotNone(eid_only_loc)
        self.assertEqual(eid_only_loc["kind"], "output")
        self.assertEqual(Path(eid_only_loc["folder"]).resolve(), backend.output_dir().resolve())
        self.assertEqual(eid_only_loc["label"], "打开下载目录")

    def test_23_settings_proxy_configuration_validation_hot_reload_and_redaction(self) -> None:
        win, backend, _orch = self._make_online_window()
        win.show()

        # 1. Default proxy mode is "system", proxy_url_edit hidden, dialog height <= 600px
        dlg = dialogs.build_settings_dialog(win, win)
        try:
            self.assertEqual(dlg.proxy_mode_combo.currentData(), "system")
            self.assertTrue(dlg.proxy_url_edit.isHidden())
            self.assertLessEqual(dlg.sizeHint().height(), 600)

            # Switching to custom reveals proxy_url_edit; empty URL blocked with inline feedback
            custom_idx = dlg.proxy_mode_combo.findData("custom")
            self.assertGreaterEqual(custom_idx, 0)
            dlg.proxy_mode_combo.setCurrentIndex(custom_idx)
            self.app.processEvents()
            self.assertFalse(dlg.proxy_url_edit.isHidden())

            dlg.proxy_url_edit.setText("")
            dlg.save_btn.click()
            self.app.processEvents()
            self.assertIn("请填写代理地址", dlg.msg_lbl.text())

            # Unsupported socks5 scheme blocked cleanly
            dlg.proxy_url_edit.setText("socks5://127.0.0.1:1080")
            dlg.save_btn.click()
            self.app.processEvents()
            self.assertIn("代理地址格式无效", dlg.msg_lbl.text())

            # NFKC malformed URL classifies as PROXY_CONFIG (not DB_CORRUPT) and leaks zero secret
            dlg.proxy_url_edit.setText("http://user\uff1aTopSecretPw123\uff20127.0.0.1:7890")
            dlg.save_btn.click()
            self.app.processEvents()
            self.assertIn("代理地址配置无效", dlg.msg_lbl.text())
            self.assertNotIn("TopSecretPw123", dlg.msg_lbl.text())
            self.assertNotIn("TopSecretPw123", dlg.msg_lbl.toolTip())

            # Valid credentialed HTTP proxy saves and hot-updates backend proxy config
            dlg.proxy_url_edit.setText("http://alice:SecretPass99@127.0.0.1:7890")
            dlg.save_btn.click()
            self.app.processEvents()
        finally:
            dlg.close()
            dlg.deleteLater()
            self.app.processEvents()

        saved = backend.get_all_settings()
        self.assertEqual(saved["proxy_mode"], "custom")
        self.assertEqual(saved["proxy_url"], "http://alice:SecretPass99@127.0.0.1:7890")
        self.assertEqual(backend._current_proxy_config(), ("custom", "http://alice:SecretPass99@127.0.0.1:7890"))

        # Diagnostics bundle MUST NOT leak proxy credentials!
        diag = backend.run_diagnostics(probe_write=False)
        self.assertEqual(diag["technical"]["proxy"], "custom:http://127.0.0.1:7890(auth)")
        self.assertNotIn("SecretPass99", diag["bundle"])
        self.assertNotIn("alice", diag["bundle"])

        # Re-open settings -> switches cleanly to "none" (direct)
        dlg2 = dialogs.build_settings_dialog(win, win)
        try:
            self.assertEqual(dlg2.proxy_mode_combo.currentData(), "custom")
            none_idx = dlg2.proxy_mode_combo.findData("none")
            dlg2.proxy_mode_combo.setCurrentIndex(none_idx)
            self.app.processEvents()
            self.assertTrue(dlg2.proxy_url_edit.isHidden())
            dlg2.save_btn.click()
            self.app.processEvents()
        finally:
            dlg2.close()
            dlg2.deleteLater()
            self.app.processEvents()

        self.assertEqual(backend.get_all_settings()["proxy_mode"], "none")
        self.assertEqual(backend._current_proxy_config()[0], "none")

    def test_36_wave1_ux05_ux01_single_titlebar_and_auth_dialog_ergonomics(self) -> None:
        win, _backend, _orch = self._make_online_window()
        for builder in (
            dialogs.build_auth_setup_dialog,
            dialogs.build_settings_dialog,
            dialogs.build_diagnostics_dialog,
            dialogs.build_library_dialog,
            dialogs.build_add_episode_dialog,
        ):
            dlg = self._track(builder(win, win))
            self.assertIsNone(dlg.findChild(W.QFrame, "dialog_header"))

        auth_dlg = self._track(dialogs.build_auth_setup_dialog(win, win))
        auth_dlg.show()
        self.app.processEvents()
        # Manual raw token fields start collapsed; msg_lbl is pinned outside QScrollArea.
        self.assertTrue(auth_dlg.manual_panel.isHidden())
        self.assertFalse(auth_dlg.scroll_area.isAncestorOf(auth_dlg.msg_lbl))
        # Password toggle buttons are >= 24x24 and keyboard focusable.
        for btn in (auth_dlg.refresh_toggle_btn, auth_dlg.api_key_toggle_btn):
            self.assertGreaterEqual(btn.width(), 24)
            self.assertGreaterEqual(btn.height(), 24)
            self.assertEqual(btn.focusPolicy(), C.Qt.StrongFocus)
        # Clicking save with empty fields auto-expands manual_panel and shows visible feedback.
        auth_dlg.save_btn.click()
        self.app.processEvents()
        self.assertFalse(auth_dlg.manual_panel.isHidden())
        self.assertEqual(auth_dlg.msg_lbl.severity(), "error")
        self.assertTrue(auth_dlg.msg_lbl.isVisible())
        # Msg label sits strictly inside the dialog viewport (not clipped off bottom).
        msg_bottom = auth_dlg.msg_lbl.mapTo(auth_dlg, C.QPoint(0, auth_dlg.msg_lbl.height())).y()
        self.assertLessEqual(msg_bottom, auth_dlg.height())
        # Password visibility toggle switches echoMode cleanly.
        self.assertEqual(auth_dlg.refresh_edit.echoMode(), W.QLineEdit.Password)
        auth_dlg.refresh_toggle_btn.click()
        self.app.processEvents()
        self.assertEqual(auth_dlg.refresh_edit.echoMode(), W.QLineEdit.Normal)

    def test_37_wave1_ux02_ux06_empty_states_and_search_clears_stale_inspector(self) -> None:
        win, backend, _orch = self._make_online_window()
        win.show()
        self.app.processEvents()
        base_snap = backend.snapshot()
        # 1) Cold-start syncing state never shows false "暂无匹配节目".
        syncing_snap = dict(
            base_snap,
            syncing=True,
            last_sync_at=None,
            sync_error="",
            episodes=[],
            jobs=[],
            artifacts=[],
            notices=[],
            active_streams=[],
            follows=[],
        )
        with mock.patch.object(backend, "snapshot", return_value=syncing_snap):
            win.render()
            self.app.processEvents()
        self.assertIn("正在获取最新节目表", win.empty_state.text())
        self.assertNotIn("调整搜索条件", win.empty_state.text())
        self.assertNotIn("点击左侧任意条目", win.inspector_empty.text())

        # 2) Cold-start unconfigured auth (auth_exists=False) offers "接入账号" primary action,
        #    while configured auth (auth_exists=True) with empty schedule offers "立即刷新"
        #    without redundantly invoking backend.auth_status() during render().
        idle_unauthed_snap = dict(syncing_snap, syncing=False, auth_exists=False)
        with (
            mock.patch.object(backend, "snapshot", return_value=idle_unauthed_snap),
            mock.patch.object(backend, "auth_status", side_effect=AssertionError("redundant auth_status call")),
        ):
            win.render()
            self.app.processEvents()
        self.assertIn("尚未接入账号", win.empty_state.text())
        self.assertTrue(win.empty_state._btn.isVisible())
        self.assertEqual(win.empty_state._btn.text(), "接入账号")

        idle_authed_snap = dict(syncing_snap, syncing=False, auth_exists=True)
        with (
            mock.patch.object(backend, "snapshot", return_value=idle_authed_snap),
            mock.patch.object(backend, "auth_status", side_effect=AssertionError("redundant auth_status call")),
        ):
            win.render()
            self.app.processEvents()
        self.assertIn("暂未获取到节目表", win.empty_state.text())
        self.assertTrue(win.empty_state._btn.isVisible())
        self.assertEqual(win.empty_state._btn.text(), "立即刷新")

        # 3) UX-06: Preview window search with no match clears stale key & inspector, offers "清空筛选".
        win_prev, _backend_prev = self._make_preview_window()
        self.assertGreater(win_prev.table.rowCount(), 0)
        win_prev.table.selectRow(0)
        self.app.processEvents()
        self.assertTrue(bool(win_prev.key))
        self.assertIs(win_prev.inspector_stack.currentWidget(), win_prev.inspector_content)

        win_prev.search_edit.setText("不存在的艺人XYZ999")
        self.app.processEvents()
        self.assertEqual(win_prev.key, "")
        self.assertIs(win_prev.left_stack.currentWidget(), win_prev.empty_state)
        self.assertIs(win_prev.inspector_stack.currentWidget(), win_prev.inspector_empty)
        self.assertFalse(win_prev.follow_btn.isEnabled())
        self.assertNotIn("点击左侧任意条目", win_prev.inspector_empty.text())
        self.assertEqual(win_prev.empty_state._btn.text(), "清空筛选")
        # Clicking "清空筛选" restores rows cleanly.
        win_prev.empty_state._btn.click()
        self.app.processEvents()
        self.assertEqual(win_prev.search_edit.text(), "")
        self.assertIs(win_prev.left_stack.currentWidget(), win_prev.table)

        # 4) Combined empty follows + active search: clicking "查看全部节目" clears BOTH filters in one click.
        _backend_prev.update_settings({"follows": []})
        win_prev.search_edit.setText("不存在的艺人XYZ999")
        win_prev.only_follows_chk.setChecked(True)
        self.app.processEvents()
        self.assertIn("尚未关注任何出演者", win_prev.empty_state.text())
        self.assertEqual(win_prev.empty_state._btn.text(), "查看全部节目")
        win_prev.empty_state._btn.click()
        self.app.processEvents()
        self.assertFalse(win_prev.only_follows_chk.isChecked())
        self.assertEqual(win_prev.search_edit.text(), "")
        self.assertIs(win_prev.left_stack.currentWidget(), win_prev.table)
        self.assertGreater(win_prev.table.rowCount(), 0)

    def test_38_wave2_ux08_ux04_ux09_ux10_ux13_layout_and_table_polish(self) -> None:
        win, backend = self._make_preview_window()
        win.show()
        self.app.processEvents()

        # UX-08: Single-line status strip only (<= 36px, no 4 big cards), capped search box
        self.assertLessEqual(win.monitor_bar.height(), 36)
        self.assertEqual(win.monitor_bar.objectName(), "status_strip")
        self.assertLessEqual(win.search_edit.maximumWidth(), 520)

        # UX-04: Status column widened to >= 152px and StatusBadgeDelegate provides sizeHint
        self.assertGreaterEqual(win.table.columnWidth(2), 152)
        del_col2 = win.table.itemDelegateForColumn(2)
        self.assertIsInstance(del_col2, widgets.StatusBadgeDelegate)
        idx0 = win.table.model().index(0, 2)
        opt = W.QStyleOptionViewItem()
        self.assertGreaterEqual(del_col2.sizeHint(opt, idx0).width(), 152)

        # UX-09: Full-row hover tracking enabled on table viewport
        self.assertTrue(win.table.hasMouseTracking())
        self.assertTrue(win.table.viewport().hasMouseTracking())
        win._set_hovered_row(0)
        self.assertEqual(win.table.property("_hovered_row"), 0)
        win._set_hovered_row(-1)
        self.assertEqual(win.table.property("_hovered_row"), -1)

        # UX-10 + UX-13 + FB-FEAT-02: Sticky inspector header outside scroll with single follow toggle
        self.assertFalse(win.inspector_scroll.isAncestorOf(win.inspector_header))
        self.assertTrue(win.inspector_header.isAncestorOf(win.title_lbl))
        self.assertTrue(win.inspector_header.isAncestorOf(win.follow_btn))
        self.assertFalse(hasattr(win, "unfollow_btn"))

        # UX-04: Notice timestamp column renders without pill truncation
        win.set_tab("notices")
        self.app.processEvents()
        self.assertGreaterEqual(win.table.columnWidth(2), 152)

    def test_39_wave2_ux03_ux10_ux11_ux12_close_policy_geometry_and_dialogs(self) -> None:
        win, backend, _orch = self._make_online_window()
        win.show()
        self.app.processEvents()

        # UX-10: Persist & restore window_state clamped safely
        win.resize(1020, 680)
        win._save_window_state()
        saved_ws = backend.get_setting("window_state")
        self.assertIsInstance(saved_ws, dict)
        self.assertEqual(saved_ws["width"], 1020)
        self.assertEqual(saved_ws["height"], 680)

        # UX-03: close_action='ask' opens close_confirm_dialog; tray choice + remember persists 'tray'
        fake_tray = mock.MagicMock()
        fake_tray.isVisible.return_value = True
        win.tray = fake_tray

        orig_exec = W.QDialog.exec

        def _choose_tray_remember(dlg_self):
            dlg_self.remember_chk.setChecked(True)
            C.QTimer.singleShot(0, dlg_self.tray_btn.click)
            return orig_exec(dlg_self)

        with mock.patch.object(W.QDialog, "exec", _choose_tray_remember):
            win.close()
            self.app.processEvents()
        self.assertEqual(backend.get_setting("close_action"), "tray")
        self.assertTrue(win.isHidden())
        fake_tray.showMessage.assert_called_once()

        # UX-03: close_action='quit' exits cleanly without prompt
        backend.update_settings({"close_action": "quit"})
        win.show()
        self.app.processEvents()
        with mock.patch.object(W.QApplication, "quit") as quit_mock:
            win.close()
            self.app.processEvents()
            quit_mock.assert_called_once()

        # UX-10 + UX-11: Relaunched window restores saved size & multi-monitor secondary coordinates
        fake_primary = mock.MagicMock()
        fake_primary.availableGeometry.return_value = C.QRect(0, 0, 1920, 1080)
        fake_secondary = mock.MagicMock()
        fake_secondary.availableGeometry.return_value = C.QRect(-1920, 0, 1920, 1080)
        seed_backend = services.DesktopBackend(
            self.data_dir,
            offline=False,
            repo_root=REPO_ROOT,
            source=_DummySource(),  # type: ignore[arg-type]
            orchestrator=_DummyOrchestrator(self.out_dir),  # type: ignore[arg-type]
        )
        try:
            seed_backend.update_settings(
                {"window_state": {"x": -1800, "y": 100, "width": 1020, "height": 680, "maximized": False}}
            )
        finally:
            seed_backend.shutdown()
        with (
            mock.patch.object(G.QGuiApplication, "screenAt", return_value=fake_secondary),
            mock.patch.object(G.QGuiApplication, "screens", return_value=[fake_primary, fake_secondary]),
            mock.patch.object(G.QGuiApplication, "primaryScreen", return_value=fake_primary),
            mock.patch.object(win_mod.Window, "screen", return_value=fake_primary),
        ):
            win2, backend2, _orch2 = self._make_online_window()
        self.assertEqual(win2.width(), 1020)
        self.assertEqual(win2.height(), 680)
        self.assertEqual(win2.x(), -1800)
        self.assertEqual(win2.y(), 100)
        s_dlg = self._track(dialogs.build_settings_dialog(win2, win2))
        self.assertEqual(s_dlg.close_action_combo.currentData(), "quit")
        self.assertTrue(s_dlg.pages.widget(2).isAncestorOf(s_dlg.segment_threads_spin))
        self.assertTrue(s_dlg.pages.widget(2).isAncestorOf(s_dlg.vod_segment_threads_spin))
        self.assertFalse(s_dlg.pages.widget(1).isAncestorOf(s_dlg.segment_threads_spin))

        # UX-11: Add Episode dialog & INVALID_REF suggestion hide raw GID jargon
        add_dlg = self._track(dialogs.build_add_episode_dialog(win2, win2))
        add_labels = " ".join(lbl.text() for lbl in add_dlg.findChildren(W.QLabel))
        self.assertNotIn("GID", add_labels)
        self.assertNotIn("GID", add_dlg.ref_edit.placeholderText())
        u_invalid = services.humanize_error(ValueError("invalid episode reference"))
        self.assertNotIn("GID", u_invalid.summary)
        self.assertNotIn("GID", u_invalid.suggestion)

        # UX-11: Library dialog rejects regular file / nonexistent dir, accepts valid dir, and uses tooltip
        lib_dlg = self._track(dialogs.build_library_dialog(win2, win2))
        orig_out = Path(str(backend2.get_setting("output_dir"))).resolve()
        not_a_dir = self.tmp_path / "plain_file.txt"
        not_a_dir.write_text("x", encoding="utf-8")
        missing_dir = self.tmp_path / "does_not_exist_dir"
        for bad_target in (not_a_dir, missing_dir):
            with (
                mock.patch.object(W.QFileDialog, "getExistingDirectory", return_value=str(bad_target)),
                mock.patch.object(dialogs, "_warn") as warn_mock,
            ):
                lib_dlg.change_dir_btn.click()
                self.app.processEvents()
                warn_mock.assert_called_once()
            self.assertEqual(Path(str(backend2.get_setting("output_dir"))).resolve(), orig_out)

        new_out = (
            self.tmp_path
            / "new_library_out"
            / "very_long_series_archive_directory_segment_alpha"
            / "nested_season_2026_recordings_subpath_beta"
        )
        new_out.mkdir(parents=True)
        lib_dlg.show()
        self.app.processEvents()
        with mock.patch.object(
            W.QFileDialog, "getExistingDirectory", return_value=str(new_out)
        ):
            lib_dlg.change_dir_btn.click()
            self.app.processEvents()
        self.assertEqual(Path(str(backend2.get_setting("output_dir"))).resolve(), new_out.resolve())
        self.assertEqual(Path(lib_dlg.dir_lbl.toolTip()).resolve(), new_out.resolve())
        self.assertFalse(lib_dlg.dir_lbl.wordWrap())
        self.assertTrue(lib_dlg.dir_lbl.text().startswith("成片保存目录："))
        self.assertLessEqual(
            lib_dlg.dir_lbl.fontMetrics().horizontalAdvance(lib_dlg.dir_lbl.text()),
            lib_dlg.dir_lbl.contentsRect().width(),
        )
        lib_dlg.resize(640, 500)
        self.app.processEvents()
        self.assertLessEqual(
            lib_dlg.dir_lbl.fontMetrics().horizontalAdvance(lib_dlg.dir_lbl.text()),
            lib_dlg.dir_lbl.contentsRect().width(),
        )

        # UX-12: sync_window_titlebar is safe on offscreen without raising
        self.assertFalse(theme.sync_window_titlebar(win2, "dark"))

    def test_40_wave3_ux07_ux13_ux14_perf_alignment_keyboard_and_icons(self) -> None:
        from desktop import icons as icons_mod

        # UX-07: QSS & palette caching + vendored chevron_up SVGs
        theme.clear_cache()
        qss_dark_1 = theme.build_qss("dark")
        qss_dark_2 = theme.build_qss("dark")
        self.assertIs(qss_dark_1, qss_dark_2)
        self.assertIn("chevron_up_dark.svg", qss_dark_1)
        qss_light = theme.build_qss("light")
        self.assertIn("chevron_up_light.svg", qss_light)

        # UX-13: filter_chip spacing: 0px and QSpinBox nested QLineEdit reset
        self.assertRegex(qss_light, r"QCheckBox#filter_chip\s*\{[^}]*spacing:\s*0px;")
        self.assertRegex(qss_light, r"QSpinBox\s+QLineEdit\s*\{[^}]*border:\s*none;[^}]*padding:\s*0px;")

        # UX-07: Deferred init does not run refresh_schedule_async synchronously during __init__,
        # runs once after event loop tick, and aborts cleanly if closed before tick.
        with mock.patch.object(
            services.DesktopBackend, "refresh_schedule_async", return_value=True
        ) as sync_mock:
            win_fast, _b_fast, _o_fast = self._make_online_window()
            self.assertEqual(sync_mock.call_count, 0)
            self.assertIn("正在获取最新节目表", win_fast.empty_state._title_lbl.text())
            win_fast.shutdown_backend()
            self.app.processEvents()
            self.assertEqual(sync_mock.call_count, 0)

        with mock.patch.object(
            services.DesktopBackend, "refresh_schedule_async", return_value=True
        ) as sync_mock:
            win, _backend, _orch = self._make_online_window()
            self.assertEqual(sync_mock.call_count, 0)
            win.show()
            self.app.processEvents()
            self.assertEqual(sync_mock.call_count, 1)

        # UX-14: All 5 nav tabs are non-exclusive & StrongFocus (Tab-reachable), with Ctrl+1..5 shortcuts
        ordered_tabs = ("schedule", "past", "booked", "library", "notices")
        for idx, tab_key in enumerate(ordered_tabs, start=1):
            btn = win.tab_buttons[tab_key]
            self.assertFalse(btn.autoExclusive())
            self.assertEqual(btn.focusPolicy(), C.Qt.StrongFocus)
            self.assertIn(f"Ctrl+{idx}", btn.toolTip())

        # Clicking the already-active tab keeps it checked
        win.tab_buttons["schedule"].click()
        self.app.processEvents()
        self.assertTrue(win.tab_buttons["schedule"].isChecked())

        # Shortcuts Ctrl+1..5 switch tabs and keep exactly 1 checked
        self.assertEqual(len(win._tab_shortcuts), 5)
        for sc, expected_tab in zip(win._tab_shortcuts, ordered_tabs, strict=True):
            sc.activated.emit()
            self.app.processEvents()
            self.assertEqual(win.tab, expected_tab)
            checked = [k for k, b in win.tab_buttons.items() if b.isChecked()]
            self.assertEqual(checked, [expected_tab])

        # UX-13 + UX-14: Settings nav tabs non-exclusive/StrongFocus & out_dir_edit cursor at start with tooltip
        s_dlg = self._track(dialogs.build_settings_dialog(win, win))
        s_dlg.show()
        self.app.processEvents()
        nav_btns = [b for b in s_dlg.findChildren(W.QPushButton) if b.objectName() == "nav_item"]
        self.assertEqual(len(nav_btns), 4)
        for b in nav_btns:
            self.assertFalse(b.autoExclusive())
            self.assertEqual(b.focusPolicy(), C.Qt.StrongFocus)
        self.assertEqual(s_dlg.out_dir_edit.cursorPosition(), 0)
        self.assertEqual(s_dlg.out_dir_edit.toolTip(), s_dlg.out_dir_edit.text().strip())
        self.assertEqual(s_dlg.max_concurrent_spin.lineEdit().textMargins().left(), 11)
        s_dlg.pages.setCurrentIndex(1)
        self.app.processEvents()

        def _first_ink_x(widget: W.QWidget) -> int:
            img = widget.grab().toImage().convertToFormat(G.QImage.Format_RGB32)
            xs = [
                x
                for y in range(6, img.height() - 6)
                for x in range(3, img.width() - 30)
                if (img.pixelColor(x, y).red() + img.pixelColor(x, y).green() + img.pixelColor(x, y).blue()) < 500
            ]
            return min(xs) if xs else -1

        combo_x = _first_ink_x(s_dlg.quality_combo)
        spin_x = _first_ink_x(s_dlg.max_concurrent_spin)
        self.assertGreater(combo_x, 0)
        self.assertLessEqual(abs(combo_x - spin_x), 2)

        # UX-14: Dynamic DPR pixmap scaling (1.5x -> 24x24px) & distinct Normal vs Disabled icon pixmaps
        icons_mod.clear_cache()
        pm_150 = icons_mod.pixmap("wrench", 16, color="text-primary", mode="light", scale=1.5)
        self.assertEqual(pm_150.width(), 24)
        self.assertEqual(pm_150.height(), 24)
        self.assertAlmostEqual(pm_150.devicePixelRatio(), 1.5, places=2)

        ic = icons_mod.icon("wrench", 16, color="text-primary", mode="light", scale=1.5)
        img_normal = ic.pixmap(16, 16, G.QIcon.Mode.Normal).toImage()
        img_disabled = ic.pixmap(16, 16, G.QIcon.Mode.Disabled).toImage()
        self.assertFalse(img_normal.isNull())
        self.assertFalse(img_disabled.isNull())
        self.assertNotEqual(img_normal.constBits().tobytes(), img_disabled.constBits().tobytes())

    def test_41_wave2_task_hub_library_continuity_cross_year_and_default_dual_camera(self) -> None:
        import json
        from datetime import datetime, timezone

        win, backend, orch = self._make_online_window()
        win.show()
        self.app.processEvents()

        # FB-BUG-01 / FB-BUG-04: redundant top active_streams_bar completely removed
        self.assertFalse(hasattr(win, "active_streams_bar"))

        # Seed cross-year 2022 episode, known single-camera episode, and unknown-camera episode
        ts_2022 = int(datetime(2022, 9, 2, 11, 0, tzinfo=timezone.utc).timestamp())
        now_ts = int(time.time())
        backend.db.upsert_episodes([
            {
                "eid": "202201",
                "gid": "g202201",
                "title": "結女祭SPクッキング カレーでクッキングLive!",
                "series": "結女祭SP",
                "cast": "出演A",
                "start_ts": ts_2022,
                "end_ts": ts_2022 + 3600,
                "is_live": False,
                "has_archive": True,
                "cameras": ["main"],
            },
            {
                "eid": "202601",
                "gid": "g202601",
                "title": "未开播未知机位",
                "series": "测试系列",
                "cast": "出演B",
                "start_ts": now_ts + 3600,
                "end_ts": now_ts + 7200,
                "is_live": False,
                "cameras": [],
            },
        ])
        win.set_tab("past")
        self.app.processEvents()

        # FB-FEAT-03: 2022 episode shows explicit 4-digit year and widens Column 0 to 156px
        self.assertEqual(win.table.rowCount(), 1)
        self.assertTrue(win.table.item(0, 0).text().startswith("2022-"))
        self.assertEqual(win.table.columnWidth(0), 156)

        # FB-FEAT-04: Known single-camera defaults to 'main'; switching to unknown episode resets to 'both'
        win.select_episode("202201")
        self.app.processEvents()
        self.assertEqual(win.cam_combo.currentData(), "main")
        self.assertIn("仅提供主机位", win.multi_cam_lbl.text())

        win.select_episode("202601")
        self.app.processEvents()
        self.assertEqual(win.cam_combo.currentData(), "both")

        # Settings dialog & Add-episode dialog default to 'both' and persist default_camera
        s_dlg = self._track(dialogs.build_settings_dialog(win, win))
        self.assertEqual(s_dlg.default_camera_combo.currentData(), "both")
        add_dlg = self._track(dialogs.build_add_episode_dialog(win, win))
        self.assertEqual(add_dlg.cam_combo.currentData(), "both")

        # FB-FEAT-05: Task Hub 4 buckets + telemetry + retry/dismiss
        j_run = backend.db.upsert_job("202601", camera="main", mode="vod", state="RUNNING")
        j_sched = backend.db.upsert_job("202601", camera="secondary", mode="live", state="BOOKED")
        j_queue = backend.db.upsert_job("202201", camera="main", mode="vod", state="BOOKED")
        j_fail = backend.db.upsert_job("202201", camera="secondary", mode="live", state="FAILED")
        backend.db.transition_job(j_fail["job_id"], ("FAILED",), "FAILED", last_error="NO_CAMERA")

        fake_view = SimpleNamespace(
            job_id=j_run["job_id"],
            eid="202601",
            camera="main",
            mode="vod",
            title="未开播未知机位",
            staging_path=self.tmp_path / "staging.ts",
            output_dir=self.tmp_path,
            segment_index=None,
            run_token="tok1",
            bytes_written=20 * 1024 * 1024,
            segments_written=40,
            resumed_segments=0,
            segments_total=100,
            duration_s=200.0,
            expected_duration_s=500.0,
            speed_bps=2.0 * 1024 * 1024,
            reconnects=0,
            started_at=time.time() - 10.0,
        )
        with mock.patch.object(backend, "active_streams", return_value=[fake_view]):
            win.set_task_view("active")
            self.app.processEvents()
            self.assertEqual(win.table.rowCount(), 1)
            self.assertEqual(win.table.item(0, 0).text(), "40%")
            self.assertNotIn("object at 0x", win.table.item(0, 2).text())
            win.table.selectRow(0)
            self.app.processEvents()
            self.assertTrue(win.task_detail_card.isVisible())
            self.assertEqual(win.task_progress_bar.value(), 40)
            self.assertIn("40 / 100 段", win.task_metrics_lbl.text())

        win.set_task_view("scheduled")
        self.app.processEvents()
        self.assertEqual(win.table.rowCount(), 1)
        self.assertEqual(j_sched["job_id"], win._rows[0][1]["job_id"])

        win.set_task_view("queued")
        self.app.processEvents()
        self.assertEqual(win.table.rowCount(), 1)
        self.assertEqual(win.table.item(0, 0).text(), "#1")
        self.assertEqual(j_queue["job_id"], win._rows[0][1]["job_id"])

        win.set_task_view("attention")
        self.app.processEvents()
        self.assertEqual(win.table.rowCount(), 1)
        win.table.selectRow(0)
        self.app.processEvents()
        # Terminal NO_CAMERA hides retry button and keeps dismiss button
        self.assertFalse(win.task_retry_btn.isVisible())
        self.assertTrue(win.task_dismiss_btn.isVisible())
        self.assertIn("副机位", win.task_error_lbl.text())
        # Retryable error shows retry button
        backend.db.transition_job(j_fail["job_id"], ("FAILED",), "FAILED", last_error="ConnectionResetError")
        win.render()
        self.app.processEvents()
        self.assertTrue(win.task_retry_btn.isVisible())
        win.task_dismiss_btn.click()
        self.app.processEvents()
        self.assertEqual(win.table.rowCount(), 0)

        # Clear j_queue to DONE before checking library rebook availability
        backend.db.transition_job(j_queue["job_id"], ("BOOKED",), "DONE")
        # FB-BUG-03 + Library filter pills & TS manifest gap correspondence drawer
        art_file = self.tmp_path / "gap_demo.mp4"
        art_file.write_bytes(b"mp4")
        backend.db.record_artifact(
            j_queue["job_id"],
            eid="202201",
            camera="main",
            mode="vod",
            file_path=str(art_file),
            container="mp4",
            grade="USABLE",
            duration_s=1800.0,
            bytes_size=3_900_000_000,
            segments_total=100,
            segments_missing=1,
            missing_duration_s=8.0,
            continuity_json=json.dumps(
                {
                    "mode": "vod",
                    "ended_cleanly": True,
                    "playlist_start_seq": 0,
                    "playlist_total_segments": 100,
                    "segments_missing": 1,
                    "missing_duration_s": 8.0,
                    "duration_s": 1800.0,
                    "gaps": [
                        {
                            "seq": 50,
                            "duration_s": 8.0,
                            "reason": "FETCH_FAILED",
                            "playlist_index": 51,
                            "media_offset_s": 900.0,
                            "segment_uri": "seg_00050.ts",
                            "detail": "HTTP_404",
                        }
                    ],
                }
            ),
        )
        win.set_tab("library")
        self.app.processEvents()
        self.assertTrue(win.library_filter_wrap.isVisible())
        win.library_filter_buttons["COMPLETE"].click()
        self.app.processEvents()
        self.assertEqual(win.table.rowCount(), 0)
        win.library_filter_buttons["USABLE"].click()
        self.app.processEvents()
        self.assertEqual(win.table.rowCount(), 1)
        win.table.selectRow(0)
        self.app.processEvents()
        self.assertIn("00:15:00", win.desc_edit.toPlainText())
        self.assertNotIn("未收到完整结束标记", win.desc_edit.toPlainText())
        self.assertTrue(win.continuity_panel_wrap.isVisible())
        self.assertFalse(win.continuity_tech_frame.isVisible())
        win.continuity_toggle.click()
        self.app.processEvents()
        self.assertTrue(win.continuity_tech_frame.isVisible())
        self.assertIn("seg_00050.ts", win.continuity_tech_edit.toPlainText())
        self.assertTrue(win.rebook_vod_btn.isVisible())

        # Regression 1 (Finding #1): 1s pulse() with active streams MUST preserve expanded continuity drawer
        with mock.patch.object(backend, "active_streams", return_value=[fake_view]):
            win.pulse()
            self.app.processEvents()
        self.assertTrue(win.continuity_tech_frame.isVisible())

        # Regression 2 (Finding #4): Running/active job on same (eid, camera) MUST hide rebook_vod_btn
        backend.db.upsert_job("202201", camera="main", mode="vod", state="RUNNING")
        win.render()
        self.app.processEvents()
        self.assertFalse(win.rebook_vod_btn.isVisible())
        # Restore non-active state for clean assertions
        backend.db.transition_job(j_queue["job_id"], ("RUNNING",), "DONE")

        # Regression 3 (Finding #1): Task attention tech drawer stays expanded across pulse()
        backend.db.transition_job(j_fail["job_id"], ("CANCELLED",), "FAILED", last_error="NO_CAMERA")
        win.set_task_view("attention")
        self.app.processEvents()
        win.table.selectRow(0)
        self.app.processEvents()
        self.assertTrue(win.task_tech_toggle.isVisible())
        win.task_tech_toggle.click()
        self.app.processEvents()
        self.assertTrue(win.task_tech_box.isVisible())
        with mock.patch.object(backend, "active_streams", return_value=[fake_view]):
            win.pulse()
            self.app.processEvents()
        self.assertTrue(win.task_tech_box.isVisible())

        # Regression 4 (Finding #2): Theme switch refreshes follow_btn icon pixels for dark contrast
        backend.set_follows(["出演B"])
        win.select_episode("202601")
        self.app.processEvents()
        theme.apply_theme(self.app, "light")
        win.refresh_theme()
        light_bits = win.follow_btn.icon().pixmap(14, 14).toImage().constBits().tobytes()
        theme.apply_theme(self.app, "dark")
        win.refresh_theme()
        dark_bits = win.follow_btn.icon().pixmap(14, 14).toImage().constBits().tobytes()
        self.assertNotEqual(light_bits, dark_bits)
        theme.apply_theme(self.app, "light")
        win.refresh_theme()

        # Regression 5 (Final Gate #1): MonitorBar pending count stays strictly 1:1 with clicked landing sub-tab
        backend.db.upsert_job("202201", camera="main", mode="vod", state="BOOKED")
        win.render()
        self.app.processEvents()
        self.assertEqual(win.monitor_bar.card_pending._value_lbl.text(), "1")
        self.assertIn("另排队 1", win.monitor_bar.card_pending._sub_lbl.text())
        win.monitor_bar.card_clicked.emit("pending")
        self.app.processEvents()
        self.assertEqual(win.tab, "booked")
        self.assertEqual(win._task_subtab, "scheduled")
        self.assertEqual(win.table.rowCount(), 1)

        # Regression 6 (Final Gate #2): Multi-camera hint follows default_camera setting instead of hardcoding 'both'
        backend.db.upsert_episodes([
            {
                "eid": "202699",
                "gid": "g202699",
                "title": "多机位默认测试",
                "series": "测试系列",
                "cast": "出演C",
                "start_ts": now_ts + 7200,
                "end_ts": now_ts + 10800,
                "is_live": False,
                "cameras": ["main", "secondary"],
            }
        ])
        backend.update_settings({"default_camera": "main"})
        win.set_tab("schedule")
        win.select_episode("202699")
        self.app.processEvents()
        self.assertEqual(win.cam_combo.currentData(), "main")
        self.assertIn("仅主机位", win.multi_cam_lbl.text())
        self.assertNotIn("双机位", win.multi_cam_lbl.text())

    def test_42_wave3_frameless_chrome_zero_black_corners_and_controls(self) -> None:
        from desktop import chrome, windows

        # FB-BUG-02: QDialog QSS must not apply border-radius (prevents black Win32 corner artifacts)
        # and apply_dialog_shadow must be removed completely.
        self.assertFalse(hasattr(widgets, "apply_dialog_shadow"))
        for mode_name in ("light", "dark"):
            qss = theme.build_qss(mode_name)
            m = re.search(r"QDialog\s*\{([^}]*)\}", qss)
            self.assertIsNotNone(m)
            self.assertNotIn("border-radius", m.group(1))
            self.assertIn("QFrame#window_titlebar", qss)
            self.assertIn("QPushButton#window_close_btn", qss)

        # FB-FEAT-01: Main window is FramelessMainWindow with integrated WindowControlsBar
        win, _backend, _orch = self._make_online_window()
        self.assertIsInstance(win, chrome.FramelessMainWindow)
        self.assertIsNone(win.graphicsEffect())
        self.assertTrue(bool(win.windowFlags() & C.Qt.WindowType.FramelessWindowHint))
        self.assertIsInstance(win.window_controls, chrome.WindowControlsBar)
        self.assertIsNotNone(win.window_controls.min_btn)
        self.assertIsNotNone(win.window_controls.max_btn)
        self.assertIsNotNone(win.window_controls.close_btn)
        self.assertFalse(win.window_controls.close_btn.autoDefault())
        self.assertFalse(win.window_controls.close_btn.isDefault())
        win.show()
        self.app.processEvents()

        # Maximized state sync flips tooltip & icon cleanly
        win.window_controls.sync_maximized(True)
        self.assertEqual(win.window_controls.max_btn.toolTip(), "还原")
        win.window_controls.sync_maximized(False)
        self.assertEqual(win.window_controls.max_btn.toolTip(), "最大化")

        # Theme switch updates caption control icons
        theme.apply_theme(self.app, "light")
        win.refresh_theme()
        light_min = win.window_controls.min_btn.icon().pixmap(14, 14).toImage().constBits().tobytes()
        theme.apply_theme(self.app, "dark")
        win.refresh_theme()
        dark_min = win.window_controls.min_btn.icon().pixmap(14, 14).toImage().constBits().tobytes()
        self.assertNotEqual(light_min, dark_min)
        theme.apply_theme(self.app, "light")
        win.refresh_theme()

        # All 8 dialogs are FramelessDialog with 0 dialog_header, 1 window_titlebar (36px),
        # no graphicsEffect, and non-default close button.
        all_dialogs = [
            self._track(dialogs.build_settings_dialog(win, win)),
            self._track(dialogs.build_library_dialog(win, win)),
            self._track(dialogs.build_diagnostics_dialog(win, win)),
            self._track(dialogs.build_auth_setup_dialog(win, win)),
            self._track(dialogs.build_add_episode_dialog(win, win)),
            self._track(
                widgets.build_message_dialog(
                    win, "停止录制", "确定要停止当前录制吗？", severity="warning", confirm_text="停止录制", cancel_text="继续录制", danger=True
                )
            ),
            self._track(widgets.build_input_dialog(win, "重命名", "请输入目录名：")),
            self._track(widgets.build_close_confirm_dialog(win)),
        ]
        for dlg in all_dialogs:
            self.assertIsInstance(dlg, chrome.FramelessDialog)
            self.assertIsNone(dlg.graphicsEffect())
            self.assertTrue(bool(dlg.windowFlags() & C.Qt.WindowType.FramelessWindowHint))
            self.assertEqual(dlg.findChildren(W.QFrame, "dialog_header"), [])
            tbars = dlg.findChildren(W.QFrame, "window_titlebar")
            self.assertEqual(len(tbars), 1)
            self.assertEqual(tbars[0].height(), 36)
            close_btn = tbars[0].close_btn
            self.assertFalse(close_btn.autoDefault())
            self.assertFalse(close_btn.isDefault())

        # Real-pixel check: light-mode frameless message dialog has zero pure-black corner artifacts
        msg_dlg = all_dialogs[5]
        msg_dlg.show()
        self.app.processEvents()
        img = msg_dlg.grab().toImage().convertToFormat(G.QImage.Format_RGB32)
        w, h = img.width(), img.height()
        self.assertGreater(w, 200)
        self.assertGreater(h, 100)
        for cx, cy in ((0, 0), (1, 1), (w - 1, 0), (w - 2, 1), (0, h - 1), (w - 1, h - 1)):
            c = img.pixelColor(cx, cy)
            self.assertGreater(
                c.red() + c.green() + c.blue(),
                120,
                f"Unexpected dark/black corner pixel at ({cx},{cy}): {c.name()}",
            )

        # Open dialog titlebar icon refreshes automatically on theme switch
        tb_light = msg_dlg.titlebar.close_btn.icon().pixmap(14, 14).toImage().constBits().tobytes()
        theme.apply_theme(self.app, "dark")
        self.app.processEvents()
        tb_dark = msg_dlg.titlebar.close_btn.icon().pixmap(14, 14).toImage().constBits().tobytes()
        self.assertNotEqual(tb_light, tb_dark)
        theme.apply_theme(self.app, "light")

        # Return inside input dialog QLineEdit triggers accept, NOT titlebar close reject
        inp_dlg = all_dialogs[6]
        inp_dlg.show()
        self.app.processEvents()
        accepted_flag = [False]
        inp_dlg.accepted.connect(lambda: accepted_flag.__setitem__(0, True))
        inp_dlg.text_edit.setText("自定义目录")
        inp_dlg.text_edit.returnPressed.emit()
        self.app.processEvents()
        self.assertTrue(accepted_flag[0])

        # Maximize -> save -> restore preserves exact normal geometry without frame-margin drift
        win.resize(940, 620)
        self.app.processEvents()
        self.assertEqual((win.width(), win.height()), (940, 620))
        self.assertEqual(
            (win.saved_normal_geometry().width(), win.saved_normal_geometry().height()),
            (940, 620),
        )
        win.setWindowState(win.windowState() | C.Qt.WindowMaximized)
        self.app.processEvents()
        self.assertEqual(
            (win.saved_normal_geometry().width(), win.saved_normal_geometry().height()),
            (940, 620),
        )
        win._save_window_state()
        saved_state = win.backend.get_setting("window_state")
        self.assertEqual(saved_state.get("width"), 940)
        self.assertEqual(saved_state.get("height"), 620)
        self.assertTrue(saved_state.get("maximized"))
        win.setWindowState(win.windowState() & ~C.Qt.WindowMaximized)
        self.app.processEvents()

        # Win32 helper multi-monitor signed coordinate unpacking & safe no-op guards
        lp = ((-1920) & 0xFFFF) | (((-1080) & 0xFFFF) << 16)
        self.assertEqual(windows.unpack_win32_signed_xy(lp), (-1920, -1080))
        self.assertFalse(windows.apply_window_dwm_chrome(0, dark=True, frameless=True))
        self.assertEqual(windows.handle_win32_frameless_nccalcsize(0), (False, 0))
        self.assertIsNone(windows.hit_test_win32_resize_border(0, 0, 0, resizable=True))
        self.assertIsNone(windows.screen_to_client_win32(0, 10, 20))
        self.assertFalse(windows.post_syscommand_win32(0, windows.SC_MAXIMIZE))

    def test_43_v021_wave_a_scroll_preservation_and_single_snapshot_render(self) -> None:
        live_view = SimpleNamespace(
            job_id="job-live-scroll",
            eid="960000",
            camera="main",
            title="滚动测试直播",
            staging_path=self.out_dir / "scroll.ts",
            output_dir=self.out_dir,
            bytes_written=4096,
            segments_written=4,
            segments_total=None,
            duration_s=16.0,
            expected_duration_s=0.0,
            speed_bps=512_000.0,
            reconnects=0,
            started_at=time.time() - 10.0,
            run_token="tok-scroll",
            segment_index=None,
        )
        win, backend, _orch = self._make_online_window(active_views=[live_view])
        now_ts = int(time.time())
        bulk_eps = [
            {
                "eid": str(960000 + i),
                "gid": f"gid-{960000 + i}",
                "title": f"滚动测试节目 #{i}",
                "program_id": f"p-{i % 10}",
                "series": f"系列 {i % 10}",
                "cast": f"出演 {i % 20}",
                "start_ts": now_ts + 3600 + i * 600,
                "end_ts": now_ts + 7200 + i * 600,
                "is_live": i == 0,
                "cameras": ["main"],
                "has_archive": False,
            }
            for i in range(220)
        ]
        backend.db.upsert_episodes(bulk_eps)
        win.resize(1100, 680)
        win.show()
        win.render()
        self.app.processEvents()

        # Select top row, then scroll halfway down the 220-row table
        win.table.selectRow(0)
        self.app.processEvents()
        vbar = win.table.verticalScrollBar()
        self.assertGreater(vbar.maximum(), 100)
        target_scroll = vbar.maximum() // 2
        vbar.setValue(target_scroll)
        self.app.processEvents()
        self.assertEqual(vbar.value(), target_scroll)

        # Simulate 1Hz pulse() while active stream telemetry changes AND an episode title updates
        live_view.bytes_written += 8192
        win.pulse()
        self.app.processEvents()
        self.assertEqual(vbar.value(), target_scroll)

        # Even when row data mutates and forces table rebuild, scroll position is preserved
        bulk_eps[1]["title"] = "滚动测试节目 #1（已更新）"
        backend.db.upsert_episodes([bulk_eps[1]])
        win.render()
        self.app.processEvents()
        self.assertEqual(vbar.value(), target_scroll)
        self.assertEqual(win.key, "960000")

        # Switching tabs resets scroll cleanly to 0
        win.set_tab("booked")
        self.app.processEvents()
        self.assertEqual(vbar.value(), 0)
        win.set_tab("schedule")
        self.app.processEvents()
        self.assertEqual(vbar.value(), 0)

        # Single-snapshot render query budget: each table read happens at most once per render()
        counts = {"episodes": 0, "jobs": 0, "artifacts": 0, "active_streams": 0}
        orig_eps = backend.db.list_episodes
        orig_jobs = backend.db.list_jobs
        orig_arts = backend.db.list_artifacts
        orig_streams = backend.active_streams

        def _wrap_eps(*a, **kw):
            counts["episodes"] += 1
            return orig_eps(*a, **kw)

        def _wrap_jobs(*a, **kw):
            counts["jobs"] += 1
            return orig_jobs(*a, **kw)

        def _wrap_arts(*a, **kw):
            counts["artifacts"] += 1
            return orig_arts(*a, **kw)

        def _wrap_streams(*a, **kw):
            counts["active_streams"] += 1
            return orig_streams(*a, **kw)

        with (
            mock.patch.object(backend.db, "list_episodes", side_effect=_wrap_eps),
            mock.patch.object(backend.db, "list_jobs", side_effect=_wrap_jobs),
            mock.patch.object(backend.db, "list_artifacts", side_effect=_wrap_arts),
            mock.patch.object(backend, "active_streams", side_effect=_wrap_streams),
        ):
            win.render()
        self.assertEqual(counts["episodes"], 1)
        self.assertEqual(counts["jobs"], 1)
        self.assertEqual(counts["artifacts"], 1)
        self.assertEqual(counts["active_streams"], 1)

        # pulse() with an active stream fetches active_streams() once total (shared across watch_bridge & snapshot)
        counts["active_streams"] = 0
        with mock.patch.object(backend, "active_streams", side_effect=_wrap_streams):
            win.pulse()
        self.assertEqual(counts["active_streams"], 1)

        # Job-linked notice selected on notices tab still obeys single-snapshot query budget
        job = backend.db.upsert_job("960000", camera="main", mode="vod", state="FAILED")
        backend.db.add_notice("error", "任务失败提醒", "测试关联通知", job_id=job["job_id"])
        win.set_tab("notices")
        win.table.selectRow(0)
        self.app.processEvents()
        notice_counts = {"get_job": 0, "list_artifacts": 0, "get_episode": 0}
        orig_get_job = backend.db.get_job
        orig_get_ep = backend.db.get_episode

        def _wrap_get_job(*a, **kw):
            notice_counts["get_job"] += 1
            return orig_get_job(*a, **kw)

        def _wrap_list_arts(*a, **kw):
            notice_counts["list_artifacts"] += 1
            return orig_arts(*a, **kw)

        def _wrap_get_ep(*a, **kw):
            notice_counts["get_episode"] += 1
            return orig_get_ep(*a, **kw)

        win._notice_loc_cache = None
        with (
            mock.patch.object(backend.db, "get_job", side_effect=_wrap_get_job),
            mock.patch.object(backend.db, "list_artifacts", side_effect=_wrap_list_arts),
            mock.patch.object(backend.db, "get_episode", side_effect=_wrap_get_ep),
        ):
            win.render()
        self.assertEqual(notice_counts["get_job"], 0)
        self.assertEqual(notice_counts["list_artifacts"], 1)
        self.assertEqual(notice_counts["get_episode"], 0)

    def test_44_v021_wave_a_async_dialogs_nonblocking_and_close_safe(self) -> None:
        win, backend, orch = self._make_online_window()

        # 1. Diagnostics runs off UI thread: builder returns immediately while Qt timers still tick
        diag_report = {
            "ok": True,
            "summary": "ok",
            "checks": [
                {"key": "auth", "label": "账号凭据", "status": "ok", "summary": "正常", "hint": ""},
                {"key": "ffmpeg", "label": "FFmpeg", "status": "ok", "summary": "正常", "hint": ""},
            ],
            "bundle": "async diag bundle",
        }

        def _slow_diag(*_a, **_kw):
            time.sleep(0.18)
            return diag_report

        ticks = [0]
        probe_timer = C.QTimer(win)
        probe_timer.setInterval(20)
        probe_timer.timeout.connect(lambda: ticks.__setitem__(0, ticks[0] + 1))
        probe_timer.start()

        with mock.patch.object(backend, "run_diagnostics", side_effect=_slow_diag):
            t0 = time.perf_counter()
            diag_dlg = self._track(dialogs.build_diagnostics_dialog(win, win))
            open_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(open_ms, 120.0, f"build_diagnostics_dialog blocked UI thread: {open_ms:.1f}ms")
            self.assertTrue(diag_dlg.is_busy())
            self.assertFalse(diag_dlg.copy_btn.isEnabled())
            self._wait_dialog_idle(diag_dlg)
        self.assertGreaterEqual(ticks[0], 2, "Qt event loop failed to tick during async diagnostics")
        self.assertEqual(len(diag_dlg.check_cards), 2)
        self.assertTrue(diag_dlg.copy_btn.isEnabled())

        # 2. Auth save_auth runs off UI thread & tolerates dialog close mid-flight
        auth_done = threading.Event()

        def _slow_save(_rt, _ak, *, verify=True):
            time.sleep(0.16)
            auth_done.set()
            return {"status": "saved", "verify": verify}

        auth_dlg = self._track(dialogs.build_auth_setup_dialog(win, win))
        auth_dlg.refresh_edit.setText("rt-async-1")
        auth_dlg.api_key_edit.setText("ak-async-1")
        with mock.patch.object(backend, "save_auth", side_effect=_slow_save):
            t0 = time.perf_counter()
            auth_dlg.save_btn.click()
            click_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(click_ms, 100.0)
            self.assertTrue(auth_dlg.is_busy())
            self.assertFalse(auth_dlg.save_btn.isEnabled())
            # User closes dialog while background request is still in flight
            auth_dlg.reject()
            self.app.processEvents()
        self.assertTrue(auth_done.wait(timeout=2.0))
        self.app.processEvents()

        # 3. Add episode runs off UI thread & tolerates mid-flight close cleanly
        add_done = threading.Event()

        def _slow_add(*_a, **_kw):
            time.sleep(0.16)
            add_done.set()
            return {"eid": "900099", "episode": {"eid": "900099"}}

        add_dlg = self._track(dialogs.build_add_episode_dialog(win, win))
        add_dlg.ref_edit.setText("900099")
        with mock.patch.object(orch, "add_episode_by_ref", side_effect=_slow_add):
            t0 = time.perf_counter()
            add_dlg.submit_btn.click()
            click_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(click_ms, 100.0)
            self.assertTrue(add_dlg.is_busy())
            self.assertFalse(add_dlg.submit_btn.isEnabled())
            add_dlg.reject()
            self.app.processEvents()
        self.assertTrue(add_done.wait(timeout=2.0))
        probe_timer.stop()
        self.app.processEvents()

        # 4. Callback UI exception recovery: RuntimeError inside win.render() never leaves dialogs stuck busy
        #    AND never allows duplicate backend mutations after backend commit succeeded.
        auth_err_dlg = self._track(dialogs.build_auth_setup_dialog(win, win))
        auth_err_dlg.refresh_edit.setText("rt-cb-err")
        auth_err_dlg.api_key_edit.setText("ak-cb-err")
        with (
            mock.patch.object(backend, "save_auth", return_value={"status": "saved"}) as save_cb_mock,
            mock.patch.object(win, "render", side_effect=RuntimeError("render-boom")),
        ):
            auth_err_dlg.save_btn.click()
            self._wait_dialog_idle(auth_err_dlg)
            self.assertTrue(auth_err_dlg.save_btn.isEnabled())
            self.assertEqual(auth_err_dlg.save_btn.text(), "关闭")
            self.assertEqual(auth_err_dlg.msg_lbl.severity(), "error")
            self.assertFalse(auth_err_dlg.refresh_edit.isEnabled())
            # Clicking the button again closes cleanly without re-calling save_auth
            auth_err_dlg.save_btn.click()
            self.app.processEvents()
            self.assertEqual(save_cb_mock.call_count, 1)

        add_err_dlg = self._track(dialogs.build_add_episode_dialog(win, win))
        add_err_dlg.ref_edit.setText("900099")
        with (
            mock.patch.object(
                orch,
                "add_episode_by_ref",
                return_value={"eid": "900099", "episode": {"eid": "900099"}},
            ) as add_cb_mock,
            mock.patch.object(win, "render", side_effect=RuntimeError("render-boom")),
        ):
            add_err_dlg.submit_btn.click()
            self._wait_dialog_idle(add_err_dlg)
            self.assertTrue(add_err_dlg.submit_btn.isEnabled())
            self.assertEqual(add_err_dlg.submit_btn.text(), "关闭")
            self.assertEqual(add_err_dlg.msg_lbl.severity(), "error")
            self.assertFalse(add_err_dlg.ref_edit.isEnabled())
            # Clicking again closes cleanly without duplicate backend add_episode_by_ref
            add_err_dlg.submit_btn.click()
            self.app.processEvents()
            self.assertEqual(add_cb_mock.call_count, 1)

    def test_45_v021_wave_a_min_window_long_title_and_small_screen_restore(self) -> None:
        win, backend, _orch = self._make_online_window()
        long_title = "超长标题实测：" + "薮島朱音のピリッとやぶちゃん飯特別編・限定レシピ＆アフタートーク完全収録版" * 6
        self.assertGreaterEqual(len(long_title), 220)
        now_ts = int(time.time())
        backend.db.upsert_episodes(
            [
                {
                    "eid": "970001",
                    "gid": "gid-970001",
                    "title": long_title,
                    "program_id": "p-long",
                    "series": "ピリッとやぶちゃん飯",
                    "cast": "薮島朱音",
                    "description": "简介正文内容用于验证长标题不会挤爆下方滚动区。",
                    "start_ts": now_ts + 7200,
                    "end_ts": now_ts + 10800,
                    "is_live": False,
                    "cameras": ["main", "secondary"],
                    "has_archive": False,
                }
            ]
        )
        win.resize(940, 620)
        win.show()
        win.render()
        self.app.processEvents()

        # Worst-case AppBar badges at 940x620 minimum window: zero truncation
        win.tab_buttons["booked"].setText("任务中心 (99)")
        win.tab_buttons["notices"].setText("通知 (99)")
        win.auth_btn.setText("账号 · 权限提醒")
        self.app.processEvents()
        self.assertLessEqual(win.minimumSizeHint().width(), 940)
        for tab_key, btn in win.tab_buttons.items():
            self.assertGreaterEqual(
                btn.width(),
                btn.sizeHint().width(),
                f"Tab {tab_key} truncated at 940px: {btn.width()} < {btn.sizeHint().width()}",
            )
        self.assertGreaterEqual(win.auth_btn.width(), win.auth_btn.sizeHint().width())

        # 227+ char title stays inside sticky inspector_header, fully reachable via title_scroll + tooltip,
        # without crushing inspector_scroll below at 940x620.
        win.select_episode("970001")
        self.app.processEvents()
        self.assertTrue(win.inspector_header.isAncestorOf(win.title_lbl))
        self.assertEqual(win.title_lbl.text(), long_title)
        self.assertEqual(win.title_lbl.toolTip(), long_title)
        self.assertLessEqual(win.title_scroll.height(), 92)
        self.assertGreater(win.title_scroll.verticalScrollBar().maximum(), 0)
        self.assertGreaterEqual(win.inspector_scroll.height(), 150)

        # Multi-screen / split-screen restore when work area is smaller than 940x620
        small_avail = C.QRect(100, 50, 800, 540)
        fake_screen = mock.MagicMock()
        fake_screen.availableGeometry.return_value = small_avail
        backend.update_settings(
            {"window_state": {"x": 1600, "y": 900, "width": 1240, "height": 780, "maximized": False}}
        )
        with (
            mock.patch.object(G.QGuiApplication, "screenAt", return_value=fake_screen),
            mock.patch.object(G.QGuiApplication, "screens", return_value=[fake_screen]),
        ):
            win._restore_window_state()
            self.app.processEvents()
        self.assertLessEqual(win.width(), 800)
        self.assertLessEqual(win.height(), 540)
        self.assertGreaterEqual(win.x(), 100)
        self.assertGreaterEqual(win.y(), 50)
        self.assertLessEqual(win.x() + win.width(), 900)
        self.assertLessEqual(win.y() + win.height(), 590)

        # Returning to a full-size monitor restores the 940x620 design minimumSize
        large_avail = C.QRect(0, 0, 1920, 1080)
        large_screen = mock.MagicMock()
        large_screen.availableGeometry.return_value = large_avail
        with (
            mock.patch.object(G.QGuiApplication, "screenAt", return_value=large_screen),
            mock.patch.object(G.QGuiApplication, "screens", return_value=[large_screen]),
        ):
            win._restore_window_state()
            self.app.processEvents()
        self.assertEqual((win.minimumWidth(), win.minimumHeight()), (940, 620))

        # Ultra-small work area (< 320x240) clamps strictly within availableGeometry
        tiny_avail = C.QRect(10, 20, 300, 200)
        tiny_screen = mock.MagicMock()
        tiny_screen.availableGeometry.return_value = tiny_avail
        with (
            mock.patch.object(G.QGuiApplication, "screenAt", return_value=tiny_screen),
            mock.patch.object(G.QGuiApplication, "screens", return_value=[tiny_screen]),
        ):
            win._restore_window_state()
            self.app.processEvents()
        self.assertLessEqual(win.width(), 300)
        self.assertLessEqual(win.height(), 200)
        self.assertLessEqual(win.minimumWidth(), 300)
        self.assertLessEqual(win.minimumHeight(), 200)
        self.assertGreaterEqual(win.x(), 10)
        self.assertGreaterEqual(win.y(), 20)
        self.assertLessEqual(win.x() + win.width(), 310)
        self.assertLessEqual(win.y() + win.height(), 220)

    def test_46_v021_wave_b_a11y_focus_rings_keyboard_star_icons_and_live_watch(self) -> None:
        from urllib.parse import parse_qs, urlsplit
        from urllib.request import Request, urlopen
        from desktop import icons, live_watch

        # 1. Focus ring QSS coverage (including compound states) & >= 4.5:1 primary focus contrast
        for mode_name in ("light", "dark"):
            t = theme.TOKENS[mode_name]
            qss = theme.build_qss(mode_name)
            self.assertGreaterEqual(
                theme.contrast_ratio(t["text-on-brand"], t["brand-hover"]),
                4.5,
                f"Primary focus border contrast too low in {mode_name}",
            )
            for selector in (
                'QPushButton#primary[kb_focus="true"]',
                'QPushButton#subtle[kb_focus="true"]',
                'QPushButton#danger[kb_focus="true"]',
                'QPushButton#subtle_danger[kb_focus="true"]',
                'QPushButton#tab[kb_focus="true"]',
                'QPushButton#tab:checked[kb_focus="true"]',
                'QPushButton#subtab[kb_focus="true"]',
                'QPushButton#subtab[danger="true"]:checked[kb_focus="true"]',
                'QPushButton#follow_toggle[kb_focus="true"]',
                'QPushButton#follow_toggle[followed="true"][kb_focus="true"]',
                'QPushButton#auth_pill[kb_focus="true"]',
                'QPushButton#advanced_toggle[kb_focus="true"]',
                'QPushButton#nav_item[kb_focus="true"]',
                'QPushButton#icon_btn[kb_focus="true"]',
                'QPushButton#icon_btn[alert="true"][kb_focus="true"]',
                'QCheckBox#filter_chip[kb_focus="true"]',
                'QFrame#status_chip[kb_focus="true"]',
                'QFrame#status_chip[danger="true"][kb_focus="true"]',
                "QTextEdit:focus",
            ):
                self.assertIn(selector, qss, f"Missing focus rule {selector} in {mode_name} QSS")
            self.assertNotIn("QTableWidget:focus", qss, f"Legacy outer QTableWidget:focus border leaked in {mode_name}")

        # 2. SwitchCheckBox focus ring renders visually distinct pixels
        win, backend, _orch = self._make_online_window()
        now_ts = int(time.time())
        backend.db.upsert_episodes(
            [
                {
                    "eid": "980001",
                    "gid": "gid-980001",
                    "title": "无障碍焦点测试节目",
                    "program_id": "p-a11y",
                    "series": "无障碍测试系列",
                    "cast": "薮島朱音",
                    "start_ts": now_ts + 3600,
                    "end_ts": now_ts + 7200,
                    "is_live": False,
                    "cameras": ["main"],
                    "has_archive": False,
                }
            ]
        )
        win.show()
        win.render()
        self.app.processEvents()
        win.table.selectRow(0)
        self.app.processEvents()

        sw = win.auto_replay_chk
        sw.clearFocus()
        self.app.processEvents()
        qimg_u = sw.grab().toImage()
        img_unfocused = bytes(qimg_u.constBits())
        sw.setFocus(C.Qt.FocusReason.MouseFocusReason)
        self.app.processEvents()
        qimg_m = sw.grab().toImage()
        img_mouse_focused = bytes(qimg_m.constBits())
        self.assertEqual(img_unfocused, img_mouse_focused)
        sw.clearFocus()
        self.app.processEvents()
        sw.setFocus(C.Qt.FocusReason.TabFocusReason)
        self.app.processEvents()
        qimg_k = sw.grab().toImage()
        img_kb_focused = bytes(qimg_k.constBits())
        self.assertNotEqual(img_unfocused, img_kb_focused)

        # 3. MetricCard keyboard focusable, accessibleName populated, Space/Enter emits clicked
        card = win.monitor_bar.card_active
        self.assertEqual(card.focusPolicy(), C.Qt.StrongFocus)
        self.assertTrue(bool(card.accessibleName()))
        clicked_hits: list[str] = []
        win.monitor_bar.card_clicked.connect(clicked_hits.append)
        card.setFocus()
        self.app.processEvents()
        QtTest.QTest.keyClick(card, C.Qt.Key_Space)
        QtTest.QTest.keyClick(card, C.Qt.Key_Return)
        self.app.processEvents()
        self.assertEqual(clicked_hits, ["active", "active"])

        # 4. Table inline star is keyboard-reachable via Space / S on episode rows
        win.set_tab("schedule")
        self.app.processEvents()
        win.table.selectRow(0)
        win.table.setFocus()
        self.app.processEvents()
        self.assertNotIn("980001", backend.get_starred_eids())
        QtTest.QTest.keyClick(win.table, C.Qt.Key_Space)
        self.app.processEvents()
        self.assertIn("980001", backend.get_starred_eids())
        QtTest.QTest.keyClick(win.table, C.Qt.Key_S)
        self.app.processEvents()
        self.assertNotIn("980001", backend.get_starred_eids())

        # 5. Form buddies & accessible names on inspector + dialogs
        self.assertEqual(win.mode_box.accessibleName(), "录制模式")
        self.assertEqual(win.cam_combo.accessibleName(), "录制机位")
        self.assertEqual(win.search_edit.accessibleName(), "搜索节目或记录")
        auth_dlg = self._track(dialogs.build_auth_setup_dialog(win, win))
        self.assertEqual(auth_dlg.paste_edit.accessibleName(), "粘贴账号凭据内容")
        self.assertEqual(auth_dlg.refresh_edit.accessibleName(), "刷新凭据（Refresh Token）")
        self.assertEqual(auth_dlg.api_key_edit.accessibleName(), "接口密钥（API Key）")
        add_dlg = self._track(dialogs.build_add_episode_dialog(win, win))
        self.assertEqual(add_dlg.ref_edit.accessibleName(), "节目链接或场次号")

        settings_dlg = self._track(dialogs.build_settings_dialog(win, win))
        all_labels = settings_dlg.findChildren(W.QLabel)
        for obj_name in (
            "theme_combo",
            "close_action_combo",
            "proxy_mode_combo",
            "proxy_url_edit",
            "output_dir_edit",
            "container_combo",
            "ffmpeg_edit",
        ):
            ctrl = settings_dlg.findChild(W.QWidget, obj_name)
            self.assertIsNotNone(ctrl, f"Missing settings control {obj_name}")
            self.assertTrue(
                bool(ctrl.accessibleName()),
                f"Settings control {obj_name} missing accessibleName",
            )
            self.assertTrue(
                any(lbl.buddy() is ctrl for lbl in all_labels),
                f"Settings control {obj_name} missing buddy QLabel",
            )

        # 5b. watch.css shared dark/light CSS tokens match desktop/theme.py TOKENS 100%
        watch_css = (REPO_ROOT / "desktop" / "assets" / "watch.css").read_text(encoding="utf-8")
        dark_block = watch_css.split('html[data-theme="dark"] {', 1)[1].split("}", 1)[0]
        light_block = watch_css.split('html[data-theme="light"] {', 1)[1].split("}", 1)[0]
        shared_tokens = (
            "bg-canvas",
            "bg-layer",
            "bg-layer-alt",
            "bg-control",
            "bg-control-hover",
            "stroke-subtle",
            "stroke-default",
            "stroke-strong",
            "text-primary",
            "text-secondary",
            "text-tertiary",
            "text-on-brand",
            "brand",
            "brand-hover",
            "brand-tint",
            "st-live-dot",
            "st-danger",
            "st-danger-tint",
        )
        for tok_name in shared_tokens:
            self.assertIn(
                f"--{tok_name}: {theme.TOKENS['dark'][tok_name]};",
                dark_block,
                f"watch.css dark token drift for --{tok_name}",
            )
            self.assertIn(
                f"--{tok_name}: {theme.TOKENS['light'][tok_name]};",
                light_block,
                f"watch.css light token drift for --{tok_name}",
            )

        # 6. All 4 vendored chevron_*_light/dark.svg hex fills match theme.TOKENS['text-secondary']
        icons_dir = REPO_ROOT / "desktop" / "assets" / "icons"
        for direction in ("up", "down"):
            for mode_name in ("light", "dark"):
                svg_text = (icons_dir / f"chevron_{direction}_{mode_name}.svg").read_text(encoding="utf-8")
                expected_hex = theme.TOKENS[mode_name]["text-secondary"]
                self.assertIn(
                    f'fill="{expected_hex}"',
                    svg_text,
                    f"chevron_{direction}_{mode_name}.svg drifted from TOKENS[{mode_name}]['text-secondary']",
                )

        # 7. Mixed-DPI icons respect explicit screen DPR (1.25x vs 2.0x)
        scr_125 = mock.MagicMock()
        scr_125.devicePixelRatio.return_value = 1.25
        scr_200 = mock.MagicMock()
        scr_200.devicePixelRatio.return_value = 2.0
        pm_125 = icons.pixmap("star", 16, screen=scr_125)
        pm_200 = icons.pixmap("star", 16, screen=scr_200)
        self.assertEqual(pm_125.width(), 20)
        self.assertEqual(pm_200.width(), 32)

        # 8. GraphQL 400 allowlist rejection produces prominent protocol-change UserError
        gql_err = services.humanize_error("GraphQL HTTP 400 (operation rejected): query not in allowlist")
        self.assertEqual(gql_err.code, "GRAPHQL_ALLOWLIST_400")
        self.assertIn("协议", gql_err.summary)

        # 9. LiveWatchServer serves external watch.css / watch.js with strict CSP, encoded query & theme URL param
        srv = live_watch.LiveWatchServer(lambda: [])
        srv.start()
        try:
            url_light = srv.watch_page_url(episode_id="980001", theme_mode="light")
            self.assertIn("episode=980001", url_light)
            self.assertIn("theme=light", url_light)
            url_tricky = srv.watch_page_url(episode_id="123&theme=dark#frag", theme_mode="light")
            parsed_q = parse_qs(urlsplit(url_tricky).query)
            self.assertEqual(parsed_q.get("episode"), ["123&theme=dark#frag"])
            self.assertEqual(parsed_q.get("theme"), ["light"])
            with urlopen(Request(url_light), timeout=3.0) as resp:
                csp = resp.headers.get("Content-Security-Policy", "")
                self.assertNotIn("unsafe-inline", csp)
                self.assertIn("object-src 'none'", csp)
                self.assertIn("base-uri 'none'", csp)
                self.assertIn("form-action 'none'", csp)
            with urlopen(Request(f"{srv.base_url}/assets/watch.css"), timeout=3.0) as resp:
                self.assertIn("text/css", resp.headers.get("Content-Type", ""))
                self.assertIn(b'html[data-theme="light"]', resp.read())
            with urlopen(Request(f"{srv.base_url}/assets/watch.js"), timeout=3.0) as resp:
                self.assertIn("javascript", resp.headers.get("Content-Type", ""))
                self.assertIn(b"visibilitychange", resp.read())
        finally:
            srv.stop()

    def test_47_focus_visible_borders_and_episode_state_granularity(self) -> None:
        win, backend, _orch = self._make_online_window()
        now_ts = int(time.time())
        backend.db.upsert_episodes(
            [
                {
                    "eid": "990001",
                    "gid": "gid-990001",
                    "title": "回放已过期场次",
                    "program_id": "p-sg",
                    "series": "状态测试系列",
                    "cast": "薮島朱音",
                    "start_ts": now_ts - 7200,
                    "end_ts": now_ts - 3600,
                    "is_live": False,
                    "cameras": [],
                    "has_archive": False,
                    "live_status": "ENDED",
                    "archive_status": "unavailable",
                },
                {
                    "eid": "990002",
                    "gid": "gid-990002",
                    "title": "回放转码中场次",
                    "program_id": "p-sg",
                    "series": "状态测试系列",
                    "cast": "薮島朱音",
                    "start_ts": now_ts - 5400,
                    "end_ts": now_ts - 1800,
                    "is_live": False,
                    "cameras": [],
                    "has_archive": False,
                    "live_status": "ENDED",
                    "archive_status": "converting",
                },
                {
                    "eid": "990003",
                    "gid": "gid-990003",
                    "title": "Gold 专属回放场次",
                    "program_id": "p-sg",
                    "series": "状态测试系列",
                    "cast": "薮島朱音",
                    "start_ts": now_ts - 6000,
                    "end_ts": now_ts - 2400,
                    "is_live": False,
                    "cameras": [],
                    "has_archive": False,
                    "live_status": "ENDED",
                    "archive_status": "gold_required",
                },
                {
                    "eid": "990004",
                    "gid": "gid-990004",
                    "title": "官方已取消场次",
                    "program_id": "p-sg",
                    "series": "状态测试系列",
                    "cast": "薮島朱音",
                    "start_ts": now_ts + 3600,
                    "end_ts": now_ts + 7200,
                    "is_live": False,
                    "cameras": ["main"],
                    "has_archive": False,
                    "live_status": "SCHEDULED",
                    "is_cancelled": True,
                },
                {
                    "eid": "990005",
                    "gid": "gid-990005",
                    "title": "待定档节目场次",
                    "program_id": "p-sg",
                    "series": "状态测试系列",
                    "cast": "薮島朱音",
                    "start_ts": None,
                    "end_ts": None,
                    "is_live": False,
                    "cameras": [],
                    "has_archive": False,
                    "live_status": "PLANNING",
                },
            ]
        )
        win.show()

        # 1. :focus-visible on QTableWidget: MouseFocusReason leaves zero focus border, TabFocusReason paints crisp row focus
        win.set_tab("past")
        self.app.processEvents()
        win.table.selectRow(0)
        win.table.clearFocus()
        self.app.processEvents()
        win.table.setFocus(C.Qt.FocusReason.MouseFocusReason)
        self.app.processEvents()
        self.assertEqual(win.table.property("kb_focus"), "false")
        qimg_mouse = win.table.viewport().grab().toImage()
        img_mouse = bytes(qimg_mouse.constBits())

        win.table.clearFocus()
        self.app.processEvents()
        win.table.setFocus(C.Qt.FocusReason.TabFocusReason)
        self.app.processEvents()
        self.assertEqual(win.table.property("kb_focus"), "true")
        qimg_kb = win.table.viewport().grab().toImage()
        img_kb = bytes(qimg_kb.constBits())
        self.assertNotEqual(img_mouse, img_kb)

        # Uniform 2px focus frame on all 4 sides: left edge of focused row must not be thickened by 3px selection bar
        row_rect = win.table.visualRect(win.table.model().index(0, 0))
        brand_col = G.QColor(theme.token(theme.current_mode(), "brand"))
        mid_y = row_rect.center().y()
        left_brand_px = 0
        for dx in range(6):
            if qimg_kb.pixelColor(row_rect.left() + dx, mid_y) == brand_col:
                left_brand_px += 1
        top_brand_px = 0
        mid_x = row_rect.center().x()
        for dy in range(6):
            if qimg_kb.pixelColor(mid_x, row_rect.top() + dy) == brand_col:
                top_brand_px += 1
        self.assertGreater(top_brand_px, 0)
        self.assertEqual(left_brand_px, top_brand_px)

        # Mouse press clears kb_focus immediately
        QtTest.QTest.mousePress(win.table.viewport(), C.Qt.MouseButton.LeftButton, C.Qt.KeyboardModifier.NoModifier, C.QPoint(10, 10))
        self.app.processEvents()
        self.assertEqual(win.table.property("kb_focus"), "false")

        # 2. Past states: unavailable / converting / gold_required labels, tooltips, and booking guard
        win.select_episode("990001")
        self.app.processEvents()
        self.assertEqual(win.status_pill.text(), "无可用回放")
        self.assertIn("观看期限", win.status_pill.toolTip())
        self.assertTrue(win.booking_group.isHidden())
        self.assertTrue(win.book_btn.isHidden())
        self.assertFalse(win.check_archive_btn.isHidden())

        win.select_episode("990002")
        self.app.processEvents()
        self.assertEqual(win.status_pill.text(), "回放转码中")
        self.assertFalse(win.booking_group.isHidden())
        self.assertFalse(win.book_btn.isHidden())
        self.assertEqual(win.book_btn.text(), "加入等待补录")

        win.select_episode("990003")
        self.app.processEvents()
        self.assertEqual(win.status_pill.text(), "需 Gold 会员")
        self.assertIn("Gold", win.status_pill.toolTip())
        self.assertTrue(win.booking_group.isHidden())
        self.assertTrue(win.book_btn.isHidden())
        self.assertFalse(win.check_archive_btn.isHidden())

        # 3. Schedule states: cancelled & planning hide booking form; cancelled hides check_archive_btn
        win.set_tab("schedule")
        self.app.processEvents()
        win.select_episode("990004")
        self.app.processEvents()
        self.assertEqual(win.status_pill.text(), "场次已取消")
        self.assertTrue(win.booking_group.isHidden())
        self.assertTrue(win.book_btn.isHidden())
        self.assertTrue(win.check_archive_btn.isHidden())

        win.select_episode("990005")
        self.app.processEvents()
        self.assertEqual(win.status_pill.text(), "待定档")
        self.assertTrue(win.booking_group.isHidden())
        self.assertTrue(win.book_btn.isHidden())
        self.assertFalse(win.check_archive_btn.isHidden())

        # 4. Async 重新检查回放状态 disables button honestly across switched episodes while in-flight,
        # then updates DB and unlocks 开始补录回放 when archive becomes available
        win.set_tab("past")
        win.select_episode("990001")
        self.app.processEvents()

        probe_started = threading.Event()
        probe_release = threading.Event()

        def fake_refresh(eid: str) -> dict:
            probe_started.set()
            probe_release.wait(timeout=5.0)
            backend.db.upsert_episodes([
                {
                    "eid": eid,
                    "gid": f"gid-{eid}",
                    "title": "回放已过期场次",
                    "program_id": "p-sg",
                    "series": "状态测试系列",
                    "cast": "薮島朱音",
                    "start_ts": now_ts - 7200,
                    "end_ts": now_ts - 3600,
                    "is_live": False,
                    "cameras": ["main"],
                    "has_archive": True,
                    "live_status": "ENDED",
                    "archive_status": "available",
                }
            ])
            return {
                "episode": backend.db.get_episode(eid),
                "live_status": "ENDED",
                "archive_status": "available",
                "has_archive": True,
                "has_live": False,
                "is_cancelled": False,
            }

        with mock.patch.object(backend, "refresh_episode_status", side_effect=fake_refresh) as m_ref:
            win.check_archive_btn.click()
            self.assertTrue(probe_started.wait(timeout=3.0))
            self.app.processEvents()
            # Switching to another non-recordable episode while probe is in-flight disables button honestly
            win.select_episode("990003")
            self.app.processEvents()
            self.assertFalse(win.check_archive_btn.isEnabled())
            self.assertIn("其他场次", win.check_archive_btn.text())
            probe_release.set()
            deadline = time.monotonic() + 5.0
            while win._archive_probe_eid and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()
            m_ref.assert_called_once_with("990001")
            # Re-enabled on 990003 once probe completes
            self.assertTrue(win.check_archive_btn.isEnabled())
            self.assertEqual(win.check_archive_btn.text(), "重新检查回放状态")
        win.select_episode("990001")
        self.app.processEvents()
        self.assertEqual(win.status_pill.text(), "可补录回放")
        self.assertFalse(win.booking_group.isHidden())
        self.assertFalse(win.book_btn.isHidden())
        self.assertEqual(win.book_btn.text(), "开始补录回放")
        self.assertTrue(win.check_archive_btn.isHidden())


if __name__ == "__main__":
    unittest.main()
