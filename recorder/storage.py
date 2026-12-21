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
from .util import sha256_file

_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ATTEMPT_DIR_RE = re.compile(r"^a\d{3}$")
_ACTIVE_STATES = frozenset({"RUNNING", "PUBLISHING"})
_TERMINAL_FAILED_STATES = frozenset({"FATAL", "INTERRUPTED"})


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


def _verified_artifact_valid(
    root: Path,
    rid: str,
    row: dict[str, Any] | None,
    attempts: list[Path],
    *,
    verify_hash: bool = True,
) -> tuple[bool, str]:
    """Verify verified/<rid>.ts exists, matches ledger size/SHA-256, and is independent of aNNN/."""
    if not isinstance(row, dict) or row.get("state") != "VERIFIED":
        return False, "not_verified"
    report = row.get("report")
    if not isinstance(report, dict):
        return False, "verified_report_missing"
    exp_bytes = report.get("product_bytes")
    exp_sha = report.get("product_sha256")
    if type(exp_bytes) is not int or exp_bytes <= 0:
        return False, "verified_report_incomplete"
    if not isinstance(exp_sha, str) or not _SHA256_RE.fullmatch(exp_sha):
        return False, "verified_report_incomplete"

    verified_dir = root / "verified"
    vfile = verified_dir / f"{rid}.ts"
    if _is_link_or_junction(verified_dir) or _is_link_or_junction(vfile) or not vfile.is_file():
        return False, "verified_artifact_missing"
    try:
        expected_vdir = root.resolve() / "verified"
        if not vfile.resolve().is_relative_to(expected_vdir):
            return False, "verified_path_escape"
        vst = vfile.stat()
    except OSError:
        return False, "verified_stat_failed"
    if vst.st_size <= 0 or vst.st_size != exp_bytes:
        return False, "verified_size_mismatch"

    # Ensure verified/<rid>.ts is NOT the same inode (hardlink) as any file inside aNNN/
    for att_dir in attempts:
        if not att_dir.is_dir() or _is_link_or_junction(att_dir):
            continue
        for cur_root, dirs, files in os.walk(att_dir, followlinks=False):
            r = Path(cur_root)
            dirs[:] = [d for d in dirs if not _is_link_or_junction(r / d)]
            for name in files:
                fp = r / name
                if _is_link_or_junction(fp):
                    continue
                try:
                    fst = fp.stat()
                except OSError:
                    continue
                if vst.st_ino and fst.st_ino and (vst.st_dev, vst.st_ino) == (fst.st_dev, fst.st_ino):
                    return False, "verified_shares_inode_with_attempt"

    if verify_hash:
        try:
            actual_sha = sha256_file(vfile)
        except OSError:
            return False, "verified_hash_read_failed"
        if actual_sha.lower() != exp_sha.lower():
            return False, "verified_hash_mismatch"

    return True, "ok"


def _query_recycle_bin_supported(path: Path) -> tuple[bool, int | None]:
    """Query Windows Recycle Bin on target drive; returns (supported, item_count)."""
    if sys.platform != "win32":
        return False, None
    import ctypes.wintypes as wt

    class _SHQUERYRBINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("i64Size", ctypes.c_int64), ("i64NumItems", ctypes.c_int64)]

    drive = Path(path).resolve(strict=False).anchor
    if not drive:
        return False, None
    info = _SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(_SHQUERYRBINFO)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.SHQueryRecycleBinW.argtypes = [wt.LPCWSTR, ctypes.POINTER(_SHQUERYRBINFO)]
    shell32.SHQueryRecycleBinW.restype = wt.LONG
    hr = shell32.SHQueryRecycleBinW(drive, ctypes.byref(info))
    return (hr == 0), (int(info.i64NumItems) if hr == 0 else None)


def _move_to_trash(path: Path) -> None:
    """Move a directory to Windows Recycle Bin via SHFileOperationW. Never falls back to rmtree."""
    if sys.platform != "win32":
        raise OSError("recycle bin not supported on non-Windows platform")

    supported, _ = _query_recycle_bin_supported(path)
    if not supported:
        raise OSError("recycle bin unavailable on target volume")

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
                v_ok, _v_reason = _verified_artifact_valid(root, rid, row, attempts, verify_hash=True)
                if v_ok:
                    reclaimable_bytes += att_bytes
                    candidates.append(
                        {
                            "run_id": rid,
                            "state": state,
                            "bytes": att_bytes,
                            "attempt_dirs": [a.name for a in attempts],
                            "reason": "已核验成片通过大小、哈希与独立性复核，runs/<run_id>/aNNN/ 原片与分片可安全回收（保留 verify.json 与成片）",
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
            "因此成功录制通常占用约 2~3 倍空间。仅对成片完整性复核通过的 VERIFIED 以及 FATAL / INTERRUPTED 运行开放回收"
            "（PARTIAL / UNKNOWN / LOST 与活跃任务均不入选）。系统绝不自动删除原片或证据；仅在用户显式确认后请求移入系统回收站"
            "（实际可恢复性取决于目标卷的 Windows 回收站策略与配额），并始终保留 verified/ 成片、verify.json 与 SQLite 账本。"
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
            "partial_ids": [],
            "skipped": {str(r): f"ledger_{info['ledger_status']}" for r in run_ids},
            "details": {},
        }

    cand_map = {c["run_id"]: c for c in info["candidates"]}
    planned_ids: list[str] = []
    planned_bytes = 0
    reclaimed_ids: list[str] = []
    reclaimed_bytes = 0
    partial_ids: list[str] = []
    skipped: dict[str, str] = {}
    details: dict[str, dict[str, Any]] = {}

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
            details[rid] = {
                "moved_dirs": [],
                "moved_bytes": 0,
                "failed_dir": "",
                "remaining_dirs": [a.name for a in attempts],
                "error": "",
            }
            continue
        # Fresh pre-execution ledger & artifact re-verification (narrows the TOCTOU window before trash).
        fresh_snap = read_ledger(root, run_ids=[rid])
        if fresh_snap.get("status") != "ok":
            skipped[rid] = f"ledger_{fresh_snap.get('status', 'unreadable')}"
            continue
        fresh_row = (fresh_snap.get("runs") or {}).get(rid)
        fresh_state = fresh_row.get("state") if isinstance(fresh_row, dict) else "UNTRACKED"
        if fresh_state == "VERIFIED":
            v_ok, v_reason = _verified_artifact_valid(root, rid, fresh_row, attempts, verify_hash=True)
            if not v_ok:
                skipped[rid] = f"verified_recheck_failed:{v_reason}"
                continue
        elif fresh_state not in _TERMINAL_FAILED_STATES:
            skipped[rid] = f"state_changed:{fresh_state}"
            continue
        remover = trash_fn or _move_to_trash
        moved_dirs: list[str] = []
        moved_bytes = 0
        failed_dir = ""
        failed_reason = ""
        remaining_dirs: list[str] = []
        expected_run_anchor = root.resolve() / "runs" / rid
        for idx, adir in enumerate(attempts):
            if _is_link_or_junction(adir) or not adir.is_dir():
                failed_dir = adir.name
                failed_reason = "attempt_dir_invalid_or_link"
                remaining_dirs = [a.name for a in attempts[idx:]]
                break
            try:
                if not adir.resolve().is_relative_to(expected_run_anchor):
                    failed_dir = adir.name
                    failed_reason = "attempt_dir_path_escape"
                    remaining_dirs = [a.name for a in attempts[idx:]]
                    break
            except OSError:
                failed_dir = adir.name
                failed_reason = "attempt_dir_stat_failed"
                remaining_dirs = [a.name for a in attempts[idx:]]
                break
            b = _dir_bytes(adir)
            try:
                remover(adir)
                moved_dirs.append(adir.name)
                moved_bytes += b
            except OSError as exc:
                failed_dir = adir.name
                failed_reason = f"trash_failed:{type(exc).__name__}"
                remaining_dirs = [a.name for a in attempts[idx:]]
                break
        details[rid] = {
            "moved_dirs": moved_dirs,
            "moved_bytes": moved_bytes,
            "failed_dir": failed_dir,
            "remaining_dirs": remaining_dirs,
            "error": failed_reason,
        }
        reclaimed_bytes += moved_bytes
        if failed_reason:
            if moved_dirs:
                partial_ids.append(rid)
                skipped[rid] = f"partial_{failed_reason}"
            else:
                skipped[rid] = failed_reason
        else:
            reclaimed_ids.append(rid)

    ok = (not skipped) and (not partial_ids) and (bool(planned_ids) if not confirm else bool(reclaimed_ids))
    return {
        "dry_run": not confirm,
        "ok": ok,
        "error": "" if ok else ("partial_reclaim" if partial_ids else "partial_or_skipped"),
        "planned_ids": planned_ids,
        "planned_bytes": planned_bytes,
        "reclaimed_ids": reclaimed_ids,
        "reclaimed_bytes": reclaimed_bytes,
        "partial_ids": partial_ids,
        "skipped": skipped,
        "details": details,
    }
