"""Pure three-layer metadata parsing and normalization for NATSLIVE episodes.

No network I/O, no desktop imports, no private cross-module imports.
"""
from __future__ import annotations

import base64
import json
import math
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urlsplit

from .util import clean_iso_timestamp

__all__ = [
    "EpisodeMeta",
    "PublicPageMeta",
    "VALID_ARCHIVE_STATUSES",
    "VALID_LIVE_STATUSES",
    "episode_gid",
    "extract_program_fields",
    "extract_public_episode_html",
    "merge_episode_meta",
    "normalize_archive_status",
    "normalize_cameras",
    "normalize_live_status",
    "numeric_episode",
    "parse_episode_ref",
    "parse_iso_epoch",
]

VALID_LIVE_STATUSES = frozenset({"", "PLANNING", "SCHEDULED", "ON_AIR", "ENDED"})
VALID_ARCHIVE_STATUSES = frozenset({"", "available", "converting", "unavailable", "gold_required"})


def normalize_live_status(value: object) -> str:
    """Normalize a NATSLIVE GraphQL liveStatus value into the canonical enum (or '')."""
    if not isinstance(value, str):
        return ""
    cleaned = value.strip().upper()
    return cleaned if cleaned in VALID_LIVE_STATUSES else ""


def normalize_archive_status(value: object) -> str:
    """Normalize an archive availability status into the canonical enum (or '')."""
    if not isinstance(value, str):
        return ""
    cleaned = value.strip().lower()
    return cleaned if cleaned in VALID_ARCHIVE_STATUSES else ""

_MAX_FIELD_LEN = 250
_MAX_DESCRIPTION_LEN = 2000
_MAX_JSON_DEPTH = 32
_MIN_EPOCH = 86_400
_MAX_EPOCH = 4_102_444_800

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WS_RE = re.compile(r"\s+")
_POSITIVE_ID_RE = re.compile(r"^[1-9][0-9]{0,14}$")
_EPISODE_GID_TEXT_RE = re.compile(r"^Episode-([1-9][0-9]{0,14})$")
_PROGRAM_GID_TEXT_RE = re.compile(r"^Program-([1-9][0-9]{0,14})$")
_BASE64_CHARS_RE = re.compile(r"^[A-Za-z0-9+/=]+$")
_CAMERA_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_EPISODE_PATH_RE = re.compile(r"^/episodes/([1-9][0-9]{0,14})/?$")
_EPISODE_HREF_RE = re.compile(
    r"^(?:https?://(?:www\.)?natslive\.jp)?/episodes/([1-9][0-9]{0,14})(?:[/?#]|$)",
    re.IGNORECASE,
)
_PROGRAM_HREF_RE = re.compile(
    r"^(?:https?://(?:www\.)?natslive\.jp)?/programs/([1-9][0-9]{0,14})(?:[/?#]|$)",
    re.IGNORECASE,
)
_ALLOWED_JSON_LD_TYPES = frozenset({"Episode", "TVEpisode", "VideoObject", "BroadcastEvent"})
_IGNORED_SECTION_TAGS = frozenset({"header", "nav", "footer"})
_SKIP_NEXT_DATA_KEYS = frozenset({
    "related",
    "recommended",
    "recommendations",
    "episodes",
    "list",
    "items",
    "otherepisodes",
    "other_episodes",
    "relatedepisodes",
    "related_episodes",
    "recommendedepisodes",
    "recommended_episodes",
    "recentepisodes",
    "recent_episodes",
    "popular",
    "ranking",
    "schedules",
})
_PRIMARY_NEXT_DATA_PATHS = (
    ("props", "pageProps", "episode"),
    ("props", "pageProps", "currentEpisode"),
    ("props", "pageProps", "data", "episode"),
    ("pageProps", "episode"),
    ("pageProps", "currentEpisode"),
    ("pageProps", "data", "episode"),
)
_OFFICIAL_HOSTS = frozenset({"natslive.jp", "www.natslive.jp"})
_TITLE_SPLIT_RE = re.compile(r"\s*[|｜]\s*")
_EPISODE_PREFIX_RE = re.compile(r"^#\d+\s+\S")
_PLACEHOLDER_TITLES = frozenset({
    "标题待公布",
    "標題待公布",
    "coming soon",
    "tbd",
    "untitled",
})
_PLACEHOLDER_PREFIX_RE = re.compile(r"^(?:#\d+\s+)?coming\s+soon$", re.IGNORECASE)
_BLOCK_TAGS = frozenset({
    "div",
    "p",
    "span",
    "br",
    "li",
    "ul",
    "ol",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "section",
    "article",
    "header",
    "footer",
})


@dataclass(frozen=True)
class EpisodeMeta:
    eid: str
    gid: str
    title: str
    program_id: str = ""
    series: str = ""
    cast: str = ""
    description: str = ""
    start_ts: int | None = None
    end_ts: int | None = None
    is_live: bool = False
    cameras: tuple[str, ...] = ()
    has_archive: bool = False
    live_status: str = ""
    archive_status: str = ""
    is_cancelled: bool = False


@dataclass(frozen=True)
class PublicPageMeta:
    program_id: str = ""
    series: str = ""
    cast: str = ""
    title: str = ""
    description: str = ""


def _clean_text(value: object, max_len: int = _MAX_FIELD_LEN) -> str:
    if not isinstance(value, str):
        return ""
    text = _CONTROL_RE.sub(" ", value)
    text = _WS_RE.sub(" ", text).strip()
    if max_len and len(text) > max_len:
        text = text[:max_len].rstrip()
    return text


def _clean_multiline(value: object, max_len: int = _MAX_DESCRIPTION_LEN) -> str:
    if not isinstance(value, str):
        return ""
    lines = [_clean_text(line, max_len=max_len) for line in value.replace("\r\n", "\n").split("\n")]
    out = "\n".join(line for line in lines if line)
    if max_len and len(out) > max_len:
        out = out[:max_len].rstrip()
    return out


def _decode_b64_gid_text(raw: str) -> str | None:
    if not raw or not _BASE64_CHARS_RE.fullmatch(raw):
        return None
    if "=" in raw:
        if len(raw) % 4 != 0:
            return None
        stripped_end = raw.rstrip("=")
        if "=" in stripped_end or len(raw) - len(stripped_end) > 2:
            return None
        padded = raw
    else:
        pad_len = (-len(raw)) % 4
        if pad_len == 3:
            return None
        padded = raw + ("=" * pad_len)
    try:
        decoded = base64.b64decode(padded, validate=True).decode("ascii")
    except (ValueError, UnicodeDecodeError):
        return None
    return decoded


def episode_gid(eid: str | int) -> str:
    """Validate a positive integer episode ID and return Base64('Episode-<eid>')."""
    if isinstance(eid, bool):
        raise ValueError("episode id must not be a boolean")
    if isinstance(eid, int):
        text = str(eid)
    elif isinstance(eid, str):
        if _CONTROL_RE.search(eid):
            raise ValueError("episode id contains control characters")
        text = eid
    else:
        raise ValueError(f"unsupported episode id type: {type(eid).__name__}")
    if not _POSITIVE_ID_RE.fullmatch(text):
        raise ValueError(f"invalid episode id: {eid!r}")
    return base64.b64encode(f"Episode-{text}".encode("ascii")).decode("ascii")


def numeric_episode(value: str | int) -> int:
    """Parse an episode ID from positive int, 'Episode-<n>', or padded/unpadded Base64 GID."""
    if isinstance(value, bool):
        raise ValueError("episode reference must not be a boolean")
    if isinstance(value, int):
        if not _POSITIVE_ID_RE.fullmatch(str(value)):
            raise ValueError(f"invalid episode number: {value!r}")
        return value
    if not isinstance(value, str):
        raise ValueError(f"unsupported episode reference type: {type(value).__name__}")
    if _CONTROL_RE.search(value):
        raise ValueError("episode reference contains control characters")
    raw = value.strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError(f"invalid episode reference: {value!r}")
    if _POSITIVE_ID_RE.fullmatch(raw):
        return int(raw)
    match = _EPISODE_GID_TEXT_RE.fullmatch(raw)
    if match:
        return int(match.group(1))
    decoded = _decode_b64_gid_text(raw)
    if decoded is not None:
        match = _EPISODE_GID_TEXT_RE.fullmatch(decoded)
        if match:
            return int(match.group(1))
    raise ValueError(f"invalid episode reference: {value!r}")


def parse_episode_ref(raw: str) -> tuple[str, str]:
    """Parse episode ID, official NATSLIVE episode URL, or GID into (eid, canonical_gid)."""
    if not isinstance(raw, str):
        raise ValueError(f"unsupported episode reference type: {type(raw).__name__}")
    if _CONTROL_RE.search(raw):
        raise ValueError("episode reference contains control characters")
    text = raw.strip()
    if not text or any(ch.isspace() for ch in text):
        raise ValueError("invalid episode reference")

    if "://" in text:
        if "\\" in text:
            raise ValueError("invalid episode URL")
        parts = urlsplit(text)
        if parts.scheme.lower() != "https":
            raise ValueError("episode URL must use https")
        if parts.username is not None or parts.password is not None:
            raise ValueError("episode URL must not contain credentials")
        host = parts.hostname or ""
        if not host.isascii() or host.lower() not in _OFFICIAL_HOSTS:
            safe_host = host if re.fullmatch(r"[A-Za-z0-9.-]{1,64}", host) else "invalid"
            raise ValueError(f"unsupported episode URL host: {safe_host}")
        try:
            port = parts.port
        except ValueError:
            raise ValueError("invalid episode URL port") from None
        if port not in (None, 443):
            raise ValueError("non-default port not allowed in episode URL")
        if parts.netloc.lower() not in _OFFICIAL_HOSTS and parts.netloc.lower() not in {
            f"{h}:443" for h in _OFFICIAL_HOSTS
        }:
            raise ValueError("invalid episode URL authority")
        match = _EPISODE_PATH_RE.fullmatch(parts.path)
        if not match:
            raise ValueError("invalid episode URL path")
        eid = match.group(1)
        return eid, episode_gid(eid)

    try:
        eid_int = numeric_episode(text)
    except ValueError:
        raise ValueError("invalid episode reference") from None
    eid = str(eid_int)
    return eid, episode_gid(eid)


def normalize_cameras(items: object) -> tuple[str, ...]:
    """Extract deduplicated, ordered valid camera names from GraphQL/REST streaming lists."""
    if not isinstance(items, (list, tuple)):
        return ()
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("streamingUrl")
        if not isinstance(url, str) or not url.strip():
            url = item.get("streaming_url")
        if not isinstance(url, str) or not url.strip():
            continue
        raw_type = item.get("streamingType")
        if not isinstance(raw_type, str) or not raw_type.strip():
            raw_type = item.get("streaming_type")
        if not isinstance(raw_type, str):
            continue
        cam = raw_type.strip().lower().replace("_", "-")
        if not cam or cam == "unknown" or not _CAMERA_RE.fullmatch(cam):
            continue
        if cam not in seen:
            seen.add(cam)
            result.append(cam)
    return tuple(result)


def _validate_epoch(epoch: int) -> int | None:
    if epoch < _MIN_EPOCH or epoch > _MAX_EPOCH:
        return None
    try:
        datetime.fromtimestamp(epoch, timezone.utc).astimezone()
    except (OSError, OverflowError, ValueError):
        return None
    return epoch


def parse_iso_epoch(value: object) -> int | None:
    """Safely parse a timezone-aware ISO-8601 string or epoch seconds into an int."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        if value < _MIN_EPOCH or value > _MAX_EPOCH:
            return None
        return _validate_epoch(int(value))
    if isinstance(value, str):
        cleaned = clean_iso_timestamp(value.strip())
        if cleaned is None:
            return None
        try:
            dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            return None
        return _validate_epoch(int(dt.timestamp()))
    return None


def _normalize_program_id(value: object) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value) if value > 0 and _POSITIVE_ID_RE.fullmatch(str(value)) else ""
    if not isinstance(value, str):
        return ""
    if _CONTROL_RE.search(value):
        return ""
    raw = value.strip()
    if not raw:
        return ""
    if _POSITIVE_ID_RE.fullmatch(raw):
        return raw
    match = _PROGRAM_GID_TEXT_RE.fullmatch(raw)
    if match:
        return match.group(1)
    decoded = _decode_b64_gid_text(raw)
    if decoded is not None:
        match = _PROGRAM_GID_TEXT_RE.fullmatch(decoded)
        if match:
            return match.group(1)
    return ""


def _normalize_episode_id(value: object) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        text = str(value)
        return text if value > 0 and _POSITIVE_ID_RE.fullmatch(text) else ""
    if not isinstance(value, str):
        return ""
    if _CONTROL_RE.search(value):
        return ""
    raw = value.strip()
    if not raw:
        return ""
    if _POSITIVE_ID_RE.fullmatch(raw):
        return raw
    match = _EPISODE_GID_TEXT_RE.fullmatch(raw)
    if match:
        return match.group(1)
    match = _EPISODE_HREF_RE.match(raw)
    if match:
        return match.group(1)
    decoded = _decode_b64_gid_text(raw)
    if decoded is not None:
        match = _EPISODE_GID_TEXT_RE.fullmatch(decoded)
        if match:
            return match.group(1)
    return ""


def _extract_cast_value(value: object, _depth: int = 0) -> str:
    if _depth > _MAX_JSON_DEPTH:
        return ""
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, dict):
        return _clean_text(value.get("name") or value.get("title") or "")
    if isinstance(value, (list, tuple)):
        names: list[str] = []
        seen: set[str] = set()
        for entry in value:
            name = _extract_cast_value(entry, _depth + 1)
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                names.append(name)
        return _clean_text(" / ".join(names))
    return ""


def extract_program_fields(node: dict) -> tuple[str, str, str]:
    """Extract normalized (program_id, series, cast) from GraphQL or REST episode dicts."""
    if not isinstance(node, dict):
        return "", "", ""
    program = node.get("program")
    prog_dict = program if isinstance(program, dict) else {}

    program_id = ""
    for candidate in (prog_dict.get("id"), node.get("program_id"), node.get("programId")):
        pid = _normalize_program_id(candidate)
        if pid:
            program_id = pid
            break

    series = ""
    for candidate in (
        prog_dict.get("name"),
        prog_dict.get("title"),
        node.get("program_name"),
        node.get("programName"),
        node.get("series"),
    ):
        text = _clean_text(candidate)
        if text:
            series = text
            break

    cast = ""
    for candidate in (
        node.get("teachers"),
        prog_dict.get("teachers"),
        prog_dict.get("teacher"),
        prog_dict.get("cast"),
        prog_dict.get("casts"),
        node.get("cast"),
        node.get("casts"),
        node.get("teacher_name"),
        node.get("teacherName"),
        node.get("performer_name"),
        node.get("performerName"),
    ):
        text = _extract_cast_value(candidate)
        if text:
            cast = text
            break

    return program_id, series, cast


def _split_title_text(title_text: str) -> tuple[str, str, str]:
    """Split '<cast>「<episode_title>」<series> | ...' safely even with nested 「」 or pipes."""
    cleaned = _clean_text(title_text, max_len=500)
    if not cleaned:
        return "", "", ""
    if "「" in cleaned and "」" in cleaned:
        open_idx = cleaned.find("「")
        close_idx = cleaned.rfind("」")
        if open_idx < close_idx:
            left = cleaned[:open_idx]
            ep_part = cleaned[open_idx + 1:close_idx]
            after = cleaned[close_idx + 1:]
            right = _TITLE_SPLIT_RE.split(after, maxsplit=1)[0].strip()
            return _clean_text(left), _clean_text(ep_part), _clean_text(right)
    base = _TITLE_SPLIT_RE.split(cleaned, maxsplit=1)[0].strip()
    return "", _clean_text(base), ""


class _EpisodeHtmlParser(HTMLParser):
    """Collect structured scripts, main-content /programs/<id> anchor blocks, h1, and title."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_title = False
        self.title_parts: list[str] = []

        self.in_h1 = False
        self.h1_done = False
        self.h1_parts: list[str] = []

        self.active_script_kind: str = ""
        self.script_parts: list[str] = []
        self.json_ld_texts: list[str] = []
        self.next_data_texts: list[str] = []

        self._ignored_section_depth = 0
        self._after_h2 = False

        self.program_candidates: list[tuple[str, list[str]]] = []
        self.program_id: str = ""
        self.in_program_anchor = False
        self.program_anchor_depth = 0
        self.program_blocks: list[str] = []
        self._block_buf: list[str] = []

    def _flush_block(self) -> None:
        if not self._block_buf:
            return
        text = _clean_text("".join(self._block_buf), max_len=_MAX_DESCRIPTION_LEN)
        self._block_buf.clear()
        if text:
            self.program_blocks.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if t in _IGNORED_SECTION_TAGS:
            self._ignored_section_depth += 1
        elif t == "h2":
            self._after_h2 = True

        if t == "title" and not self.title_parts:
            self.in_title = True
        elif t == "h1" and not self.h1_done:
            self.in_h1 = True
        elif t == "script":
            script_id = attr_map.get("id", "")
            script_type = attr_map.get("type", "").lower()
            if script_id == "__NEXT_DATA__":
                self.active_script_kind = "next_data"
                self.script_parts = []
            elif script_type == "application/ld+json":
                self.active_script_kind = "json_ld"
                self.script_parts = []
        elif t == "a":
            if self.in_program_anchor:
                self.program_anchor_depth += 1
            elif self._ignored_section_depth == 0 and not self._after_h2:
                href = attr_map.get("href", "").strip()
                match = _PROGRAM_HREF_RE.match(href)
                if match:
                    self.program_id = match.group(1)
                    self.in_program_anchor = True
                    self.program_anchor_depth = 1
                    self.program_blocks = []
                    self._block_buf.clear()
        elif self.in_program_anchor and t in _BLOCK_TAGS:
            self._flush_block()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.in_program_anchor and tag.lower() in _BLOCK_TAGS:
            self._flush_block()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _IGNORED_SECTION_TAGS and self._ignored_section_depth > 0:
            self._ignored_section_depth -= 1

        if t == "title" and self.in_title:
            self.in_title = False
        elif t == "h1" and self.in_h1:
            self.in_h1 = False
            self.h1_done = True
        elif t == "script" and self.active_script_kind:
            payload = "".join(self.script_parts).strip()
            if payload:
                if self.active_script_kind == "next_data":
                    self.next_data_texts.append(payload)
                elif self.active_script_kind == "json_ld":
                    self.json_ld_texts.append(payload)
            self.active_script_kind = ""
            self.script_parts = []
        elif self.in_program_anchor:
            if t == "a":
                self.program_anchor_depth -= 1
                if self.program_anchor_depth <= 0:
                    self._flush_block()
                    self.program_candidates.append((self.program_id, list(self.program_blocks)))
                    self.program_id = ""
                    self.program_blocks = []
                    self.in_program_anchor = False
            elif t in _BLOCK_TAGS:
                self._flush_block()

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
        if self.in_h1:
            self.h1_parts.append(data)
        if self.active_script_kind:
            self.script_parts.append(data)
        if self.in_program_anchor:
            self._block_buf.append(data)


def _is_allowed_json_ld_type(obj: dict) -> bool:
    raw_type = obj.get("@type")
    if isinstance(raw_type, str):
        return raw_type.strip() in _ALLOWED_JSON_LD_TYPES
    if isinstance(raw_type, (list, tuple)):
        return any(isinstance(t, str) and t.strip() in _ALLOWED_JSON_LD_TYPES for t in raw_type)
    return False


def _node_episode_id(obj: dict) -> str:
    for key in ("id", "episodeId", "episode_id", "identifier", "@id", "url"):
        eid = _normalize_episode_id(obj.get(key))
        if eid:
            return eid
    return ""


def _extract_from_json_ld(payload: object, *, target_eid: str | None = None) -> tuple[dict[str, str], bool]:
    out = {"program_id": "", "series": "", "cast": "", "title": "", "description": ""}
    matched_eid = False
    items: list[dict] = []

    def collect(node: object, depth: int = 0) -> None:
        if depth > _MAX_JSON_DEPTH:
            return
        if isinstance(node, dict):
            if _is_allowed_json_ld_type(node):
                items.append(node)
            graph = node.get("@graph")
            if isinstance(graph, list):
                for entry in graph:
                    collect(entry, depth + 1)
        elif isinstance(node, list):
            for entry in node:
                collect(entry, depth + 1)

    collect(payload)

    for obj in items:
        obj_eid = _node_episode_id(obj)
        if target_eid is not None and obj_eid and obj_eid != target_eid:
            continue
        if target_eid is not None and obj_eid == target_eid:
            matched_eid = True
        if not out["title"]:
            out["title"] = _clean_text(obj.get("name") or obj.get("headline") or "")
        if not out["description"]:
            out["description"] = _clean_multiline(obj.get("description") or "")
        part_of = obj.get("partOfSeries")
        if isinstance(part_of, dict):
            if not out["series"]:
                out["series"] = _clean_text(part_of.get("name") or "")
            if not out["program_id"]:
                for key in ("identifier", "@id", "url"):
                    val = part_of.get(key)
                    if isinstance(val, str):
                        m = _PROGRAM_HREF_RE.search(val)
                        if m:
                            out["program_id"] = m.group(1)
                            break
                    elif isinstance(val, int) and not isinstance(val, bool):
                        out["program_id"] = _normalize_program_id(val)
                        if out["program_id"]:
                            break
        if not out["cast"]:
            for key in ("performer", "actor", "creator"):
                cast_val = _extract_cast_value(obj.get(key))
                if cast_val:
                    out["cast"] = cast_val
                    break
        if not out["program_id"]:
            pid = _normalize_program_id(obj.get("program_id") or obj.get("programId"))
            if pid:
                out["program_id"] = pid
    return out, matched_eid


def _merge_episode_dict(out: dict[str, str], node: dict) -> None:
    pid, series, cast = extract_program_fields(node)
    if not out["program_id"] and pid:
        out["program_id"] = pid
    if not out["series"] and series:
        out["series"] = series
    if not out["cast"] and cast:
        out["cast"] = cast
    if not out["title"]:
        out["title"] = _clean_text(node.get("title") or node.get("name") or "")
    if not out["description"]:
        out["description"] = _clean_multiline(node.get("description") or "")


def _get_nested_dict(root: object, path: tuple[str, ...]) -> dict | None:
    cur = root
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur if isinstance(cur, dict) else None


def _extract_from_next_data(payload: object, *, target_eid: str | None = None) -> dict[str, str]:
    out = {"program_id": "", "series": "", "cast": "", "title": "", "description": ""}

    if target_eid is None:
        for path in _PRIMARY_NEXT_DATA_PATHS:
            node = _get_nested_dict(payload, path)
            if node is not None:
                _merge_episode_dict(out, node)
                if any(out.values()):
                    break
        return out

    def walk(node: object, depth: int = 0) -> None:
        if depth > _MAX_JSON_DEPTH:
            return
        if isinstance(node, dict):
            node_eid = _node_episode_id(node)
            if node_eid == target_eid:
                has_prog = isinstance(node.get("program"), dict)
                has_episode_shape = has_prog or any(
                    k in node for k in ("program_id", "programId", "program_name", "programName", "series", "title", "name")
                )
                if has_episode_shape:
                    _merge_episode_dict(out, node)
            for key, val in node.items():
                if isinstance(key, str) and key.lower() in _SKIP_NEXT_DATA_KEYS:
                    continue
                if isinstance(val, (dict, list)):
                    walk(val, depth + 1)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    walk(item, depth + 1)

    walk(payload)
    return out


def _extract_layer_a(
    parser: _EpisodeHtmlParser,
    *,
    target_eid: str | None = None,
) -> tuple[dict[str, str], dict[str, str], bool]:
    next_out = {"program_id": "", "series": "", "cast": "", "title": "", "description": ""}
    ld_out = {"program_id": "", "series": "", "cast": "", "title": "", "description": ""}
    ld_matched_eid = False
    for raw_json in parser.next_data_texts:
        try:
            data = json.loads(raw_json)
        except (ValueError, TypeError, RecursionError):
            continue
        parsed = _extract_from_next_data(data, target_eid=target_eid)
        for key, val in parsed.items():
            if not next_out[key] and val:
                next_out[key] = val
    for raw_json in parser.json_ld_texts:
        try:
            data = json.loads(raw_json)
        except (ValueError, TypeError, RecursionError):
            continue
        parsed, matched = _extract_from_json_ld(data, target_eid=target_eid)
        if matched:
            ld_matched_eid = True
        for key, val in parsed.items():
            if not ld_out[key] and val:
                ld_out[key] = val
    return next_out, ld_out, ld_matched_eid


def _parse_program_blocks(
    blocks: list[str],
    title_cast: str,
    title_series: str,
) -> tuple[str, str, str]:
    if len(blocks) >= 2:
        return (
            _clean_text(blocks[0]),
            _clean_text(blocks[1]),
            _clean_multiline("\n".join(blocks[2:])),
        )
    if len(blocks) == 1:
        sole = _clean_text(blocks[0])
        sole_cf = sole.casefold()
        title_cast_cf = title_cast.casefold()
        title_series_cf = title_series.casefold()
        if title_cast_cf and sole_cf == title_cast_cf and sole_cf != title_series_cf:
            return sole, "", ""
        if title_series_cf and sole_cf == title_series_cf:
            return "", sole, ""
        if title_cast_cf and sole_cf == title_cast_cf:
            return sole, "", ""
        return "", sole, ""
    return "", "", ""


def _text_matches_title(candidate: str, expected: str) -> bool:
    if not candidate or not expected:
        return False
    c = candidate.casefold()
    e = expected.casefold()
    return c == e or c in e or e in c


def _select_dom_program_candidate(
    candidates: list[tuple[str, list[str]]],
    title_cast: str,
    title_series: str,
) -> tuple[str, str, str, str]:
    if not candidates:
        return "", "", "", ""
    has_title_ref = bool(title_cast or title_series)
    best_score = -1
    best_result = ("", "", "", "")
    for pid, blocks in candidates:
        dom_cast, dom_series, dom_desc = _parse_program_blocks(blocks, title_cast, title_series)
        if not has_title_ref:
            return pid, dom_cast, dom_series, dom_desc
        score = 0
        if _text_matches_title(dom_cast, title_cast):
            score += 1
        if _text_matches_title(dom_series, title_series):
            score += 1
        if score > best_score:
            best_score = score
            best_result = (pid, dom_cast, dom_series, dom_desc)
    if has_title_ref and best_score <= 0:
        return "", "", "", ""
    return best_result


def extract_public_episode_html(html: str, *, expected_eid: str | None = None) -> PublicPageMeta:
    """Extract authoritative episode metadata from a NATSLIVE public HTML page.

    Layer order:
      A. Strictly filtered embedded JSON (__NEXT_DATA__ / application/ld+json)
      B. Rails SSR DOM (main-content /programs/<id> anchor blocks + <h1>), cross-checked with <title>
      C. Robust <title> fallback supporting nested 「...」 and pipes inside 「...」
    """
    if not isinstance(html, str) or not html.strip():
        return PublicPageMeta()

    target_eid = _normalize_episode_id(expected_eid) if expected_eid is not None else None

    parser = _EpisodeHtmlParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return PublicPageMeta()

    # Layer A: embedded structured JSON
    next_data, json_ld, ld_matched_eid = _extract_layer_a(parser, target_eid=target_eid)

    # Layer C parsed early so Layer B anchors can disambiguate cast vs series and cross-check.
    title_cast, title_ep, title_series = _split_title_text("".join(parser.title_parts))

    # Layer B: Rails SSR DOM (main content only, cross-checked against <title>)
    dom_program_id, dom_cast, dom_series, dom_description = _select_dom_program_candidate(
        parser.program_candidates,
        title_cast,
        title_series,
    )
    h1_title = _clean_text("".join(parser.h1_parts))
    dom_verified = bool(dom_program_id and h1_title)

    if dom_verified and not ld_matched_eid:
        return PublicPageMeta(
            program_id=next_data["program_id"] or dom_program_id or json_ld["program_id"],
            series=next_data["series"] or dom_series or json_ld["series"] or title_series,
            cast=next_data["cast"] or dom_cast or json_ld["cast"] or title_cast,
            title=next_data["title"] or h1_title or json_ld["title"] or title_ep,
            description=next_data["description"] or dom_description or json_ld["description"],
        )

    return PublicPageMeta(
        program_id=next_data["program_id"] or json_ld["program_id"] or dom_program_id,
        series=next_data["series"] or json_ld["series"] or dom_series or title_series,
        cast=next_data["cast"] or json_ld["cast"] or dom_cast or title_cast,
        title=next_data["title"] or json_ld["title"] or h1_title or title_ep,
        description=next_data["description"] or json_ld["description"] or dom_description,
    )


def _is_placeholder_title(title: str) -> bool:
    cleaned = _clean_text(title)
    if not cleaned:
        return True
    if cleaned.casefold() in _PLACEHOLDER_TITLES:
        return True
    return bool(_PLACEHOLDER_PREFIX_RE.fullmatch(cleaned))


def merge_episode_meta(primary: EpisodeMeta, public: PublicPageMeta | None = None) -> EpisodeMeta:
    """Enrich primary EpisodeMeta with public page metadata without overriding live API facts."""
    if public is None:
        return primary

    title = primary.title
    pub_title = _clean_text(public.title)
    if pub_title:
        if _is_placeholder_title(primary.title):
            title = pub_title
        elif (
            _EPISODE_PREFIX_RE.match(pub_title)
            and not _EPISODE_PREFIX_RE.match(primary.title.strip())
            and primary.title.strip().casefold() in pub_title.casefold()
        ):
            title = pub_title

    return replace(
        primary,
        title=title,
        program_id=primary.program_id or public.program_id,
        series=primary.series or public.series,
        cast=primary.cast or public.cast,
        description=primary.description or public.description,
    )
