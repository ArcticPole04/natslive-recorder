"""WP1b: engine_worker keeps a single events.jsonl handle for the capture lifetime."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path((os.environ.get("NATSLIVE_TEST_TOOLS") or os.environ.get("P1_TEST_TOOLS") or ROOT / "tools"))
SL = TOOLS / "streamlink-8.6.3"


class EventJournalTests(unittest.TestCase):
    def load_worker(self):
        sl = str(SL)
        added = sl not in sys.path
        if added:
            sys.path.insert(0, sl)
        try:
            from recorder import engine_worker
            return engine_worker
        finally:
            if added and sl in sys.path:
                sys.path.remove(sl)

    def test_write_reuses_single_handle_and_flushes_each_line(self):
        worker = self.load_worker()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "events.jsonl"
        opens = []
        original_open = Path.open

        def counting_open(self, *args, **kwargs):
            if Path(self) == path:
                opens.append(1)
            return original_open(self, *args, **kwargs)

        with patch.object(Path, "open", counting_open):
            journal = worker.EventJournal(path)
            for i in range(3):
                journal.write({"event": "OBSERVED", "seq": i})
            self.assertEqual(len(opens), 1)
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 3)
            journal.close()
            journal.close()  # idempotent

    def test_capture_closes_journal_when_inner_capture_raises(self):
        worker = self.load_worker()
        created = []

        class FakeJournal:
            def __init__(self, path):
                self.closed = False
                created.append(self)

            def close(self):
                self.closed = True

        with patch.object(worker, "EventJournal", FakeJournal), \
                patch.object(worker, "_capture", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                worker.capture(None, {})
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)

    def test_capture_closes_journal_on_normal_return(self):
        worker = self.load_worker()
        created = []

        class FakeJournal:
            def __init__(self, path):
                self.closed = False
                created.append(self)

            def close(self):
                self.closed = True

        with patch.object(worker, "EventJournal", FakeJournal), \
                patch.object(worker, "_capture", return_value=0):
            self.assertEqual(worker.capture(None, {}), 0)
        self.assertTrue(created[0].closed)

    def test_second_write_does_not_reopen_after_first(self):
        worker = self.load_worker()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "events.jsonl"
        journal = worker.EventJournal(path)
        journal.write({"event": "A"})
        first = journal._fh
        journal.write({"event": "B"})
        self.assertIs(journal._fh, first)
        journal.close()
        self.assertIsNone(journal._fh)


if __name__ == "__main__":
    unittest.main()
