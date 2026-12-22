"""Two direct targets; no proxy-based fault injection. Never reports a timed run as complete."""
import argparse
import ctypes
import ctypes.wintypes as wt
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import recorder.cli as climod  # noqa: E402

k32 = ctypes.windll.kernel32
psapi = ctypes.windll.psapi
k32.OpenProcess.restype = wt.HANDLE
k32.CloseHandle.argtypes = [wt.HANDLE]
k32.GetProcessTimes.argtypes = [wt.HANDLE] + [ctypes.POINTER(wt.FILETIME)] * 4


class PMC(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(PMC), wt.DWORD]


def proc_stats(pid, prev_cpu=None):
    if not pid:
        return {"pid": None}
    h = k32.OpenProcess(0x0400 | 0x0010, False, pid)  # QUERY_INFORMATION | VM_READ
    if not h:
        return {"pid": pid, "alive": False}
    try:
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        mem = psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb)
        kernel = wt.FILETIME()
        user = wt.FILETIME()
        create = wt.FILETIME()
        exit_t = wt.FILETIME()
        times = k32.GetProcessTimes(h, ctypes.byref(create), ctypes.byref(exit_t), ctypes.byref(kernel), ctypes.byref(user))
        cpu = (kernel.dwHighDateTime << 32) + kernel.dwLowDateTime + (user.dwHighDateTime << 32) + user.dwLowDateTime
        out = {"pid": pid, "alive": True, "cpu_total_s": round(cpu / 1e7, 2) if times else None,
               "mem_mb": round(pmc.WorkingSetSize / 1048576, 1) if mem else None}
        if not times or not mem:
            out["error"] = "PROCESS_SAMPLE_INCOMPLETE"
        return out
    finally:
        k32.CloseHandle(h)


def dir_mb(path: Path) -> float:
    total = 0
    if path.exists():
        for p in path.rglob("*"):
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                pass
    return round(total / 1048576, 1)


def write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    import uuid
    import concurrent.futures
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--episode-id", action="append", type=int, required=True)
    ap.add_argument("--evidence-root", required=True)
    ap.add_argument("--config", default=ROOT / "recorder" / "config.toml")
    ap.add_argument("--max-runtime", type=float, default=2400)
    ap.add_argument("--sample-interval", type=float, default=10)
    args = ap.parse_args()
    if len(args.episode_id) != 2 or len(set(args.episode_id)) != 2 or not 0.5 <= args.sample_interval <= 60:
        ap.error("two distinct episode IDs and a sampling interval of 0.5–60 s required")
    cfg = climod.load_config(args.config)
    client = climod.make_source(cfg, climod.make_tokens(cfg))
    on_air = {climod.numeric_episode(x["episode_id"]) for x in client.list_on_air()}
    if not set(args.episode_id).issubset(on_air):
        print("NO_WINDOW")
        return 2
    ev = Path(args.evidence_root) / uuid.uuid4().hex
    ev.mkdir(parents=True, exist_ok=False)
    supervisors = {}
    pool_start = time.monotonic()

    def record(eid):
        from recorder.ledger import Monitored
        from recorder.util import redact_error
        import re
        try:
            return climod.record(cfg, "live", eid, max_runtime_s=args.max_runtime, automatic=True,
                                 client=client, on_start=lambda s: supervisors.update({eid: s}))
        except Monitored as prior:
            return {"verify": {"episode": eid, "exit_code": 2, "status": "ALREADY_MONITORED",
                               "previous_run": prior.rid, "previous_status": prior.status}}
        except Exception as exc:
            sup = supervisors.get(eid)
            rid = Path(sup.out_dir).name if sup is not None else None
            return {"verify": {"episode": eid, "exit_code": 1, "status": "FAILED",
                               "run_id": rid if rid and re.fullmatch(r"[0-9a-f]{32}", rid) else None,
                               "reason": type(exc).__name__, "error_message": redact_error(exc, 200)}}

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool, \
            (ev / "resources.jsonl").open("x", encoding="utf-8") as log:
        jobs = [pool.submit(record, eid) for eid in args.episode_id]
        while not all(job.done() for job in jobs):
            row = {"elapsed": round(time.monotonic() - pool_start, 3)}
            for eid, sup in list(supervisors.items()):
                row[eid] = dict(proc_stats(sup.child_pid), disk_mb=dir_mb(sup.out_dir))
            log.write(json.dumps(row) + "\n")
            log.flush()
            concurrent.futures.wait(jobs, timeout=args.sample_interval)
        results = [job.result() for job in jobs]
    write_json(ev / "summary.json", {"results": results})
    codes = [x["verify"]["exit_code"] for x in results]
    print(json.dumps({"evidence": str(ev), "codes": codes}))
    return 1 if 1 in codes else max(codes)


if __name__ == "__main__":
    raise SystemExit(main())
