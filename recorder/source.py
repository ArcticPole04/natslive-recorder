"""Source resolution: GraphQL / REST -> StreamDescriptor.

Read-only. Every request carries the client header contract; no media request
is made here. Tests inject a fake transport.
"""
from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Callable
from urllib.parse import urlsplit

from .credential import CredentialError, CredentialErrorKind, TokenManager
from .retry import RetryError, RetryPolicy, request_json
from .util import build_logger

JsonTransport = Callable[[str, dict[str, str], bytes], tuple[int, dict]]


class _CredentialAbort(BaseException):
    def __init__(self, error):
        self.error = error


@dataclass
class StreamDescriptor:
    url: str
    mode: str  # "live" | "vod"
    title: str = ""
    episode_id: str = ""
    streaming_type: str = "main"
    rendition: str = ""
    started_at: str | None = None
    ended_at: str | None = None


@dataclass
class SourceConfig:
    graphql_url: str
    rest_base: str
    app_version: str = "261104"
    os_version: str = "34"
    cdid: str = "android:p1-recorder"
    package: str = "com.cookpad.android.cookpad_tv"
    version_code: str = "1001006"
    device: str = "Pixel"
    carrier: str = ""
    extra: str = ""


def build_headers(token: str | None, cfg: SourceConfig) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-COOKPAD-TV-APP-VERSION": cfg.app_version,
        "X-COOKPAD-TV-OS-VERSION": cfg.os_version,
        "X-COOKPAD-TV-CDID": cfg.cdid,
        "X-Model": cfg.device,
        "X-Product": cfg.device,
        "X-Brand": "google",
        "User-Agent": (
            f"{cfg.package}/{cfg.version_code}; Android/{cfg.os_version}; "
            f"{cfg.device}; {cfg.carrier}; {cfg.extra}"
        ).encode("ascii", "ignore").decode("ascii"),
    }
    if token:
        headers["X-Authorization"] = f"Bearer {token}"
    return headers


def default_json_transport(url: str, headers: dict[str, str], body: bytes, timeout: float = 15.0):
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8"))
        except Exception:
            payload = {}
        return e.code, payload, dict(e.headers)


def _walk(obj, key_names: set[str]):
    """Yield dict/list nodes, calling `on_dict` for matching keys recursively."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v, key_names)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, key_names)


def find_streams(payload: dict | list) -> list[dict]:
    """Collect {url, type, name} from either camelCase (GraphQL) or snake_case (REST)."""
    out: list[dict] = []
    for node in _walk(payload, set()):
        url = node.get("streamingUrl") or node.get("streaming_url")
        if not isinstance(url, str) or not url:
            continue
        out.append({
            "url": url,
            "type": node.get("streamingType") or node.get("streaming_type") or node.get("name") or "unknown",
            "name": node.get("name") or "",
        })
    return out


_ISO_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)"
)


def _clean_iso_timestamp(value: object) -> str | None:
    if not isinstance(value, str) or not _ISO_TIMESTAMP_RE.fullmatch(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    return value if parsed.tzinfo is not None else None


def _normalize_camera(value: object) -> str:
    return str(value or "unknown").casefold().replace("_", "-")


def _extract_camera_names(streams: list[dict]) -> list[str]:
    names: list[str] = []
    for s in streams:
        cam = _normalize_camera(s.get("type"))
        if cam and cam not in names:
            names.append(cam)
    return names


def _pick_stream(streams: list[dict], preferred: str = "main") -> dict | None:
    if not streams:
        return None
    candidates = {s["url"]: s for s in streams
                  if _normalize_camera(s.get("type", "")) == preferred}
    if len(candidates) > 1:
        raise RuntimeError("AMBIGUOUS_STREAM_TARGET")
    if candidates:
        return next(iter(candidates.values()))
    if preferred == "main" and len(streams) == 1 and streams[0]["type"] == "unknown":
        return streams[0]
    return None


class SourceClient:
    TOP_PAGE = (
        "query TopPage { onAirEpisodes: episodes(liveStatus: ON_AIR, first: 20) "
        "{ edges { node { id title liveStreamings { id streamingType streamingUrl } } } } }"
    )
    ARCHIVE_DETAIL = (
        "query ArchiveDetail($episodeId: ID!) { node(id: $episodeId) { "
        "... on Episode { id title archiveStreamings { id streamingType streamingUrl } } } }"
    )
    EPISODE_DETAIL = (
        "query EpisodeDetail($episodeId: ID!) { node(id: $episodeId) { "
        "... on Episode { id title liveStreamings { id streamingType streamingUrl } "
        "archiveStreamings { id streamingType streamingUrl } } } }"
    )
    EPISODE_BOUNDS = (
        "query EpisodeBounds($episodeId: ID!) { node(id: $episodeId) { "
        "... on Episode { id startedAt endedAt } } }"
    )

    def __init__(self, cfg: SourceConfig, tokens: TokenManager | None = None,
                 transport: JsonTransport | None = None,
                 get_transport: Callable[[str, dict[str, str]], tuple[int, dict]] | None = None,
                 retry_policy: RetryPolicy | None = None,
                 logger=None):
        self.cfg = cfg
        self.tokens = tokens
        self.transport = transport or default_json_transport
        self.get_transport = get_transport or self._urlopen_get
        # Transient network/TLS failures: 6 attempts, 2+4+8+16+16s backoff (~46s),
        # bounded; logic errors (401/404/binding) still stop immediately.
        self.retry_policy = retry_policy or RetryPolicy(max_attempts=6, base_s=2.0, factor=2, cap_s=16.0)
        self.log = logger or build_logger("recorder.source")

    def _request(self, send, url: str, headers: dict, body: bytes = b"") -> tuple[int, dict]:
        def guarded(u, h, b):
            try:
                return send(u, h, b)
            except CredentialError as exc:
                raise _CredentialAbort(exc) from None

        try:
            result, _, _ = request_json(guarded, url, headers, body, policy=self.retry_policy, logger=self.log)
            return result.status, result.payload
        except _CredentialAbort as abort:
            raise abort.error from None
        except RetryError as e:
            if isinstance(e.__cause__, CredentialError):
                raise e.__cause__ from None
            if e.kind == "AUTH_EXPIRED" or e.last_status == 401:
                return 401, {}
            raise

    def _refresh_once(self, stale_token: str | None) -> str:
        if self.tokens is None:
            raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, "401 without token manager")
        return self.tokens.force_refresh(stale_token=stale_token)

    @staticmethod
    def _split(result) -> tuple[int, dict, dict]:
        if isinstance(result, tuple) and len(result) >= 3:
            return result[0], result[1], result[2] or {}
        return result[0], result[1], {}

    def _post(self, url: str, headers: dict, body: bytes) -> tuple[int, dict, dict]:
        return self._split(self.transport(url, headers, body))

    def _get(self, url: str, headers: dict) -> tuple[int, dict, dict]:
        return self._split(self.get_transport(url, headers))

    @staticmethod
    def _urlopen_get(url: str, headers: dict[str, str], timeout: float = 15.0) -> tuple[int, dict, dict]:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8")), dict(e.headers)
            except Exception:
                return e.code, {}, dict(e.headers)

    def _token(self):
        return self.tokens.get_valid_id_token() if self.tokens else None

    def _graphql(self, query: str, variables: dict | None = None) -> tuple[int, dict]:
        token = self._token()
        body = json.dumps({"query": query, "variables": variables or {}}, ensure_ascii=False).encode("utf-8")
        headers = build_headers(token, self.cfg)
        status, payload = self._request(lambda u, h, b: self._post(u, h, b),
                                        self.cfg.graphql_url, headers, body)
        if status == 401 and self.tokens is not None:
            token = self._refresh_once(token)
            # Replay through _request so transient 5xx/timeouts use bounded retry,
            # while 401 still stops immediately without triggering a second refresh.
            status, payload = self._request(lambda u, h, b: self._post(u, h, b),
                                            self.cfg.graphql_url, build_headers(token, self.cfg), body)
            if status == 401:
                raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, "401 after refresh")
        return status, payload

    def _rest_get(self, path: str) -> tuple[int, dict]:
        token = self._token()
        headers = build_headers(token, self.cfg)
        headers.pop("Content-Type", None)
        status, payload = self._request(lambda u, h, b: self._get(u, h),
                                        self.cfg.rest_base + path, headers)
        if status == 401 and self.tokens is not None:
            token = self._refresh_once(token)
            headers = build_headers(token, self.cfg)
            headers.pop("Content-Type", None)
            status, payload = self._request(lambda u, h, b: self._get(u, h),
                                            self.cfg.rest_base + path, headers)
            if status == 401:
                raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, "401 after refresh")
        return status, payload

    def list_on_air(self) -> list[dict]:
        status, payload = self._graphql(self.TOP_PAGE)
        if status != 200:
            raise RuntimeError(f"TopPage HTTP {status}")
        if not isinstance(payload, dict) or payload.get("errors"):
            raise RuntimeError("ON_AIR_QUERY_FAILED")
        data = payload.get("data")
        page = data.get("onAirEpisodes") if isinstance(data, dict) else None
        edges = page.get("edges") if isinstance(page, dict) else None
        if not isinstance(edges, list):
            raise RuntimeError("ON_AIR_LIST_INVALID")
        items = []
        for edge in edges:
            node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(node, dict) or not node.get("id") or not isinstance(node.get("liveStreamings"), list):
                raise RuntimeError("ON_AIR_EPISODE_INVALID")
            streams = find_streams(node["liveStreamings"])
            if streams:
                items.append({"episode_id": str(node["id"]), "title": node.get("title", ""),
                              "streams": streams})
        return items

    def _resolve_graphql(self, query, episode_gid, mode, preferred):
        status, payload = self._graphql(query, {"episodeId": episode_gid})
        if status != 200:
            raise RuntimeError(f"EpisodeDetail HTTP {status}")
        node = (payload.get("data") or {}).get("node") or {}
        if payload.get("errors") or str(node.get("id")) != episode_gid:
            raise RuntimeError("UNBOUND_EPISODE")
        field = {"live": "liveStreamings", "vod": "archiveStreamings"}[mode]
        raw_streams = node.get(field)
        if mode == "vod" and (raw_streams is None or (isinstance(raw_streams, list) and len(raw_streams) == 0)):
            raise RuntimeError("ARCHIVE_NOT_READY")
        streams = find_streams(raw_streams if raw_streams is not None else [])
        stream = _pick_stream(streams, preferred)
        if not stream:
            raise RuntimeError("STREAM_TARGET_NOT_FOUND")
        return StreamDescriptor(url=stream["url"], mode=mode, title=node.get("title", ""),
                                episode_id=episode_gid, streaming_type=stream["type"])

    def list_archive_cameras(self, episode_gid: str) -> list[str]:
        status, payload = self._graphql(self.ARCHIVE_DETAIL, {"episodeId": episode_gid})
        if status != 200:
            raise RuntimeError(f"EpisodeDetail HTTP {status}")
        node = (payload.get("data") or {}).get("node") or {}
        if payload.get("errors") or str(node.get("id")) != episode_gid:
            raise RuntimeError("UNBOUND_EPISODE")
        raw_streams = node.get("archiveStreamings")
        if raw_streams is None or (isinstance(raw_streams, list) and len(raw_streams) == 0):
            return []
        streams = find_streams(raw_streams)
        if not streams:
            raise RuntimeError("STREAM_TARGET_NOT_FOUND")
        return _extract_camera_names(streams)

    def resolve_archive(self, episode_gid: str, preferred: str = "main") -> StreamDescriptor:
        return self._resolve_graphql(self.ARCHIVE_DETAIL, episode_gid, "vod", preferred)

    def resolve_episode(self, episode_gid: str, mode: str = "live", preferred: str = "main") -> StreamDescriptor:
        return self._resolve_graphql(self.EPISODE_DETAIL, episode_gid, mode, preferred)

    LIVE_FIELDS = "episode[__default__,live_streamings[__default__,variants]]"

    def list_live_cameras(self, episode_id: int) -> list[str]:
        status, payload = self._rest_get(f"/live_episodes/{episode_id}?fields={self.LIVE_FIELDS}")
        if status != 200:
            raise RuntimeError(f"live_episodes HTTP {status}")
        owners = [n for n in _walk(payload, set()) if str(n.get("id")) == str(episode_id)
                  and ("live_streamings" in n or "liveStreamings" in n)]
        if len(owners) != 1:
            raise RuntimeError("UNBOUND_EPISODE")
        node = owners[0]
        return _extract_camera_names(find_streams(node.get("live_streamings", node.get("liveStreamings"))))

    def resolve_live(self, episode_id: int, preferred: str = "main") -> StreamDescriptor:
        status, payload = self._rest_get(f"/live_episodes/{episode_id}?fields={self.LIVE_FIELDS}")
        if status != 200:
            raise RuntimeError(f"live_episodes HTTP {status}")
        owners = [n for n in _walk(payload, set()) if str(n.get("id")) == str(episode_id)
                  and ("live_streamings" in n or "liveStreamings" in n)]
        if len(owners) != 1:
            raise RuntimeError("UNBOUND_EPISODE")
        node = owners[0]
        stream = _pick_stream(find_streams(node.get("live_streamings", node.get("liveStreamings"))), preferred)
        if not stream:
            raise RuntimeError("STREAM_TARGET_NOT_FOUND")
        title = node.get("title", "")
        started, ended = self._bounds(node, episode_id)
        return StreamDescriptor(url=stream["url"], mode="live", title=title,
                                episode_id=str(episode_id), streaming_type=stream["type"],
                                started_at=started, ended_at=ended)

    @staticmethod
    def _bounds_strict(payload, episode_id):
        # Only actual platform timestamps for the requested episode. A scheduled
        # start or the first segment in a sliding window is not a programme start.
        owners = [node for node in _walk(payload, set())
                  if str(node.get("id")) == str(episode_id)
                  and ("live_streamings" in node or "liveStreamings" in node)]
        if len(owners) > 1:
            return None, None, True
        if len(owners) != 1:
            return None, None, False
        node = owners[0]
        return (_clean_iso_timestamp(node.get("started_at") or node.get("startedAt")),
                _clean_iso_timestamp(node.get("ended_at") or node.get("endedAt")), False)

    @classmethod
    def _bounds(cls, payload, episode_id):
        started, ended, _ = cls._bounds_strict(payload, episode_id)
        return started, ended

    def _has_valid_graphql_endpoint(self) -> bool:
        try:
            parsed = urlsplit(str(self.cfg.graphql_url))
        except ValueError:
            return False
        return parsed.scheme in ("http", "https") and bool(parsed.hostname)

    def _graphql_bounds(self, episode_id: int):
        if not self._has_valid_graphql_endpoint():
            return None, None
        gid = base64.b64encode(f"Episode-{int(episode_id)}".encode("ascii")).decode("ascii")
        status, payload = self._graphql(self.EPISODE_BOUNDS, {"episodeId": gid})
        if status != 200 or not isinstance(payload, dict) or payload.get("errors"):
            raise RuntimeError("BOUNDS_QUERY_FAILED")
        data = payload.get("data")
        node = data.get("node") if isinstance(data, dict) else None
        if not isinstance(node, dict):
            return None, None
        node_id = node.get("id")
        if not isinstance(node_id, str) or node_id not in (gid, gid.rstrip("=")):
            return None, None
        return (_clean_iso_timestamp(node.get("startedAt") or node.get("started_at")),
                _clean_iso_timestamp(node.get("endedAt") or node.get("ended_at")))

    def live_bounds(self, episode_id):
        started = ended = None
        ambiguous = False
        rest_error = None
        try:
            status, payload = self._rest_get(f"/live_episodes/{episode_id}?fields={self.LIVE_FIELDS}")
        except CredentialError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            status, payload, rest_error = None, {}, exc
        if status == 200:
            started, ended, ambiguous = self._bounds_strict(payload, episode_id)
        if ambiguous:
            return None, None
        if not (started and ended):
            g_start, g_end = self._graphql_bounds(episode_id)
            started = started or g_start
            ended = ended or g_end
        if rest_error is not None and not (started and ended):
            raise rest_error
        return started, ended
