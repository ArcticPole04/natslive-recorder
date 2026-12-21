"""Exercise hard parent exit with a real child and grandchild, not a mocked process."""
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from recorder.ledger import Ledger


ROOT = Path(__file__).resolve().parents[1]
TARGET = {"episode": "18286", "camera": "main", "mode": "vod", "quality": "best"}


def native():
    import time
    Path("capture.ts").write_bytes(b"partial")
    folder = Path("tmp") / "capture"
    folder.mkdir(parents=True)
    (folder / "raw.m3u8").write_bytes(b"temporary callback fixture")
    (folder / "meta_selected.json").write_bytes(b"[]")
    Path("native.pid").write_text(str(os.getpid()), encoding="ascii")
    time.sleep(12)  # Finite safety bound even when the ownership test fails.


def owner(root):
    import hashlib
    import threading
    import time
    from types import SimpleNamespace
    from recorder import backend
    from recorder.supervisor import SupervisorConfig
    db = Ledger(root)
    with db.lease(TARGET, 1) as (rid, work):
        folder = work / "a000"
        folder.mkdir()
        item = dict(attempt=0, reason="RESOLVING")
        db.note(rid, item)
        def crash():
            for _ in range(200):
                if (folder / "native.pid").is_file() and (folder / "native.pid").stat().st_size:
                    os._exit(17)
                time.sleep(0.025)
        runner = SimpleNamespace(cfg=SupervisorConfig(), note=lambda row: db.note(rid, row),
                                 stop_event=threading.Event())
        backend.build_nm3u8dl_cmd = lambda *args: [sys.executable, "-B", str(Path(__file__).resolve()), "native"]
        plan = {"playlist": "fixture", "manifest_sha256": hashlib.sha256(b"fixture").hexdigest(),
                "plan_sha256": "fixture"}
        threading.Thread(target=crash, daemon=True).start()
        backend.capture(runner, folder, SimpleNamespace(mode="vod"), item, time.monotonic()+7, plan)


@unittest.skipUnless(os.name == "nt", "Windows Job Object")
class WindowsProcessOwnership(unittest.TestCase):
    def test_owner_hard_exit_stops_native_descendant_before_recovery(self):
        from ctypes import wintypes as w
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
        kernel.OpenProcess.restype = w.HANDLE
        kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
        kernel.CloseHandle.argtypes = (w.HANDLE,)
        scratch = ROOT / ".scratch"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as root:
            result = subprocess.run([sys.executable, "-B", "-m", "test_process_owner", "owner", root],
                                    cwd=ROOT / "tests", capture_output=True, timeout=15,
                                    env=dict(os.environ, PYTHONPATH=str(ROOT)))
            self.assertEqual(result.returncode, 17, result.stderr)
            path = next(Path(root).glob("runs/*/a000"))
            pid = int((path / "native.pid").read_text(encoding="ascii"))
            proc = kernel.OpenProcess(0x00100000, False, pid)
            if proc:
                try:
                    self.assertEqual(kernel.WaitForSingleObject(proc, 1500), 0, "orphan native recorder")
                finally:
                    kernel.CloseHandle(proc)
            else:
                self.assertEqual(ctypes.get_last_error(), 87)  # process no longer exists
            db = Ledger(root)
            with db.lease(TARGET, 1):
                self.assertEqual(db.reconcile()["states"]["INTERRUPTED"], 1)
                self.assertEqual((path / "capture.ts").read_bytes(), b"partial")
                self.assertFalse((path / "frozen.m3u8").exists())
                self.assertFalse((path / "tmp" / "capture" / "raw.m3u8").exists())
                self.assertFalse((path / "tmp" / "capture" / "meta_selected.json").exists())
                report = json.loads((path.parent / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(report["status"], "INTERRUPTED")
                self.assertNotEqual(report["attempts"][0]["pid"], pid)


if __name__ == "__main__":
    if sys.argv[1:] == ["native"]:
        native()
    elif sys.argv[1:2] == ["owner"]:
        owner(sys.argv[2])
    else:
        unittest.main()
