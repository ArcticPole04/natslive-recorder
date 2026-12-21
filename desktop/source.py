"""Fetch schedule through P1; enrich only from public episode pages."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime
from html.parser import HTMLParser
from urllib.request import HTTPRedirectHandler, build_opener

from recorder import cli

from .core import Episode

ON_AIR_LIMIT = 30
SCHEDULED_LIMIT = 50

QUERY = (
    f"{{ onAirEpisodes: episodes(liveStatus: ON_AIR, first: {ON_AIR_LIMIT}) {{ edges {{ node {{ id title startedAt startsAt }} }} }}\n"
    f" scheduledEpisodes: episodes(liveStatus: SCHEDULED, orderBy:{{orderDirection: ASC, episodeOrderField: STARTS_AT}}, first: {SCHEDULED_LIMIT}) {{ edges {{ node {{ id title startsAt }} }} }} }}"
)

EPISODE_STATE_QUERY = (
    "query EpisodeState($episodeId: ID!) { node(id: $episodeId) { "
    "... on Episode { id liveStreamings { streamingUrl } } } }"
)

# The schedule has no reliable live end time. This is only a fallback estimate
# for display/replay timing; Planner reconnects from fresh ON_AIR facts.
LIVE_ESTIMATE_SECONDS = 3600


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
            eid = str(cli.numeric_episode(gid))
            if not re.fullmatch(r"[1-9][0-9]{0,14}", eid):
                raise ValueError("无效场次")
            start = stamp(node.get("startedAt") or node["startsAt"])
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
