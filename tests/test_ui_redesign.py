"""Tests for Fluent 3 light/dark theme tokens, status semantics, layout, and watch.html alignment."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop import icons, theme
from desktop.app import preview
from desktop.core import Planner
from desktop.widgets import semantic_for_status
from tests._qt_helpers import destroy_window

ROOT = Path(__file__).resolve().parents[1]


class ThemeAndTokenTests(unittest.TestCase):
    def test_wcag_contrast_all_combinations_ge_4_5(self):
        fg_keys = (
            "text-primary",
            "text-secondary",
            "text-tertiary",
            "st-live",
            "st-success",
            "st-warning",
            "st-danger",
            "st-info",
            "st-neutral",
        )
        bg_keys = (
            "bg-canvas",
            "bg-layer",
            "bg-layer-alt",
            "bg-control",
            "bg-selected",
            "st-live-tint",
            "st-success-tint",
            "st-warning-tint",
            "st-danger-tint",
            "st-info-tint",
            "st-neutral-tint",
        )
        for mode in ("light", "dark"):
            for fg in fg_keys:
                for bg in bg_keys:
                    ratio = theme.contrast_ratio(
                        theme.token(mode, fg), theme.token(mode, bg)
                    )
                    self.assertGreaterEqual(
                        ratio,
                        4.5,
                        f"{mode} {fg} on {bg}: {ratio:.2f} < 4.5",
                    )

    def test_no_raw_hex_colors_in_window_py(self):
        src = (ROOT / "desktop" / "window.py").read_text(encoding="utf-8")
        # Ignore comments/docstrings; check for hex color literals like "#006d65"
        matches = re.findall(r'"#[0-9a-fA-F]{6}"|\'#[0-9a-fA-F]{6}\'', src)
        self.assertEqual(matches, [], f"Raw hex colors found in window.py: {matches}")

    def test_watch_html_aligned_with_theme_tokens(self):
        html = (ROOT / "desktop" / "assets" / "watch.html").read_text(encoding="utf-8")
        # Old palette removed
        self.assertNotIn("#0b1014", html.lower())
        self.assertNotIn("#10a396", html.lower())
        # Both dark and light tokens present
        self.assertIn("prefers-color-scheme: light", html)
        for key in ("bg-canvas", "bg-layer", "brand", "text-primary", "st-live-dot", "st-danger"):
            self.assertIn(f"--{key}: {theme.token('dark', key)}", html)
            self.assertIn(f"--{key}: {theme.token('light', key)}", html)


class StatusSemanticMappingTests(unittest.TestCase):
    def test_all_13_priority_rules(self):
        cases = [
            ("已失效 · 待核对", "danger", "warning", False),
            ("已失效·双机位", "danger", "warning", False),
            ("未完成", "danger", "dismiss_circle", False),
            ("待核对（账本无记录）", "warning", "question_circle", False),
            ("待核对（账本不可用）", "warning", "question_circle", False),
            ("待确认", "warning", "question_circle", False),
            ("疑似出演", "warning", "person_question", False),
            ("等待回放", "warning", "clock", False),
            ("部分完成·双机位", "warning", "circle_half", False),
            ("录制中", "live", "", True),
            ("录制中·双机位", "live", "", True),
            ("补录中", "live", "", True),
            ("直播中", "live", "", True),
            ("已核验", "success", "checkmark_circle", False),
            ("已预约", "info", "calendar", False),
            ("待开播", "info", "calendar", False),
            ("已取消", "neutral", "subtract_circle", False),
            ("未读", "info", "", True),
            ("已读", "neutral", "", False),
        ]
        for text, expected_sem, expected_icon, expected_dot in cases:
            with self.subTest(text=text):
                spec = semantic_for_status(text)
                self.assertEqual(spec.semantic, expected_sem)
                self.assertEqual(spec.icon, expected_icon)
                self.assertEqual(spec.dot, expected_dot)
                if expected_sem == "live":
                    self.assertEqual(spec.dot_token, "st-live-dot")
                    self.assertEqual(spec.fg_token, "st-live")


class ThemePersistenceAndWindowUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W

        cls.app = W.QApplication.instance() or W.QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.plan_path = self.root / "plan.json"

    def test_ui_theme_persistence_and_validation(self):
        # Legacy plan.json without ui_theme defaults to "system"
        self.plan_path.write_text(
            json.dumps({"episodes": {}, "tasks": {}, "follows": [], "notices": []}),
            encoding="utf-8",
        )
        p = Planner(self.plan_path)
        self.assertFalse(p.recovery_needed)
        self.assertEqual(p.ui_theme, "system")

        # Update to dark and reload
        p.update_settings(False, [], ui_theme="dark")
        self.assertEqual(Planner(self.plan_path).ui_theme, "dark")

        # Invalid value rejected
        with self.assertRaises(ValueError):
            p.update_settings(False, [], ui_theme="neon")
        self.assertEqual(p.ui_theme, "dark")

        # Rollback on save failure
        with patch.object(p, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.update_settings(False, [], ui_theme="light")
        self.assertEqual(p.ui_theme, "dark")

    def test_window_layout_monitor_empty_states_and_themes(self):
        from PySide6 import QtWidgets as W

        from desktop.window import Window

        p = Planner(self.plan_path)
        preview(p, 1_800_000_000)
        win = Window(p, offline=True)
        self.addCleanup(destroy_window, win)

        # Geometry & table density
        self.assertEqual(win.minimumWidth(), 960)
        self.assertEqual(win.minimumHeight(), 600)
        self.assertEqual(win.table.verticalHeader().defaultSectionSize(), 56)
        self.assertLessEqual(win.body.maximumHeight(), 120)

        # Monitor bar visible on tabs 0..2, hidden on tab 3; disk is "—" in offline preview
        self.assertFalse(win.monitor_bar.isHidden())
        self.assertEqual(win.monitor_bar.card_disk._value_lbl.text(), "—")
        win.switch(3)
        self.assertTrue(win.monitor_bar.isHidden())
        self.assertIn("关注出演者", win.empty.text())

        # Empty states across tabs & search
        win.switch(1)
        self.assertFalse(win.monitor_bar.isHidden())
        self.assertIn("还没有预约", win.empty.text())
        win.switch(2)
        self.assertIn("录制开始后", win.empty.text())
        win.switch(0)
        win.search.setText("__no_such_show__")
        self.app.processEvents()
        self.assertIn("没有匹配的节目", win.empty.text())
        win.search.clear()
        self.app.processEvents()

        # Both light and dark theme switching work cleanly
        for mode in ("light", "dark"):
            win._apply_ui_theme(mode)
            self.app.processEvents()
            self.assertEqual(theme.current_mode(), mode)
            pm = icons.pixmap("search", 16, color="text-secondary", mode=mode)
            self.assertFalse(pm.isNull())

        # Settings dialog retains exact SpinBox/ComboBox/CheckBox contracts + ui_theme_combo
        def drive_settings(dlg):
            self.assertEqual(len(dlg.findChildren(W.QSpinBox)), 2)
            self.assertIsNotNone(dlg.findChild(W.QComboBox, "quality_combo"))
            self.assertIsNotNone(dlg.findChild(W.QComboBox, "max_runtime_combo"))
            theme_cb = dlg.findChild(W.QComboBox, "ui_theme_combo")
            self.assertIsNotNone(theme_cb)
            first_cb = dlg.findChild(W.QCheckBox)
            self.assertIsNotNone(first_cb)
            self.assertIn("登录 Windows", first_cb.text())
            self.assertFalse(first_cb.isEnabled())
            idx = theme_cb.findData("dark")
            theme_cb.setCurrentIndex(idx)
            save_btn = next(b for b in dlg.findChildren(W.QPushButton) if "保存设置" in b.text())
            save_btn.click()
            return 0

        with patch.object(W.QDialog, "exec", drive_settings):
            win.settings()
        self.assertEqual(p.ui_theme, "dark")


if __name__ == "__main__":
    unittest.main()
