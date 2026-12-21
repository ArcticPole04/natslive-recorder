"""Batch 2C (F-03): read-only ledger truth and desktop lost/pending states."""

from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from desktop.core import Episode, Planner, Result
from desktop.runtime import Runtime
from recorder.ledger import Ledger

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "sl863" / "ok.ts"
NOW = 1800000000
REQUEST = {"episode": "18326", "mode": "vod", "camera": "main", "quality": "best"}


def read_ledger(root):
    from recorder.ledger import read_ledger as reader

    return reader(root)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def show(eid: str = "18326") -> Episode:
    return Episode(
        eid,
        "#32 coming soon",
        "ピリッとやぶちゃん飯",
        "薮島朱音",
        "辛いもの好きのやぶちゃん",
        NOW,
        NOW + 3600,
    )


def make_archive(media: Path, plan_sha: str = "a" * 64):
    """Create a real VERIFIED archive through the isolated Ledger API."""
    data = FIXTURE.read_bytes()
    sha = digest(data)
    request = dict(REQUEST)
    ledger = Ledger(media)
    with ledger.lease(request, 1) as (rid, work):
        folder = work / "a000"
        folder.mkdir()
        raw = folder / "capture.ts"
        raw.write_bytes(data)
        ledger.note(
            rid,
            {"attempt": 0, "output": str(raw), "sha256": sha, "bytes": len(data)},
        )
        report = {
            "status": "VERIFIED",
            "exit_code": 0,
            "reasons": [],
            "coverage": "COMPLETE",
            "decode": "PASS",
            "product": str(raw),
            "product_sha256": sha,
            "product_bytes": len(data),
            "plan_sha256": plan_sha,
        }
        result = ledger.finish(rid, report)
    return request, rid, Path(result["product"]), sha, len(data), plan_sha


def make_reuse(media: Path, request, origin_rid, final, sha, size, plan_sha):
    ledger = Ledger(media)
    with ledger.lease(request, 1) as (rid, _work):
        report = {
            "status": "ALREADY_COMPLETE",
            "exit_code": 0,
            "reasons": [],
            "reused_run": origin_rid,
            "product": str(final),
            "product_sha256": sha,
            "product_bytes": size,
            "plan_sha256": plan_sha,
        }
        result = ledger.finish(rid, report)
    return rid, result


def corrupt(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 1
    path.write_bytes(data)


def done_planner(path: Path, final: Path, runs: list[str]) -> Planner:
    p = Planner(path)
    p.update([show()], NOW)
    p.book("18326", replay="yes")
    p.finish(
        "18326",
        Result("VERIFIED", "归档已核验", str(final), runs[0]),
        NOW + 1,
    )
    for rid in runs[1:]:
        p.note_run("18326", rid)
    return p


def runtime_for(p: Planner, media: Path) -> Runtime:
    return Runtime(
        p,
        {"paths": {"media_root": str(media)}},
        None,
        Mock(),
        Mock(),
    )


def sidecars(media: Path) -> list[str]:
    root = media / ".natslive"
    if not root.is_dir():
        return []
    return sorted(q.name for q in root.iterdir())


class ReadOnlyLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_missing_ledger_creates_no_directories_or_files(self):
        missing = self.root / "not-created" / "media"
        snap = read_ledger(missing)
        self.assertEqual(snap["status"], "unavailable")
        self.assertEqual(snap["runs"], {})
        self.assertFalse((self.root / "not-created").exists())
        empty = self.root / "empty"
        empty.mkdir()
        snap = read_ledger(empty)
        self.assertEqual(snap["status"], "unavailable")
        self.assertEqual(list(empty.rglob("*")), [])

    def test_existing_ledger_read_is_byte_identical_and_sidecar_free(self):
        media = self.root / "media"
        _request, rid, _final, _sha, _size, _plan = make_archive(media)
        db = media / ".natslive" / "recorder.sqlite"
        before_bytes = db.read_bytes()
        before_hash = digest(before_bytes)
        before_mtime = db.stat().st_mtime_ns
        before_files = sidecars(media)
        snap = read_ledger(media)
        self.assertEqual(snap["status"], "ok")
        self.assertEqual(snap["runs"][rid]["state"], "VERIFIED")
        self.assertEqual(snap["runs"][rid]["report"]["status"], "VERIFIED")
        self.assertEqual(digest(db.read_bytes()), before_hash)
        self.assertEqual(db.stat().st_mtime_ns, before_mtime)
        self.assertEqual(sidecars(media), before_files)
        self.assertFalse(
            any(q.suffix in (".wal", ".shm", ".journal") for q in (media / ".natslive").iterdir())
        )

    def test_corrupt_and_locked_ledger_are_unreadable_without_modification(self):
        media = self.root / "corrupt"
        media.mkdir()
        base = media / ".natslive"
        base.mkdir()
        db = base / "recorder.sqlite"
        db.write_bytes(b"this is not sqlite")
        before_hash = digest(db.read_bytes())
        before_mtime = db.stat().st_mtime_ns
        before_files = sidecars(media)
        snap = read_ledger(media)
        self.assertEqual(snap["status"], "unreadable")
        self.assertEqual(snap["runs"], {})
        self.assertEqual(digest(db.read_bytes()), before_hash)
        self.assertEqual(db.stat().st_mtime_ns, before_mtime)
        self.assertEqual(sidecars(media), before_files)

        locked = self.root / "locked"
        make_archive(locked)
        db2 = locked / ".natslive" / "recorder.sqlite"
        before_hash = digest(db2.read_bytes())
        before_mtime = db2.stat().st_mtime_ns
        before_files = sidecars(locked)
        con = sqlite3.connect(db2)
        try:
            con.execute("BEGIN EXCLUSIVE")
            snap = read_ledger(locked)
            self.assertEqual(snap["status"], "unreadable")
            self.assertEqual(snap["runs"], {})
            self.assertEqual(digest(db2.read_bytes()), before_hash)
            self.assertEqual(db2.stat().st_mtime_ns, before_mtime)
            self.assertEqual(sidecars(locked), before_files)
            con.rollback()
        finally:
            con.close()
        self.assertEqual(read_ledger(locked)["status"], "ok")


class LedgerDesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / "media"
        self.plan_path = self.root / "plan.json"

    def window(self, p: Planner, media: Path):
        from desktop.window import Window

        w = Window(p, offline=True)
        self.addCleanup(w.deleteLater)
        w.runtime = runtime_for(p, media)
        w.switch(2)
        self.app.processEvents()
        return w

    def test_corrupt_archive_reconcile_reopen_shows_lost_and_traceable(self):
        _request, origin, final, sha, size, plan_sha = make_archive(self.media)
        alias, _ = make_reuse(
            self.media, dict(REQUEST), origin, final, sha, size, plan_sha
        )
        p = done_planner(self.plan_path, final, [origin, alias])
        first = self.window(p, self.media)
        self.assertEqual(first.table.item(0, 2).text(), "已核验")
        self.assertTrue(first.reacquire_btn.isHidden())

        corrupt(final)
        result = Ledger(self.media).reconcile(full=True)
        self.assertEqual(result["states"].get("REUSE_INVALIDATED"), 1)
        self.assertEqual(result["run_states"].get("LOST"), 2)

        reopened = self.window(Planner(self.plan_path), self.media)
        self.assertEqual(reopened.table.rowCount(), 1)
        state = reopened.table.item(0, 2).text()
        self.assertIn("失效", state)
        self.assertIn("待核对", state)
        self.assertNotIn("已核验", state)
        self.assertNotIn("已核验", reopened.state.text())
        self.assertNotIn("已核验", reopened.report.text())
        self.assertIn("失效", reopened.state.text())
        self.assertIn("原片", reopened.report.text())
        self.assertFalse(reopened.reacquire_btn.isHidden())

        from desktop import window as window_module

        class FakeMenu:
            last = None

            def __init__(self, parent=None):
                self._actions = []
                FakeMenu.last = self

            def addAction(self, text, fn=None):
                self._actions.append(text)

            def actions(self):
                return self._actions

            def exec(self, *args):
                return None

        with patch.object(window_module.W, "QMenu", FakeMenu):
            reopened.outputs()
        labels = FakeMenu.last._actions
        self.assertTrue(any("原片" in x and "capture.ts" in x for x in labels), labels)
        self.assertTrue(
            any("失效回执" in x and origin in x and "verify.json" in x for x in labels),
            labels,
        )
        self.assertTrue(
            any("失效回执" in x and alias in x and "verify.json" in x for x in labels),
            labels,
        )
        self.assertFalse(any(x.startswith("已归档") for x in labels), labels)

    def test_reacquire_enters_backup_and_new_valid_run_restores_verified(self):
        _request, origin, final, sha, size, plan_sha = make_archive(self.media)
        alias, _ = make_reuse(
            self.media, dict(REQUEST), origin, final, sha, size, plan_sha
        )
        p = done_planner(self.plan_path, final, [origin, alias])
        corrupt(final)
        Ledger(self.media).reconcile(full=True)
        reopened = Planner(self.plan_path)
        w = self.window(reopened, self.media)
        self.assertFalse(w.reacquire_btn.isHidden())
        w.reacquire_btn.click()
        self.app.processEvents()
        task = reopened.tasks["18326"]
        self.assertEqual(task.phase, "backup")
        self.assertTrue(task.manual_replay)
        self.assertEqual(Planner(self.plan_path).tasks["18326"].phase, "backup")
        reopened.update([], NOW + 4000)
        self.assertEqual(reopened.tick(NOW + 4000, 1), [("vod", "18326")])

        _req2, fresh, fresh_final, _sha, _size, _plan = make_archive(
            self.media, plan_sha=plan_sha
        )
        reopened.finish(
            "18326",
            Result("VERIFIED", "归档已核验", str(fresh_final), fresh),
            NOW + 5000,
        )
        again = self.window(Planner(self.plan_path), self.media)
        self.assertEqual(again.table.item(0, 2).text(), "已核验")
        self.assertTrue(again.reacquire_btn.isHidden())

    def test_unreadable_or_missing_ledger_never_shows_verified(self):
        _request, origin, final, _sha, _size, _plan = make_archive(self.media)
        p = done_planner(self.plan_path, final, [origin])
        db = self.media / ".natslive" / "recorder.sqlite"
        raw = db.read_bytes()
        before_mtime = db.stat().st_mtime_ns

        db.write_bytes(b"broken ledger bytes")
        broken_hash = digest(db.read_bytes())
        broken_mtime = db.stat().st_mtime_ns
        broken_files = sidecars(self.media)
        w = self.window(Planner(self.plan_path), self.media)
        state = w.table.item(0, 2).text()
        self.assertIn("待核对", state)
        self.assertNotIn("已核验", state)
        self.assertIn("账本不可读", state)
        self.assertTrue(w.reacquire_btn.isHidden())
        self.assertEqual(digest(db.read_bytes()), broken_hash)
        self.assertEqual(db.stat().st_mtime_ns, broken_mtime)
        self.assertEqual(sidecars(self.media), broken_files)
        db.write_bytes(raw)

        missing_media = self.root / "never-created" / "media"
        missing = self.window(Planner(self.plan_path), missing_media)
        state = missing.table.item(0, 2).text()
        self.assertIn("待核对", state)
        self.assertNotIn("已核验", state)
        self.assertFalse(missing_media.exists())
        self.assertFalse((self.root / "never-created").exists())


if __name__ == "__main__":
    unittest.main()
