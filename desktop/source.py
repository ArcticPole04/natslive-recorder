"""Fetch schedule through P1; enrich only from public episode pages."""

from __future__ import annotations

import base64
import math
import re
import time
import unicodedata
from dataclasses import replace
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from recorder import service

from .core import Episode

ON_AIR_LIMIT = 30
SCHEDULED_LIMIT = 50

QUERY = (
    f"{{ onAirEpisodes: episodes(liveStatus: ON_AIR, first: {ON_AIR_LIMIT}) {{ edges {{ node {{ id title startedAt startsAt liveStreamings {{ streamingType streamingUrl }} }} }} }}\n"
    f" scheduledEpisodes: episodes(liveStatus: SCHEDULED, orderBy:{{orderDirection: ASC, episodeOrderField: STARTS_AT}}, first: {SCHEDULED_LIMIT}) {{ edges {{ node {{ id title startsAt }} }} }} }}"
)

EPISODE_STATE_QUERY = (
    "query EpisodeState($episodeId: ID!) { node(id: $episodeId) { "
    "... on Episode { id liveStreamings { streamingUrl } } } }"
)

EPISODE_LOOKUP_QUERY = (
    "query EpisodeLookup($episodeId: ID!) { node(id: $episodeId) { "
    "... on Episode { id title startsAt startedAt endedAt "
    "liveStreamings { streamingType streamingUrl } "
    "archiveStreamings { streamingType streamingUrl } } } }"
)

# The schedule has no reliable live end time. This is only a fallback estimate
# for display/replay timing; Planner reconnects from fresh ON_AIR facts.
LIVE_ESTIMATE_SECONDS = 3600

_EID_RE = re.compile(r"[1-9][0-9]{0,14}")
_EPISODE_PATH_RE = re.compile(r"/episodes/([1-9][0-9]{0,14})/?")
_CAMERA_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_OFFICIAL_HOSTS = ("natslive.jp", "www.natslive.jp")


def _episode_gid(eid: str) -> str:
    return base64.b64encode(f"Episode-{eid}".encode("ascii")).decode("ascii")


def parse_episode_ref(raw: str) -> tuple[str, str]:
    """Parse an episode number, official episode URL, or Base64 GID."""
    if not isinstance(raw, str):
        raise ValueError("场次引用无效")
    if any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in raw):
        raise ValueError("场次引用无效")
    text = raw.strip()
    if not text:
        raise ValueError("场次引用无效")
    if _EID_RE.fullmatch(text):
        return text, _episode_gid(text)
    if text.isdigit():
        raise ValueError("场次号无效")
    if "://" in text:
        parts = urlsplit(text)
        if parts.scheme not in ("http", "https"):
            raise ValueError("场次链接无效")
        if parts.username is not None or parts.password is not None:
            raise ValueError("场次链接无效")
        try:
            port = parts.port
        except ValueError as exc:
            raise ValueError("场次链接无效") from exc
        default_port = 443 if parts.scheme == "https" else 80
        if port is not None and port != default_port:
            raise ValueError("场次链接无效")
        raw_host = parts.hostname or ""
        if not raw_host.isascii() or raw_host.lower() not in _OFFICIAL_HOSTS:
            raise ValueError("仅支持 natslive.jp 官方节目链接")
        found = _EPISODE_PATH_RE.fullmatch(parts.path)
        if not found:
            raise ValueError("场次链接无效")
        eid = found.group(1)
        return eid, _episode_gid(eid)
    try:
        eid = str(service.numeric_episode(text))
    except ValueError as exc:
        raise ValueError("场次引用无效") from exc
    if not _EID_RE.fullmatch(eid):
        raise ValueError("场次引用无效")
    canonical_gid = _episode_gid(eid)
    if text not in (canonical_gid, canonical_gid.rstrip("=")):
        raise ValueError("场次引用无效")
    return eid, canonical_gid


def _normalized_cameras(items: object) -> list[str]:
    cameras: list[str] = []
    if not isinstance(items, list):
        return cameras
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("streamingUrl") or item.get("streaming_url")
        if not isinstance(url, str) or not url.strip():
            continue
        raw_type = item.get("streamingType")
        if raw_type is None:
            raw_type = item.get("streaming_type")
        if not isinstance(raw_type, str) or not raw_type.strip():
            continue
        cam = raw_type.strip().casefold().replace("_", "-")
        if not _CAMERA_RE.fullmatch(cam) or cam == "unknown":
            continue
        if cam not in cameras:
            cameras.append(cam)
    return cameras


_MIN_VALID_EPOCH = 86_400
_MAX_VALID_EPOCH = 4_102_444_800


def _valid_epoch(value: object) -> bool:
    if type(value) is not int or not (_MIN_VALID_EPOCH <= value <= _MAX_VALID_EPOCH):
        return False
    try:
        datetime.fromtimestamp(value, UTC).astimezone()
    except (OSError, OverflowError, ValueError):
        return False
    return True


def _node_timestamp(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    ts: int | None = None
    if isinstance(value, int):
        ts = value
    elif isinstance(value, float):
        if math.isfinite(value):
            ts = int(value)
    elif isinstance(value, str) and value.strip():
        try:
            ts = stamp(value.strip())
        except ValueError:
            return None
    if ts is None or not _valid_epoch(ts):
        return None
    return ts


def lookup_episode(client: object, raw_ref: str) -> dict:
    eid, gid = parse_episode_ref(raw_ref)
    code, payload = client._graphql(EPISODE_LOOKUP_QUERY, {"episodeId": gid})
    if code != 200 or not isinstance(payload, dict) or payload.get("errors"):
        raise RuntimeError("未找到对应场次或返回归属不匹配")
    data = payload.get("data")
    node = data.get("node") if isinstance(data, dict) else None
    node_id = node.get("id") if isinstance(node, dict) else None
    if not isinstance(node_id, str) or node_id not in (gid, gid.rstrip("=")):
        raise RuntimeError("未找到对应场次或返回归属不匹配")
    live_cameras = _normalized_cameras(node.get("liveStreamings"))
    archive_cameras = _normalized_cameras(node.get("archiveStreamings"))
    now_ts = int(time.time())
    ended = _node_timestamp(node.get("endedAt"))
    is_ended = ended is not None and ended <= now_ts
    has_live = bool(live_cameras) and not is_ended
    has_archive = bool(archive_cameras)
    episode_cameras = tuple(live_cameras if has_live else archive_cameras)
    started = _node_timestamp(node.get("startedAt"))
    if started is None:
        started = _node_timestamp(node.get("startsAt"))
    if started is not None:
        start = started
        end = (
            ended
            if ended is not None
            else (
                start + LIVE_ESTIMATE_SECONDS
                if _valid_epoch(start + LIVE_ESTIMATE_SECONDS)
                else start
            )
        )
    elif ended is not None:
        end = ended
        cand_start = end - LIVE_ESTIMATE_SECONDS
        start = cand_start if _valid_epoch(cand_start) else end
    else:
        start = now_ts
        end = start + LIVE_ESTIMATE_SECONDS
    title = str(node.get("title") or "标题待公布")[:250]
    return {
        "episode": Episode(
            eid, title, "", "", "", start, end, node_id, live=has_live, cameras=episode_cameras
        ),
        "has_live": has_live,
        "has_archive": has_archive,
        "live_cameras": live_cameras,
        "archive_cameras": archive_cameras,
    }


def stamp(value: str) -> int:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("未指定时区")
    return int(dt.timestamp())


def parse_with_meta(data: dict) -> tuple[list[Episode], dict]:
    by_id = {}
    counts = {"onAirEpisodes": 0, "scheduledEpisodes": 0}
    for name, live in [("scheduledEpisodes", False), ("onAirEpisodes", True)]:
        page = data.get(name) if isinstance(data, dict) else None
        edges = page.get("edges") if isinstance(page, dict) else None
        if not isinstance(edges, list):
            raise ValueError("节目表列表格式错误")
        counts[name] = len(edges)
        for edge in edges:
            node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(node, dict) or not node.get("id"):
                raise ValueError("节目表场次格式错误")
            gid = str(node["id"])
            eid = str(service.numeric_episode(gid))
            if not re.fullmatch(r"[1-9][0-9]{0,14}", eid):
                raise ValueError("无效场次")
            start = stamp(node.get("startedAt") or node["startsAt"])
            node_cameras = tuple(_normalized_cameras(node.get("liveStreamings")))
            by_id[eid] = Episode(
                eid,
                str(node.get("title") or "标题待公布")[:250],
                "",
                "",
                "",
                start,
                start + LIVE_ESTIMATE_SECONDS,
                gid,
                live,
                node_cameras,
            )
    meta = {
        "on_air_count": counts["onAirEpisodes"],
        "scheduled_count": counts["scheduledEpisodes"],
        "on_air_truncated": counts["onAirEpisodes"] >= ON_AIR_LIMIT,
        "scheduled_truncated": counts["scheduledEpisodes"] >= SCHEDULED_LIMIT,
    }
    return list(by_id.values()), meta


def parse(data: dict) -> list[Episode]:
    eps, _ = parse_with_meta(data)
    return eps


def fetch_with_meta(client: object) -> tuple[list[Episode], dict]:
    code, payload = client._graphql(QUERY)
    if code != 200 or payload.get("errors"):
        raise RuntimeError("节目表暂不可用")
    return parse_with_meta(payload["data"])


def fetch(client: object) -> list[Episode]:
    eps, _ = fetch_with_meta(client)
    return eps


def probe_episode_state(client: object, gid: str) -> str | None:
    """Read-only single-episode live check when schedule pages are truncated.

    Returns 'live', 'not_live', or None on query/network failure (never guesses ended).
    """
    if not gid:
        return None
    try:
        code, payload = client._graphql(EPISODE_STATE_QUERY, {"episodeId": gid})
        if code != 200 or not isinstance(payload, dict) or payload.get("errors"):
            return None
        node = (payload.get("data") or {}).get("node")
        if not isinstance(node, dict):
            return "not_live"
        streams = node.get("liveStreamings")
        if isinstance(streams, list) and any(
            isinstance(s, dict) and s.get("streamingUrl") for s in streams
        ):
            return "live"
        return "not_live"
    except Exception:
        return None


class PublicPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = ""
        self.in_title = False
        self.program = False
        self.parts = []
        self.first = False
        self.content = []
        self.skip = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in ("script", "style"):
            self.skip = True
        if tag == "title":
            self.in_title = True
        if tag == "h1":
            self.first = True
        if tag == "h2":
            self.first = False
        if tag == "a" and re.fullmatch(
            "/programs/[0-9]+", dict(attrs).get("href") or ""
        ):
            self.program = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        if tag == "a":
            self.program = False
        if tag in ("script", "style"):
            self.skip = False

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        data = " ".join(data.split())
        if not data:
            return
        if self.in_title:
            self.title += data
        if self.program:
            self.parts.append(data)
        elif self.first:
            self.content.append(data)


def extract(html: str) -> tuple[str, str, str]:
    p = PublicPage()
    p.feed(html)
    p.close()
    headline = re.match(r"(.+?)「.+」(.+?)\s*[|｜]", p.title)
    names, series = headline.groups() if headline else (p.parts + ["", ""])[:2]
    text = "\n".join(
        dict.fromkeys(
            s
            for s in p.content + p.parts
            if s not in (names, series, "Xでポスト")
            and not re.search(r"\d+:\d+.*配信", s)
        )
    )
    return names[:300], series[:300], text[:3000]


def enrich(e: Episode, meta: tuple[str, str, str]) -> Episode:
    return replace(e, cast=meta[0], series=meta[1], description=meta[2])


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def details(eid: str) -> tuple[str, str, str]:
    if not re.fullmatch(r"[1-9][0-9]{0,14}", eid):
        raise ValueError("无效场次")
    with build_opener(NoRedirect()).open(
        "https://natslive.jp/episodes/" + eid, timeout=8
    ) as response:
        result = extract(response.read(1024 * 1024).decode("utf-8"))
    if not result[0]:
        raise ValueError("出演者信息未公布或页面格式有变")
    return result
