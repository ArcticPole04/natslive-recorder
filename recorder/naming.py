"""Windows-safe media naming and title<->directory mapping.

Deterministic: the same input (and same existing set) always yields the same name.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import unicodedata
from pathlib import Path

from .util import utc_stamp, write_json_atomic

if os.name == "nt":
    import msvcrt
else:
    import fcntl

ILLEGAL = '<>:"/\\|?*'
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_KIND_DIR = {"live": "直播", "vod": "回放"}
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


class _FileLock:
    """Cross-process lock (msvcrt on Windows, flock elsewhere)."""

    def __init__(self, path: Path, timeout: float = 15.0):
        self.path = path
        self.timeout = timeout
        self._fd = None
        self._tlock = None

    def __enter__(self):
        key = str(self.path.resolve())
        with _THREAD_LOCKS_GUARD:
            self._tlock = _THREAD_LOCKS.setdefault(key, threading.Lock())
        if not self._tlock.acquire(timeout=self.timeout):
            raise TimeoutError(f"lock timeout: {self.path}")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fd = open(self.path, "a+b")
            if self.path.stat().st_size == 0:
                self._fd.write(b"0")
                self._fd.flush()
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    self._fd.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(self._fd.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(self._fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"lock timeout: {self.path}") from exc
                    time.sleep(0.05)
        except BaseException:
            if self._fd is not None:
                self._fd.close()
            self._tlock.release()
            raise

    def __exit__(self, exc_type, exc, tb):
        try:
            self._fd.seek(0)
            if os.name == "nt":
                msvcrt.locking(self._fd.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self._fd.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        finally:
            try:
                self._fd.close()
            except Exception:
                pass
            self._tlock.release()
        return False


def ensure_within(root: str | Path, path: str | Path) -> Path:
    root_r = Path(root).resolve()
    p = Path(path).resolve()
    if not p.is_relative_to(root_r):
        # On Windows a concurrent parent creation can make resolve() transiently
        # return an extended-length (\\?\\) spelling of the same directory. Retry
        # once before rejecting, so a live race is never reported as an escape.
        root_r = Path(root).resolve()
        p = Path(path).resolve()
        if not p.is_relative_to(root_r):
            raise ValueError(f"path escapes media root: {path}")
    return p


def sanitize_component(name: str, max_len: int = 80) -> str:
    raw = unicodedata.normalize("NFC", name or "")
    cleaned = _CONTROL.sub("_", raw)
    for ch in ILLEGAL:
        cleaned = cleaned.replace(ch, "_")
    cleaned = cleaned.strip(" .")
    if not cleaned:
        cleaned = "untitled"
    if cleaned.upper().split(".")[0] in RESERVED:
        cleaned = "_" + cleaned
    if len(cleaned) > max_len:
        digest = hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:8]
        keep = max(1, max_len - len(digest) - 1)
        cleaned = cleaned[:keep].rstrip(" .") + "_" + digest
    return cleaned


def unique_name(desired: str, existing: set[str]) -> str:
    folded = {name.casefold() for name in existing}
    if desired.casefold() not in folded:
        return desired
    n = 2
    while f"{desired}_{n}".casefold() in folded:
        n += 1
    return f"{desired}_{n}"


class TitleMap:
    """Persistent map: episode/kind -> {raw title, directory}. Idempotent writes."""

    def __init__(self, media_root: str | Path):
        self.media_root = Path(media_root)
        self.path = self.media_root / "title_map.json"
        self.lock_path = self.media_root / ".title_map.lock"

    def load(self) -> dict:
        if not self.path.exists():
            return {"version": 1, "entries": {}}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {"version": 1, "entries": {}}

    def find(self, episode_id: str, kind: str) -> str | None:
        entry = self.load().get("entries", {}).get(f"{episode_id}|{kind}")
        return entry.get("dir_name") if entry else None

    def register(self, episode_id: str, kind: str, raw_title: str, dir_name: str,
                 _locked: bool = False) -> dict:
        if _locked:
            return self._register_locked(episode_id, kind, raw_title, dir_name)
        with _FileLock(self.lock_path):
            return self._register_locked(episode_id, kind, raw_title, dir_name)

    def _register_locked(self, episode_id: str, kind: str, raw_title: str, dir_name: str) -> dict:
        key = f"{episode_id}|{kind}"
        data = self.load()
        entries = data.setdefault("entries", {})
        prev = entries.get(key)
        if prev and prev.get("dir_name") == dir_name and prev.get("raw_title") == raw_title:
            return data
        history = list(prev.get("history", [])) if prev else []
        if prev and prev.get("dir_name") != dir_name:
            history.append({"dir_name": prev.get("dir_name"), "raw_title": prev.get("raw_title"),
                            "replaced_at": utc_stamp()})
        entries[key] = {
            "episode_id": episode_id,
            "kind": kind,
            "raw_title": raw_title,
            "dir_name": dir_name,
            "updated_at": utc_stamp(),
            "history": history,
        }
        self.media_root.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, data)
        return data


def build_media_dir(media_root: str | Path, raw_title: str, kind: str,
                    episode_id: str, rendition: str = "",
                    existing: set[str] | None = None) -> Path:
    root = Path(media_root)
    if kind not in _KIND_DIR:
        raise ValueError(f"unknown kind: {kind}")
    kind_dir = root / _KIND_DIR[kind]
    tm = TitleMap(root)

    with _FileLock(tm.lock_path):
        mapped = tm.find(episode_id, kind)
        if mapped:
            target = ensure_within(root, kind_dir / mapped)
            target.mkdir(parents=True, exist_ok=True)
            return target

        base = sanitize_component(raw_title)
        if rendition:
            base = f"{base}__{sanitize_component(rendition, 40)}"

        names = set(existing or set())
        if kind_dir.exists():
            names |= {p.name for p in kind_dir.iterdir() if p.is_dir()}
        for key, entry in tm.load().get("entries", {}).items():
            if key.endswith(f"|{kind}") and entry.get("dir_name"):
                names.add(entry["dir_name"])
        chosen = unique_name(base, names)

        target = ensure_within(root, kind_dir / chosen)
        target.mkdir(parents=True, exist_ok=True)
        tm.register(episode_id, kind, raw_title, chosen, _locked=True)
        return target
