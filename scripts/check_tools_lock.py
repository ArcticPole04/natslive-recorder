"""Verify the local tools/ tree against tools.lock.json.

Usage (from the repository root):
    python -B scripts/check_tools_lock.py
    python -B scripts/check_tools_lock.py --json

Exits 0 when every pinned tool matches, 1 on any mismatch or missing tool, and
2 when tools.lock.json itself is missing or unreadable.

This exists so "the engine CI tests against" and "the engine I run locally"
can be checked rather than assumed. A hash mismatch means the toolchain
changed under you: investigate before updating the pin.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "tools.lock.json"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_n_m3u8dl(entry: dict) -> tuple[bool, str]:
    exe = ROOT / entry["installDir"] / entry["entrypoint"]
    if not exe.is_file():
        return False, f"missing: {exe.relative_to(ROOT)}"
    actual = sha256_of(exe)
    if actual != entry["sha256"]:
        return False, (
            f"SHA-256 mismatch for {exe.relative_to(ROOT)}\n"
            f"      expected {entry['sha256']}\n"
            f"      actual   {actual}"
        )
    size = exe.stat().st_size
    if "sizeBytes" in entry and size != entry["sizeBytes"]:
        return False, f"size mismatch: expected {entry['sizeBytes']}, got {size}"
    return True, f"ok: {exe.relative_to(ROOT)} sha256={actual[:16]}... size={size}"


def check_streamlink(entry: dict) -> tuple[bool, str]:
    target = ROOT / entry["installDir"]
    package = target / "streamlink"
    if not package.is_dir():
        return False, f"missing package dir: {package.relative_to(ROOT)}"

    want = entry["version"]
    version_file = package / "version.py"
    found = None
    if version_file.is_file():
        for line in version_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith("__version__"):
                found = line.split("=", 1)[1].strip().strip("\"'")
                break
    if found is None:
        for dist in target.glob("streamlink-*.dist-info"):
            found = dist.name[len("streamlink-"):-len(".dist-info")]
            break
    if found is None:
        return False, f"cannot determine streamlink version under {target.relative_to(ROOT)}"
    if found != want:
        return False, f"streamlink version mismatch: expected {want}, got {found}"
    return True, f"ok: streamlink {found} at {target.relative_to(ROOT)}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit machine-readable results")
    args = parser.parse_args()

    if not LOCK.is_file():
        print(f"ERROR: {LOCK} not found", file=sys.stderr)
        return 2
    try:
        lock = json.loads(LOCK.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"ERROR: {LOCK} is not valid JSON: {exc}", file=sys.stderr)
        return 2

    tools = lock.get("tools", {})
    results = []
    for name, entry in tools.items():
        if name == "n_m3u8dl":
            ok, detail = check_n_m3u8dl(entry)
        elif name == "streamlink":
            ok, detail = check_streamlink(entry)
        else:
            # ffmpeg is on PATH and deliberately unpinned; nothing to verify.
            continue
        results.append({"tool": name, "ok": ok, "detail": detail})

    if args.json:
        print(json.dumps({"lock": str(LOCK.relative_to(ROOT)), "results": results}, indent=2))
    else:
        for row in results:
            print(("PASS  " if row["ok"] else "FAIL  ") + row["detail"])

    return 0 if all(row["ok"] for row in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
