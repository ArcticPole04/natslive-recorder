"""Windows-safe media naming and title<->directory mapping.

Deterministic: the same input (and same existing set) always yields the same name.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import re
import unicodedata
from pathlib import Path

from .util import FileLock, utc_stamp, write_json_atomic

ILLEGAL = '<>:"/\\|?*'
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE = re.compile(r"\s+")
_KIND_DIR = {"live": "直播", "vod": "回放"}
DEFAULT_UNCLASSIFIED_SERIES = "单期节目"
_CAMERA_LABELS = {
    "main": "主机位",
    "sub": "副机位",
    "second": "副机位",
    "secondary": "副机位",
}
_FileLock = FileLock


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
        with FileLock(self.lock_path):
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

    with FileLock(tm.lock_path):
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


def normalize_series_folder(name: str, max_len: int = 60) -> str:
    """Normalize a series/program name into a Windows-safe folder component.

    Returns an empty string when input contains no meaningful characters so
    callers can fall back to cast name or DEFAULT_UNCLASSIFIED_SERIES.
    """
    raw = unicodedata.normalize("NFKC", name or "")
    # Strip invisible format/bidi controls (e.g. ZWSP \u200b, RLO \u202e) and lone surrogates.
    filtered = "".join(
        ch for ch in raw
        if unicodedata.category(ch) not in ("Cf", "Cs", "Co")
    )
    cleaned = _CONTROL.sub(" ", filtered)
    cleaned = _WHITESPACE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        return ""
    for ch in ILLEGAL:
        cleaned = cleaned.replace(ch, "_")
    cleaned = cleaned.strip(" .")
    if not cleaned or set(cleaned) <= {"_"}:
        return ""
    return sanitize_component(cleaned, max_len=max_len)


def camera_filename_tag(camera: str) -> str:
    cam = (camera or "main").strip().casefold()
    if cam in _CAMERA_LABELS:
        return _CAMERA_LABELS[cam]
    return sanitize_component(cam, max_len=24)


def build_series_output_path(
    output_dir: str | Path,
    series_folder: str,
    start_ts: int | float | None,
    title: str,
    *,
    camera: str = "main",
    include_camera_suffix: bool = False,
    container: str = "mp4",
    suffix: str = "",
    existing: set[str] | None = None,
) -> Path:
    """Compute a deterministic, human-readable output path under `<output_dir>/<series>/`.

    Pure path planner (never mutates disk). Deduplicates against existing file
    names in the target series folder (case-insensitively on Windows).
    """
    ext = (container or "mp4").strip().lower().lstrip(".")
    if ext not in ("mp4", "ts"):
        raise ValueError(f"unsupported container: {container}")
    root = Path(output_dir)
    folder = normalize_series_folder(series_folder) or DEFAULT_UNCLASSIFIED_SERIES
    series_dir = ensure_within(root, root / folder)

    if start_ts is not None:
        if isinstance(start_ts, bool) or not isinstance(start_ts, (int, float)):
            raise ValueError(f"invalid start_ts: {start_ts!r}")
        try:
            date_prefix = datetime.datetime.fromtimestamp(
                start_ts, datetime.timezone.utc
            ).astimezone().strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError) as exc:
            raise ValueError(f"out-of-range start_ts: {start_ts!r}") from exc
    else:
        date_prefix = "undated"

    clean_title = sanitize_component(title or "untitled", max_len=70)
    parts = [date_prefix, clean_title]
    cam_norm = (camera or "main").strip().casefold()
    if include_camera_suffix or (cam_norm and cam_norm != "main"):
        parts.append(camera_filename_tag(cam_norm))
    if suffix and suffix.strip():
        parts.append(sanitize_component(suffix.strip(), max_len=24))
    stem = "_".join(parts)

    taken_stems: set[str] = set()
    if existing:
        for name in existing:
            taken_stems.add(Path(name).stem)
    if series_dir.is_dir():
        for child in series_dir.iterdir():
            if child.is_file() and child.suffix.lower() == f".{ext}":
                taken_stems.add(child.stem)

    chosen_stem = unique_name(stem, taken_stems)
    return ensure_within(root, series_dir / f"{chosen_stem}.{ext}")
