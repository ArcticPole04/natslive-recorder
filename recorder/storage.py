"""Read-only storage inspection and user-confirmed safe reclamation (F-13 / U-08).

Hard safety rules:
- Never auto-deletes anything; default reclaim_runs() is dry-run (confirm=False).
- Never touches verified/, verify.json, manifest.json, index.jsonl, or recorder.sqlite.
- Only targets exact attempt subdirectories matching ^a\\d{3}$ inside runs/<32-hex-run_id>/.
- Rejects symlinks and Windows junctions; anchors resolved paths under media_root.resolve()/runs/<rid>.
- Hard-refuses RUNNING/PUBLISHING runs or unreadable ledger.
- Production deletion moves targets to the Windows Recycle Bin (SHFileOperationW);
  if unavailable or failing (without an injected trash_fn), refuses and preserves files (never rmtree).
"""
from __future__ import annotations

import ctypes
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Callable

from .doctor import nearest_existing_dir
from .ledger import read_ledger

_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_ATTEMPT_DIR_RE = re.compile(r"^a\d{3}$")
_ACTIVE_STATES = frozenset({"RUNNING", "PUBLISHING"})
_TERMINAL_FAILED_STATES = frozenset({"FATAL", "INTERRUPTED", "LOST"})


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junc = getattr(os.path, "isjunction", None)
    if callable(is_junc):
        try:
            if is_junc(path):
                return True
        except OSError:
            return True
    return False


def _dir_bytes(path: Path) -> int:
    total = 0
    if not path.is_dir() or _is_link_or_junction(path):
        return 0
    for root, dirs, files in os.walk(path, followlinks=False):
        r = Path(root)
        # Do not descend into symlinks/junctions
        dirs[:] = [d for d in dirs if not _is_link_or_junction(r / d)]
        for name in files:
            fp = r / name
            if _is_link_or_junction(fp):
                continue
            try:
                total += fp.stat().st_size
            except OSError:
                continue
    return total


def _attempt_dirs(media_root: Path, rid: str) -> list[Path]:
    """Return validated ^a\\d{3}$ attempt directories strictly anchored under media_root/runs/<rid>."""
    if not _RUN_ID_RE.fullmatch(rid):
        return []
    root_res = media_root.resolve()
    runs_root = media_root / "runs"
    if not runs_root.is_dir() or _is_link_or_junction(runs_root):
        return []
    run_dir = runs_root / rid
    if not run_dir.is_dir() or _is_link_or_junction(run_dir):
        return []
    expected_anchor = root_res / "runs" / rid
    try:
        if run_dir.resolve() != expected_anchor:
            return []
    except OSError:
        return []
    out: list[Path] = []
    try:
        children = sorted(run_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for child in children:
        if not _ATTEMPT_DIR_RE.fullmatch(child.name):
            continue
        if _is_link_or_junction(child) or not child.is_dir():
            continue
        try:
            if not child.resolve().is_relative_to(expected_anchor):
                continue
        except OSError:
            continue
        out.append(child)
    return out


def _move_to_trash(path: Path) -> None:
    """Move a directory to Windows Recycle Bin via SHFileOperationW. Never falls back to rmtree."""
    if sys.platform != "win32":
        raise OSError("recycle bin not supported on non-Windows platform")

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("wFunc", ctypes.c_uint),
            ("pFrom", ctypes.c_wchar_p),
            ("pTo", ctypes.c_wchar_p),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", ctypes.c_int),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", ctypes.c_wchar_p),
        ]

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400

    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = str(path) + "\0\0"
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0 or op.fAnyOperationsAborted:
        raise OSError(f"SHFileOperationW failed rc={rc} aborted={op.fAnyOperationsAborted}")


def inspect_storage(media_root: str | Path) -> dict[str, Any]:
    """Read-only storage breakdown and safe reclaimable attempt-directory candidates."""
    root = Path(media_root)
    snap = read_ledger(root)
    ledger_status = snap.get("status", "unavailable")
    runs_meta = snap.get("runs") or {}

    free_bytes = None
    avail_dir = nearest_existing_dir(root)
    if avail_dir is not None:
        try:
            free_bytes = int(shutil.disk_usage(avail_dir).free)
        except OSError:
            free_bytes = None

    verified_dir = root / "verified"
    verified_bytes = _dir_bytes(verified_dir) if verified_dir.is_dir() else 0

    active_bytes = 0
    reclaimable_bytes = 0
    other_runs_bytes = 0
    candidates: list[dict[str, Any]] = []

    runs_dir = root / "runs"
    if runs_dir.is_dir() and not _is_link_or_junction(runs_dir):
        try:
            run_entries = sorted(runs_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            run_entries = []
        for entry in run_entries:
            rid = entry.name
            if not _RUN_ID_RE.fullmatch(rid) or _is_link_or_junction(entry) or not entry.is_dir():
                continue
            row = runs_meta.get(rid)
            state = row.get("state") if isinstance(row, dict) else "UNTRACKED"
            attempts = _attempt_dirs(root, rid)
            att_bytes = sum(_dir_bytes(a) for a in attempts)
            if state in _ACTIVE_STATES:
                active_bytes += _dir_bytes(entry)
                continue
            if ledger_status != "ok" or not attempts or att_bytes <= 0:
                other_runs_bytes += _dir_bytes(entry)
                continue
            if state == "VERIFIED":
                vfile = verified_dir / f"{rid}.ts"
                if vfile.is_file() and not _is_link_or_junction(vfile):
                    reclaimable_bytes += att_bytes
                    candidates.append(
                        {
                            "run_id": rid,
                            "state": state,
                            "bytes": att_bytes,
                            "attempt_dirs": [a.name for a in attempts],
                            "reason": "已核验成片存在于 verified/，runs/<run_id>/aNNN/ 原片与分片可安全回收（保留 verify.json 与成片）",
                            "safe_to_reclaim": True,
                        }
                    )
                    continue
            elif state in _TERMINAL_FAILED_STATES:
                reclaimable_bytes += att_bytes
                candidates.append(
                    {
                        "run_id": rid,
                        "state": state,
                        "bytes": att_bytes,
                        "attempt_dirs": [a.name for a in attempts],
                        "reason": f"已终态（{state}），runs/<run_id>/aNNN/ 临时素材经确认后可回收（保留 verify.json 与账本记录）",
                        "safe_to_reclaim": True,
                    }
                )
                continue
            other_runs_bytes += _dir_bytes(entry)

    candidates.sort(key=lambda c: (-int(c.get("bytes") or 0), str(c.get("run_id") or "")))

    return {
        "media_root": str(root),
        "ledger_status": ledger_status,
        "ledger_error": snap.get("error", ""),
        "free_bytes": free_bytes,
        "verified_bytes": verified_bytes,
        "active_bytes": active_bytes,
        "reclaimable_bytes": reclaimable_bytes,
        "other_runs_bytes": other_runs_bytes,
        "retention_note": (
            "录制会同时保留原始尝试目录（runs/<run_id>/aNNN/，含回放分片）与已核验成片（verified/<run_id>.ts），"
            "因此成功录制通常占用约 2~3 倍空间。系统绝不自动删除原片或证据；仅在用户显式确认后将所选 aNNN 目录移入回收站，"
            "并始终保留 verified/ 成片、verify.json 与 SQLite 账本。"
        ),
        "candidates": candidates,
    }


def reclaim_runs(
    media_root: str | Path,
    run_ids: list[str],
    *,
    confirm: bool = False,
    trash_fn: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """Dry-run (confirm=False) or execute user-confirmed reclamation of runs/<rid>/aNNN/ dirs."""
    root = Path(media_root)
    info = inspect_storage(root)
    if info["ledger_status"] != "ok":
        return {
            "dry_run": not confirm,
            "ok": False,
            "error": f"ledger_{info['ledger_status']}",
            "planned_ids": [],
            "planned_bytes": 0,
            "reclaimed_ids": [],
            "reclaimed_bytes": 0,
            "skipped": {str(r): f"ledger_{info['ledger_status']}" for r in run_ids},
        }

    cand_map = {c["run_id"]: c for c in info["candidates"]}
    planned_ids: list[str] = []
    planned_bytes = 0
    reclaimed_ids: list[str] = []
    reclaimed_bytes = 0
    skipped: dict[str, str] = {}

    seen: set[str] = set()
    for raw_rid in run_ids:
        rid = str(raw_rid).strip()
        if rid in seen:
            continue
        seen.add(rid)
        if not _RUN_ID_RE.fullmatch(rid):
            skipped[rid] = "invalid_run_id"
            continue
        if rid not in cand_map:
            skipped[rid] = "not_reclaimable_or_active"
            continue
        attempts = _attempt_dirs(root, rid)
        if not attempts:
            skipped[rid] = "no_valid_attempt_dirs"
            continue
        att_bytes = sum(_dir_bytes(a) for a in attempts)
        if not confirm:
            planned_ids.append(rid)
            planned_bytes += att_bytes
            continue
        remover = trash_fn or _move_to_trash
        moved_bytes = 0
        failed_reason = ""
        for adir in attempts:
            b = _dir_bytes(adir)
            try:
                remover(adir)
                moved_bytes += b
            except OSError as exc:
                failed_reason = f"trash_failed:{type(exc).__name__}"
                break
        if failed_reason:
            skipped[rid] = failed_reason
        else:
            reclaimed_ids.append(rid)
            reclaimed_bytes += moved_bytes

    ok = (not skipped) and (bool(planned_ids) if not confirm else bool(reclaimed_ids))
    return {
        "dry_run": not confirm,
        "ok": ok,
        "error": "" if ok else "partial_or_skipped",
        "planned_ids": planned_ids,
        "planned_bytes": planned_bytes,
        "reclaimed_ids": reclaimed_ids,
        "reclaimed_bytes": reclaimed_bytes,
        "skipped": skipped,
    }
