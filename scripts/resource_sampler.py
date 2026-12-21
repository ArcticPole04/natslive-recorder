"""Resource sampler that matches the real Streamlink process (python -m streamlink)."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

PS_COMMAND = (
    "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
    "Where-Object { $_.CommandLine -like '*streamlink*' } | "
    "ForEach-Object { $p = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue; "
    "if ($p) { [pscustomobject]@{ id=$p.Id; cpu=$p.CPU; "
    "mem_mb=[math]::Round($p.WorkingSet64/1MB,1) } } } | ConvertTo-Json -Compress"
)


def select_rows(rows: list[dict]) -> list[dict]:
    """Keep only python.exe processes whose command line runs streamlink."""
    picked = []
    for row in rows:
        name = str(row.get("Name") or row.get("name") or "").lower()
        cmd = str(row.get("CommandLine") or row.get("commandline") or "")
        if name == "python.exe" and "streamlink" in cmd.lower():
            picked.append(row)
    return picked


def sample() -> list[dict]:
    result = subprocess.run(["powershell", "-NoProfile", "-Command", PS_COMMAND],
                            capture_output=True, text=True, timeout=30)
    if result.returncode != 0 or (result.stderr or '').strip():
        raise RuntimeError(f"SAMPLER_FAILED exit={result.returncode}")
    text = (result.stdout or "").strip()
    if not text:
        return []
    data = json.loads(text)
    return data if isinstance(data, list) else [data]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--minutes", type=float, default=16)
    ap.add_argument("--interval", type=float, default=60)
    ap.add_argument("--dirs", default="", help="comma-separated dirs for size sampling")
    args = ap.parse_args()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    deadine = time.monotonic() + args.minutes * 60
    dirs = [Path(p) for p in args.dirs.split(",") if p]
    while time.monotonic() < deadine:
        row: dict = {"ts": datetime.now().astimezone().isoformat()}
        try:
            row["streamlink"] = sample()
        except Exception as exc:  # keep sampling, but never silently drop the error
            row["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        sizes = {}
        for d in dirs:
            total = 0
            if d.exists():
                for p in d.rglob("*.ts"):
                    try:
                        total += p.stat().st_size
                    except OSError:
                        pass
            sizes[d.name] = round(total / 1048576, 1)
        if sizes:
            row["dir_mb"] = sizes
        with open(out, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        time.sleep(args.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
