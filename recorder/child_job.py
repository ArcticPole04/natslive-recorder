"""Tie the recording process tree to its Windows owner, including unclean owner exits."""
import os


class ChildJob:
    def __init__(self):
        self.handle = None
        if os.name != "nt":
            return
        import ctypes as c
        from ctypes import wintypes as w

        class BasicLimits(c.Structure):
            _fields_ = [("process_time", c.c_int64), ("job_time", c.c_int64),
                        ("flags", w.DWORD), ("min_ws", c.c_size_t), ("max_ws", c.c_size_t),
                        ("active", w.DWORD), ("affinity", c.c_size_t), ("priority", w.DWORD),
                        ("scheduling", w.DWORD)]

        class ExtendedLimits(c.Structure):
            _fields_ = [("basic", BasicLimits), ("io", c.c_uint64 * 6),
                        ("memory", c.c_size_t * 4)]

        dll = self.dll = c.WinDLL("kernel32", use_last_error=True)
        dll.CreateJobObjectW.argtypes = (c.c_void_p, w.LPCWSTR)
        dll.CreateJobObjectW.restype = w.HANDLE
        dll.SetInformationJobObject.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
        dll.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
        dll.CloseHandle.argtypes = (w.HANDLE,)
        self.handle = dll.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not dll.SetInformationJobObject(self.handle, 9, c.byref(limits), c.sizeof(limits)):
            error = c.get_last_error()
            self.close()
            raise c.WinError(error)

    def attach(self, process):
        if self.handle and not self.dll.AssignProcessToJobObject(self.handle, int(process._handle)):
            import ctypes
            error = ctypes.get_last_error()
            if process.poll() is None:
                raise ctypes.WinError(error)

    def close(self):
        if self.handle:
            self.dll.CloseHandle(self.handle)
            self.handle = None


def relay():
    """Launch the native backend only after this process is a member of the owner's job.

    EOF before dispatch means the parent died; never start a downloader in that case.
    Child processes inherit membership; no shell and no media URL on this command.
    """
    import json
    import subprocess
    import sys
    raw = sys.stdin.buffer.read()
    if not raw:
        return 1
    command = json.loads(raw)
    return subprocess.run(command, stdin=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode


if __name__ == "__main__":
    raise SystemExit(relay())
