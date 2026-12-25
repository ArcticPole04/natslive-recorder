"""V2 unified urllib3 API client for NATSLIVE GraphQL, REST, and public pages.

Replaces the split control-plane HTTP paths across `recorder/source.py` and
`desktop/source.py` while preserving all reliability, binding, and credential
single-flight contracts.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

import urllib3

from .auth import AuthManager, CredentialError, CredentialErrorKind
from .metadata import (
    EpisodeMeta,
    PublicPageMeta,
    episode_gid,
    extract_program_fields,
    extract_public_episode_html,
    merge_episode_meta,
    normalize_cameras,
    numeric_episode,
    parse_episode_ref,
    parse_iso_epoch,
)
from .retry import RetryError, RetryPolicy, request_json
from .util import build_logger, clean_iso_timestamp

__all__ = [
    "ApiConfig",
    "DEFAULT_GRAPHQL_URL",
    "DEFAULT_PUBLIC_BASE",
    "DEFAULT_REST_BASE",
    "JsonTransport",
    "LIVE_ESTIMATE_SECONDS",
    "MAX_JSON_BYTES",
    "PROGRAM_FALLBACK_TTL_S",
    "ProxyConfigError",
    "PublicHtmlTransport",
    "SourceClient",
    "StreamTarget",
    "Urllib3Transport",
    "build_api_headers",
]

DEFAULT_GRAPHQL_URL = "https://api.natslive.jp/api/graphql"
DEFAULT_REST_BASE = "https://api.natslive.jp/api/v2"
DEFAULT_PUBLIC_BASE = "https://natslive.jp"

LIVE_ESTIMATE_SECONDS = 3600
MAX_JSON_BYTES = 16 * 1024 * 1024
PROGRAM_FALLBACK_TTL_S = 600.0
_POSITIVE_ID_RE = re.compile(r"^[1-9][0-9]{0,14}$")
_OPERATION_NAME_RE = re.compile(r"^\s*(?:query|mutation|subscription)\s+([A-Za-z_][A-Za-z0-9_]*)")
_READ_CHUNK_BYTES = 16 * 1024
_SCHEMA_FIELD_ERROR_PATTERNS = (
    "cannot query field",
    "unknown field",
    "doesn't exist",
    "does not exist",
    "undefined field",
    "has no field",
    "no field",
    "not defined on type",
)
_DESC_STRIP_RE = re.compile(r"[\ud800-\udfff\u202a-\u202e\u2066-\u2069\u200e\u200f]")
_DESC_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

JsonTransport = Callable[
    [str, str, dict[str, str], bytes | None, float],
    tuple[int, dict, dict[str, str]],
]
PublicHtmlTransport = Callable[[str, float, int], tuple[int, str]]


class ProxyConfigError(ValueError):
    """Non-retryable proxy configuration error (e.g. unsupported scheme)."""


class _FatalAbort(BaseException):
    """Sentinel wrapper so `request_json` never retries auth or config aborts."""

    def __init__(self, error: BaseException) -> None:
        self.error = error


@dataclass(frozen=True)
class ApiConfig:
    graphql_url: str = DEFAULT_GRAPHQL_URL
    rest_base: str = DEFAULT_REST_BASE
    public_base: str = DEFAULT_PUBLIC_BASE
    app_version: str = "261104"
    os_version: str = "34"
    cdid: str = "android:p1-recorder"
    package: str = "com.cookpad.android.cookpad_tv"
    version_code: str = "1001006"
    device: str = "Pixel"
    carrier: str = ""
    extra: str = ""
    timeout_s: float = 15.0


@dataclass(frozen=True)
class StreamTarget:
    url: str
    mode: str  # "live" | "vod"
    episode_id: str
    camera: str
    title: str = ""
    started_at: str | None = None
    ended_at: str | None = None
    program_id: str = ""
    series: str = ""
    cast: str = ""


def build_api_headers(token: str | None, cfg: ApiConfig) -> dict[str, str]:
    """Build the Android client header contract expected by NATSLIVE APIs."""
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
        )
        .encode("ascii", "ignore")
        .decode("ascii"),
    }
    if token:
        headers["X-Authorization"] = f"Bearer {token}"
    return headers


def _validate_http_url(url: str, label: str = "endpoint") -> str:
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"Invalid {label} URL: empty")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ValueError(f"Invalid {label} URL: {exc}") from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Invalid {label} URL: {url!r}")
    return url


def _walk_dicts(obj: object):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from _walk_dicts(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_dicts(item)


def _find_streams(payload: dict | list) -> list[dict]:
    """Collect `{url, type, name}` entries from camelCase or snake_case payloads."""
    out: list[dict] = []
    for node in _walk_dicts(payload):
        url = node.get("streamingUrl") or node.get("streaming_url")
        if not isinstance(url, str) or not url.strip():
            continue
        raw_type = node.get("streamingType") or node.get("streaming_type") or node.get("name") or "unknown"
        out.append({
            "url": url.strip(),
            "type": str(raw_type),
            "name": str(node.get("name") or ""),
        })
    return out


def _normalize_camera(value: object) -> str:
    return str(value or "unknown").strip().casefold().replace("_", "-")


def _extract_camera_names(streams: list[dict]) -> list[str]:
    names: list[str] = []
    for stream in streams:
        cam = _normalize_camera(stream.get("type"))
        if cam and cam not in names:
            names.append(cam)
    return names


def _pick_stream(streams: list[dict], preferred: str = "main") -> dict | None:
    if not streams:
        return None
    target = _normalize_camera(preferred)
    candidates = {
        s["url"]: s
        for s in streams
        if _normalize_camera(s.get("type", "")) == target
    }
    if len(candidates) > 1:
        raise RuntimeError("AMBIGUOUS_STREAM_TARGET")
    if candidates:
        return next(iter(candidates.values()))
    if target == "main" and len(streams) == 1 and _normalize_camera(streams[0].get("type")) == "unknown":
        return streams[0]
    return None


def _gid_matches(node_id: object, canonical_gid: str) -> bool:
    return isinstance(node_id, str) and node_id in (canonical_gid, canonical_gid.rstrip("="))


def _classify_schema_field_error(payload: object) -> str | None:
    """Return 'program' or 'description' if GraphQL errors reject schema fields, else None."""
    if not isinstance(payload, dict):
        return None
    errors = payload.get("errors")
    if not isinstance(errors, list) or not errors:
        return None
    has_program_err = False
    has_desc_err = False
    for err in errors:
        msg = str(err.get("message") or "") if isinstance(err, dict) else str(err)
        low = msg.casefold()
        if any(pat in low for pat in _SCHEMA_FIELD_ERROR_PATTERNS):
            if "program" in low or "teacher" in low:
                has_program_err = True
            if "description" in low:
                has_desc_err = True
    if has_program_err:
        return "program"
    if has_desc_err:
        return "description"
    return None


def _is_program_field_error(payload: object) -> bool:
    return _classify_schema_field_error(payload) is not None


def _clean_description_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    sanitized = _DESC_STRIP_RE.sub("", value)
    sanitized = (
        sanitized.replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\u2028", "\n")
        .replace("\u2029", "\n")
    )
    lines = [_DESC_CTRL_RE.sub(" ", line).strip() for line in sanitized.split("\n")]
    cleaned = "\n".join(line for line in lines if line)
    return cleaned[:2000].rstrip()


def _extract_description(node: dict) -> str:
    cleaned = _clean_description_text(node.get("description"))
    if cleaned:
        return cleaned
    prog = node.get("program")
    if isinstance(prog, dict):
        return _clean_description_text(prog.get("description"))
    return ""


def _should_bypass_proxy(url: str) -> bool:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not host:
        return True
    port = parts.port or (443 if scheme == "https" else 80)
    if urllib.request.proxy_bypass(host) or urllib.request.proxy_bypass(f"{host}:{port}"):
        return True
    raw_no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if not raw_no_proxy:
        return False
    for item in raw_no_proxy.split(","):
        entry = item.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if ":" in entry:
            entry_host, entry_port_str = entry.rsplit(":", 1)
            entry_host = entry_host.strip("[]")
            if entry_port_str.isdigit() and int(entry_port_str) == port:
                if entry_host.startswith("."):
                    if host.endswith(entry_host) or host == entry_host[1:]:
                        return True
                elif host == entry_host or host.endswith(f".{entry_host}"):
                    return True
    return False


def _normalize_proxy_url(raw_proxy: str) -> tuple[str, dict[str, str] | None]:
    proxy = raw_proxy.strip()
    if "://" not in proxy:
        proxy = f"http://{proxy}"
    try:
        parts = urlsplit(proxy)
    except ValueError as exc:
        raise ProxyConfigError(f"INVALID_PROXY_URL: {exc}") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ProxyConfigError(f"UNSUPPORTED_PROXY_SCHEME: {scheme!r}")
    if not parts.hostname:
        raise ProxyConfigError("INVALID_PROXY_URL: missing host")
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port_part = f":{parts.port}" if parts.port is not None else ""
    sanitized = f"{scheme}://{host}{port_part}"
    proxy_headers: dict[str, str] | None = None
    if parts.username is not None or parts.password is not None:
        user = unquote(parts.username or "")
        pwd = unquote(parts.password or "")
        proxy_headers = urllib3.make_headers(proxy_basic_auth=f"{user}:{pwd}")
    return sanitized, proxy_headers


class Urllib3Transport:
    """Proxy-aware, thread-safe urllib3 transport with strict redirect and size controls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._direct: urllib3.PoolManager | None = None
        self._proxies: dict[tuple[str, str], urllib3.ProxyManager] = {}

    def __enter__(self) -> Urllib3Transport:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            direct = self._direct
            self._direct = None
            proxies = list(self._proxies.values())
            self._proxies.clear()
        if direct is not None:
            direct.clear()
        for manager in proxies:
            manager.clear()

    def _manager_for(self, url: str) -> urllib3.PoolManager | urllib3.ProxyManager:
        _validate_http_url(url)
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        raw_proxy = ""
        if not _should_bypass_proxy(url):
            proxies = urllib.request.getproxies()
            raw_proxy = proxies.get(scheme) or ""
        if raw_proxy:
            sanitized, proxy_headers = _normalize_proxy_url(raw_proxy)
            auth_key = proxy_headers.get("proxy-authorization", "") if proxy_headers else ""
            cache_key = (sanitized, auth_key)
            with self._lock:
                if self._closed:
                    raise RuntimeError("TRANSPORT_CLOSED")
                manager = self._proxies.get(cache_key)
                if manager is None:
                    if proxy_headers:
                        manager = urllib3.ProxyManager(sanitized, proxy_headers=proxy_headers)
                    else:
                        manager = urllib3.ProxyManager(sanitized)
                    self._proxies[cache_key] = manager
                return manager
        with self._lock:
            if self._closed:
                raise RuntimeError("TRANSPORT_CLOSED")
            if self._direct is None:
                self._direct = urllib3.PoolManager()
            return self._direct

    def request_json(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, dict, dict[str, str]]:
        _validate_http_url(url)
        manager = self._manager_for(url)
        resp = manager.request(
            method.upper(),
            url,
            body=body,
            headers=headers,
            retries=False,
            redirect=False,
            preload_content=False,
            timeout=timeout,
        )
        close_conn = False
        try:
            chunks: list[bytes] = []
            total = 0
            remaining = MAX_JSON_BYTES
            while remaining > 0:
                chunk = resp.read(min(_READ_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                if len(chunk) > remaining:
                    close_conn = True
                    raise ValueError("RESPONSE_TOO_LARGE")
                chunks.append(chunk)
                total += len(chunk)
                remaining = MAX_JSON_BYTES - total
            if remaining == 0:
                extra = resp.read(1)
                if extra:
                    close_conn = True
                    raise ValueError("RESPONSE_TOO_LARGE")
            raw = b"".join(chunks)
            payload: dict = {}
            if raw:
                try:
                    decoded = json.loads(raw.decode("utf-8"))
                    if isinstance(decoded, dict):
                        payload = decoded
                except (UnicodeDecodeError, ValueError):
                    payload = {}
            return int(resp.status), payload, dict(resp.headers)
        except BaseException:
            close_conn = True
            raise
        finally:
            if close_conn:
                resp.close()
            else:
                resp.release_conn()

    def fetch_public_html(
        self,
        url: str,
        timeout: float = 8.0,
        max_bytes: int = 1024 * 1024,
    ) -> tuple[int, str]:
        _validate_http_url(url, label="public page")
        manager = self._manager_for(url)
        resp = manager.request(
            "GET",
            url,
            headers={},
            retries=False,
            redirect=False,
            preload_content=False,
            timeout=timeout,
        )
        truncated = False
        try:
            chunks: list[bytes] = []
            total = 0
            limit = max(0, int(max_bytes))
            remaining = limit
            while remaining > 0:
                chunk = resp.read(min(_READ_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                if len(chunk) > remaining:
                    chunk = chunk[:remaining]
                    truncated = True
                chunks.append(chunk)
                total += len(chunk)
                remaining = limit - total
            if not truncated and remaining == 0:
                extra = resp.read(1)
                if extra:
                    truncated = True
            html = b"".join(chunks).decode("utf-8", errors="replace")
            return int(resp.status), html
        except BaseException:
            truncated = True
            raise
        finally:
            if truncated:
                resp.close()
            else:
                resp.release_conn()


class SourceClient:
    """Unified V2 API client for schedule, lookup, public enrichment, and stream resolution."""

    LIVE_REST_FIELDS = "episode[__default__,live_streamings[__default__,variants]]"
    PROGRAM_FALLBACK_TTL_S = PROGRAM_FALLBACK_TTL_S

    # =========================================================================
    # Official client query strings (extracted from NATSLIVE v26.12.5 APK)
    # CRITICAL: Server uses strict query allowlist since 2026-12-25.
    # Queries must match EXACTLY (character-for-character) to be accepted.
    # Do NOT modify these strings without re-extracting from latest APK.
    # =========================================================================

    # Official TopPage query - returns schedule data (fixed query, not parameterized)
    # Note: first: values are fixed (4, 2, 4, 4 as in official client)
    # We extract relevant fields client-side rather than customizing the query.
    TOPPAGE_QUERY = (
        "query TopPage { viewer { __typename ...userFields } cart { __typename ... on SpecialShopOrder { __typename ...specialShopOrderFields } } shopCart { __typename ...shopCartFields } banners(placement: TOP) { __typename ...bannerFields } categories(orderBy: { orderDirection: ASC categoryOrderField: SORT_NO } ) { edges { node { __typename ...categoryFields } } } onAirEpisodes: episodes(liveStatus: ON_AIR, orderBy: { orderDirection: DESC episodeOrderField: STARTED_AT } , first: 4) { edges { node { __typename ...episodeFields teachers { __typename ...teacherFields } program { __typename ...programFields } liveStreamings { __typename ...liveStreamingFields previewStreamingUrl } } } } scheduledEpisodes: episodes(liveStatus: SCHEDULED, orderBy: { orderDirection: ASC episodeOrderField: STARTS_AT } , first: 2) { edges { node { __typename ...episodeFields guests: episodeGuests { __typename ...episodeGuestFields } teachers { __typename ...teacherFields } program { __typename ...programFields } } } } convertingArchiveEpisodes: episodes(archiveKind: CONVERTING, liveStatus: ENDED, orderBy: { orderDirection: DESC episodeOrderField: STARTED_AT } , first: 4) { edges { node { __typename ...episodeFields teachers { __typename ...teacherFields } program { __typename ...programFields } } } } freeArchiveEpisodes: episodes(archiveKind: FREE, liveStatus: ENDED, orderBy: { orderDirection: DESC episodeOrderField: STARTED_AT } , first: 4) { edges { node { __typename ...episodeFields teachers { __typename ...teacherFields } program { __typename ...programFields } liveStreamings { __typename ...liveStreamingFields } } } } liveCafeLotteries(lotteryKind: NORMAL, lotteryStatus: OPEN, orderBy: { orderDirection: DESC liveCafeLotteryOrderField: STARTS_AT } ) { edges { node { id lotteryUniqueId url viewerHasEntry startsAt endsAt episode { __typename ...episodeFields teachers { __typename ...teacherFields } program { __typename ...programFields } } liveCafeEvent { __typename ...liveCafeEventFields } } } } closedLiveCafeLotteries: liveCafeLotteries(lotteryKind: NORMAL, lotteryStatus: CLOSED, orderBy: { orderDirection: DESC liveCafeLotteryOrderField: STARTS_AT } , first: 15) { edges { node { id lotteryUniqueId url viewerHasEntry startsAt endsAt episode { __typename ...episodeFields teachers { __typename ...teacherFields } program { __typename ...programFields } } liveCafeEvent { __typename ...liveCafeEventFields } } } } }  fragment userFields on User { id name iconImageUrl(geometry: {  } , format: JPG) gold platinum identityProviders firebaseUid useFirebaseAuthentication messageToken }  fragment specialShopOrderFields on SpecialShopOrder { id totalPrice totalQuantity subtotalPrice postage }  fragment shopCartFields on ShopCart { cartUrl totalPrice totalQuantity subtotalPrice postage }  fragment bannerFields on Banner { id urlForIos urlForAndroid publishAt expireAt placement requireLoginSession imageUrl(geometry: { width: 800 } , format: JPG) }  fragment categoryFields on Category { id name sortNo }  fragment episodeFields on Episode { id part title description coverImageUrl(geometry: {  } , format: JPG) digestAnimationUrl liveStatus startsAt endsAt startedAt endedAt promotionalText isCancelled isSpecialLive orientation hasArchive viewerHasSubscribed requiresGoldSubscription }  fragment teacherFields on Teacher { id name introduction iconImageUrl(geometry: {  } , format: JPG) }  fragment programFields on Program { id title description coverImageUrl(geometry: { width: 1280 } , format: JPG) }  fragment liveStreamingFields on LiveStreaming { id streamingType streamingUrl }  fragment episodeGuestFields on EpisodeGuest { id name }  fragment liveCafeEventFields on LiveCafeEvent { name enableDepositPayment }"
    )

    # Official ArchiveDetail query - returns archive streaming URLs
    ARCHIVE_DETAIL_QUERY = (
        "query ArchiveDetail($episodeId: ID!) { viewer { __typename ...userFields } node(id: $episodeId) { __typename ... on Episode { __typename ...episodeFields hasArchive hasSpecialTime hasStudioView hasSpecialVideo hasPlatinumVideo hasRecipeCardProduct isGmStampEnabled socialShareText canClip viewerCanClip archiveStartOffset archiveCommentsUrl archiveStreamings { __typename ...archiveStreamingFields maxWidth maxHeight variantStreams { __typename ...variantStreamFields } } recipes { __typename ...recipeFields imageUrl(geometry: { width: 1280 } , format: JPG) serving tips ingredients { __typename ...ingredientFields } steps { __typename ...stepFields } specialShopProducts { __typename ...specialShopProductFields } } specialVideos { __typename ...specialVideoFields maxWidth maxHeight variantStreams { __typename ...variantStreamFields } } } } }  fragment userFields on User { id name iconImageUrl(geometry: {  } , format: JPG) gold platinum identityProviders firebaseUid useFirebaseAuthentication messageToken }  fragment episodeFields on Episode { id part title description coverImageUrl(geometry: {  } , format: JPG) digestAnimationUrl liveStatus startsAt endsAt startedAt endedAt promotionalText isCancelled isSpecialLive orientation hasArchive viewerHasSubscribed requiresGoldSubscription }  fragment archiveStreamingFields on ArchiveStreaming { id streamingType streamingUrl }  fragment variantStreamFields on VariantStream { name bandwidth }  fragment recipeFields on Recipe { id name description }  fragment ingredientFields on Ingredient { id name position quantity }  fragment stepFields on Step { id position text }  fragment baseSpecialShopProductFields on SpecialShopProduct { id name summary description postage price publicationStatus gmBenefits gmBenefitsDescription storageType shipping warning }  fragment specialShopProductFields on SpecialShopProduct { __typename ...baseSpecialShopProductFields images { id imageUrl(geometry: {  } , format: JPG) } openedAt closedAt }  fragment specialVideoFields on SpecialVideo { id streamingUrl thumbnailUrl publishesAt }"
    )

    # Official EpisodeDetail query - returns episode info with live/archive streams
    EPISODE_DETAIL_QUERY = (
        "query EpisodeDetail($episodeId: ID!) { viewer { __typename ...userFields } node(id: $episodeId) { __typename ... on Episode { __typename ...episodeFields socialShareText hasArchive hasSpecialTime hasStudioView hasSpecialVideo hasPlatinumVideo hasSpecialShopProduct isGmStampEnabled viewerHasSubscribed socialShareText guests: episodeGuests { __typename ...episodeGuestFields } teachers { __typename ...teacherFields } program { __typename ...programFields episodes(orderBy: { orderDirection: DESC episodeOrderField: STARTED_AT } , liveStatus: ENDED, first: 2) { edges { node { __typename ...episodeFields guests: episodeGuests { __typename ...episodeGuestFields } } } pageInfo { endCursor hasNextPage } } } liveStreamings { __typename ...liveStreamingFields } archiveStreamings { __typename ...archiveStreamingFields } recipes { __typename ...recipeFields imageUrl(geometry: { width: 1280 } , format: JPG) serving tips ingredients { __typename ...ingredientFields } steps { __typename ...stepFields } specialShopProducts { __typename ...specialShopProductFields } } specialVideos { __typename ...specialVideoFields } } } }  fragment userFields on User { id name iconImageUrl(geometry: {  } , format: JPG) gold platinum identityProviders firebaseUid useFirebaseAuthentication messageToken }  fragment episodeFields on Episode { id part title description coverImageUrl(geometry: {  } , format: JPG) digestAnimationUrl liveStatus startsAt endsAt startedAt endedAt promotionalText isCancelled isSpecialLive orientation hasArchive viewerHasSubscribed requiresGoldSubscription }  fragment episodeGuestFields on EpisodeGuest { id name }  fragment teacherFields on Teacher { id name introduction iconImageUrl(geometry: {  } , format: JPG) }  fragment programFields on Program { id title description coverImageUrl(geometry: { width: 1280 } , format: JPG) }  fragment liveStreamingFields on LiveStreaming { id streamingType streamingUrl }  fragment archiveStreamingFields on ArchiveStreaming { id streamingType streamingUrl }  fragment recipeFields on Recipe { id name description }  fragment ingredientFields on Ingredient { id name position quantity }  fragment stepFields on Step { id position text }  fragment baseSpecialShopProductFields on SpecialShopProduct { id name summary description postage price publicationStatus gmBenefits gmBenefitsDescription storageType shipping warning }  fragment specialShopProductFields on SpecialShopProduct { __typename ...baseSpecialShopProductFields images { id imageUrl(geometry: {  } , format: JPG) } openedAt closedAt }  fragment specialVideoFields on SpecialVideo { id streamingUrl thumbnailUrl publishesAt }"
    )

    # ----- LEGACY ALIASES (for backward compatibility) -----
    # These point to the fixed queries above. The old parameterized templates
    # no longer work with the server's strict allowlist.
    RICH_SCHEDULE_QUERY_TEMPLATE = TOPPAGE_QUERY  # ignore .format() params
    NO_DESC_SCHEDULE_QUERY_TEMPLATE = TOPPAGE_QUERY
    BASIC_SCHEDULE_QUERY_TEMPLATE = TOPPAGE_QUERY
    RICH_EPISODE_LOOKUP_QUERY = EPISODE_DETAIL_QUERY
    # Legacy aliases - all use official EpisodeDetail query
    NO_DESC_EPISODE_LOOKUP_QUERY = EPISODE_DETAIL_QUERY
    BASIC_EPISODE_LOOKUP_QUERY = EPISODE_DETAIL_QUERY
    EPISODE_STATE_QUERY = EPISODE_DETAIL_QUERY
    ARCHIVE_DETAIL = ARCHIVE_DETAIL_QUERY
    EPISODE_DETAIL = EPISODE_DETAIL_QUERY
    EPISODE_BOUNDS = EPISODE_DETAIL_QUERY

    def __init__(
        self,
        cfg: ApiConfig | None = None,
        tokens: AuthManager | Any | None = None,
        *,
        json_transport: JsonTransport | None = None,
        public_html_transport: PublicHtmlTransport | None = None,
        retry_policy: RetryPolicy | None = None,
        logger=None,
    ) -> None:
        self.cfg = cfg or ApiConfig()
        self.tokens = tokens
        self._default_transport: Urllib3Transport | None = None
        if json_transport is None or public_html_transport is None:
            self._default_transport = Urllib3Transport()
        self._json_transport: JsonTransport = (
            json_transport if json_transport is not None else self._default_transport.request_json  # type: ignore[union-attr]
        )
        self._public_html_transport: PublicHtmlTransport = (
            public_html_transport
            if public_html_transport is not None
            else self._default_transport.fetch_public_html  # type: ignore[union-attr]
        )
        self.retry_policy = retry_policy or RetryPolicy(
            max_attempts=6,
            base_s=2.0,
            factor=2.0,
            cap_s=16.0,
        )
        self.log = logger or build_logger("recorder.api")
        self._desc_fallback_until = 0.0
        self._program_fallback_until = 0.0

    def __enter__(self) -> SourceClient:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def close(self) -> None:
        if self._default_transport is not None:
            self._default_transport.close()
            self._default_transport = None

    def _token(self) -> str | None:
        return self.tokens.get_valid_id_token() if self.tokens is not None else None

    def _refresh_once(self, stale_token: str | None) -> str:
        if self.tokens is None:
            raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, "401 without token manager")
        return self.tokens.force_refresh(stale_token=stale_token)

    def _request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None = None,
        *,
        return_400_payload: bool = False,
    ) -> tuple[int, dict]:
        last_400: list[dict] = []

        def guarded(u: str, h: dict[str, str], b: bytes) -> tuple[int, dict, dict[str, str]]:
            try:
                status, payload, resp_headers = self._json_transport(
                    method, u, h, b if method == "POST" else None, self.cfg.timeout_s
                )
            except (CredentialError, ProxyConfigError) as exc:
                raise _FatalAbort(exc) from None
            if return_400_payload and status == 400:
                last_400.clear()
                last_400.append(payload if isinstance(payload, dict) else {})
            return status, payload, resp_headers

        try:
            result, _, _ = request_json(
                guarded,
                url,
                headers,
                body or b"",
                policy=self.retry_policy,
                logger=self.log,
            )
            return result.status, result.payload
        except _FatalAbort as abort:
            raise abort.error from None
        except RetryError as exc:
            if isinstance(exc.__cause__, (CredentialError, ProxyConfigError)):
                raise exc.__cause__ from None
            if exc.kind == "AUTH_EXPIRED" or exc.last_status == 401:
                return 401, {}
            if return_400_payload and exc.last_status == 400 and last_400:
                return 400, last_400[-1]
            raise

    def _graphql(
        self,
        query: str,
        variables: dict | None = None,
        *,
        return_400_payload: bool = False,
        operation_name: str | None = None,
    ) -> tuple[int, dict]:
        url = _validate_http_url(self.cfg.graphql_url, label="GraphQL endpoint")
        token = self._token()
        op_name = operation_name
        if not op_name:
            match = _OPERATION_NAME_RE.match(query)
            if match:
                op_name = match.group(1)
        payload_dict: dict[str, Any] = {"query": query, "variables": variables or {}}
        if op_name:
            payload_dict["operationName"] = op_name
        body = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
        status, payload = self._request(
            "POST",
            url,
            build_api_headers(token, self.cfg),
            body,
            return_400_payload=return_400_payload,
        )
        if status == 401 and self.tokens is not None:
            token = self._refresh_once(token)
            status, payload = self._request(
                "POST",
                url,
                build_api_headers(token, self.cfg),
                body,
                return_400_payload=return_400_payload,
            )
            if status == 401:
                raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, "401 after refresh")
        # Enhanced error observability for 400 responses (operation not allowed, etc.)
        if status == 400:
            self._log_graphql_400(payload, op_name, query)
        return status, payload

    def _log_graphql_400(self, payload: dict, op_name: str | None, query: str) -> None:
        """Log detailed diagnostic information for GraphQL 400 errors.

        This helps diagnose "Operation is not allowed" errors that occur when
        the server rejects queries not matching its allowlist.
        """
        errors = payload.get("errors", [])
        # Compute a short hash of the query for correlation (without exposing full query)
        query_hash = hashlib.sha256(query.encode()).hexdigest()[:16]
        for err in errors:
            if isinstance(err, dict):
                msg = err.get("message", "")
                # Detect "Operation is not allowed" specifically
                if "not allowed" in msg.lower() or "operation" in msg.lower():
                    self.log.error(
                        "GraphQL 400 (operation rejected): message=%r, "
                        "operationName=%s, query_hash=%s, "
                        "hint='Query structure may not match server allowlist'",
                        msg[:200],
                        op_name or "(none)",
                        query_hash,
                    )
                else:
                    self.log.warning(
                        "GraphQL 400: message=%r, operationName=%s, query_hash=%s",
                        msg[:200],
                        op_name or "(none)",
                        query_hash,
                    )

    def _rest_get(self, path: str) -> tuple[int, dict]:
        base = _validate_http_url(self.cfg.rest_base, label="REST endpoint").rstrip("/")
        url = _validate_http_url(f"{base}/{path.lstrip('/')}", label="REST request")
        token = self._token()
        headers = build_api_headers(token, self.cfg)
        headers.pop("Content-Type", None)
        status, payload = self._request("GET", url, headers)
        if status == 401 and self.tokens is not None:
            token = self._refresh_once(token)
            headers = build_api_headers(token, self.cfg)
            headers.pop("Content-Type", None)
            status, payload = self._request("GET", url, headers)
            if status == 401:
                raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, "401 after refresh")
        return status, payload

    def _graphql_with_program_fallback(
        self,
        rich_query: str,
        basic_query: str,
        variables: dict | None = None,
        *,
        no_desc_query: str | None = None,
        remember_fallback: bool = False,
    ) -> tuple[int, dict]:
        now = time.monotonic()
        skip_program = remember_fallback and now < self._program_fallback_until
        if skip_program:
            return self._graphql(basic_query, variables)

        skip_desc = remember_fallback and now < self._desc_fallback_until
        if not skip_desc:
            status, payload = self._graphql(rich_query, variables, return_400_payload=True)
            err_tier = _classify_schema_field_error(payload) if status in (200, 400) else None
            if err_tier == "program":
                if remember_fallback:
                    self._program_fallback_until = now + self.PROGRAM_FALLBACK_TTL_S
                self.log.warning(
                    "GraphQL program fields rejected (HTTP %d); falling back to basic query",
                    status,
                )
                return self._graphql(basic_query, variables)
            if err_tier == "description" and no_desc_query:
                if remember_fallback:
                    self._desc_fallback_until = now + self.PROGRAM_FALLBACK_TTL_S
                self.log.warning(
                    "GraphQL description field rejected (HTTP %d); falling back to program-only query",
                    status,
                )
            elif err_tier == "description":
                if remember_fallback:
                    self._program_fallback_until = now + self.PROGRAM_FALLBACK_TTL_S
                return self._graphql(basic_query, variables)
            else:
                if status == 400:
                    raise RetryError("NOT_RETRYABLE", 1, 400, "HTTP 400")
                return status, payload

        if no_desc_query:
            status, payload = self._graphql(no_desc_query, variables, return_400_payload=True)
            if status in (200, 400) and _classify_schema_field_error(payload) == "program":
                if remember_fallback:
                    self._program_fallback_until = now + self.PROGRAM_FALLBACK_TTL_S
                self.log.warning(
                    "GraphQL program fields rejected (HTTP %d); falling back to basic query",
                    status,
                )
                return self._graphql(basic_query, variables)
            if status == 400:
                raise RetryError("NOT_RETRYABLE", 1, 400, "HTTP 400")
            return status, payload

        return self._graphql(basic_query, variables)

    def fetch_schedule(
        self,
        on_air_limit: int = 30,
        scheduled_limit: int = 50,
        ended_limit: int = 40,
    ) -> tuple[list[EpisodeMeta], dict]:
        """Fetch ENDED, SCHEDULED, and ON_AIR episodes with automatic field degradation.

        Note: Since 2026-12-25, the server uses strict query allowlisting.
        The limit parameters are ignored; we use the fixed official TopPage query
        which returns: 4 on-air, 2 scheduled, 4 converting, 4 free archive episodes.
        Results are filtered client-side if needed.
        """
        # Server requires exact query match - use fixed official queries
        # (limit parameters ignored - official query has fixed limits)
        _ = on_air_limit, scheduled_limit, ended_limit  # Silence unused warnings
        rich_query = self.TOPPAGE_QUERY
        no_desc_query = self.TOPPAGE_QUERY
        basic_query = self.TOPPAGE_QUERY
        status, payload = self._graphql_with_program_fallback(
            rich_query,
            basic_query,
            no_desc_query=no_desc_query,
            remember_fallback=True,
        )
        if status != 200 or not isinstance(payload, dict) or payload.get("errors"):
            raise RuntimeError("SCHEDULE_QUERY_FAILED")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("SCHEDULE_DATA_INVALID")

        by_eid: dict[str, EpisodeMeta] = {}
        # Official TopPage query returns different field names than old format:
        # - onAirEpisodes: live broadcasts (is_live=True)
        # - scheduledEpisodes: upcoming (is_live=False)
        # - convertingArchiveEpisodes: recently ended, archive processing
        # - freeArchiveEpisodes: ended with available archive
        # We merge converting+free as "ended" for backward compatibility
        counts = {"onAirEpisodes": 0, "scheduledEpisodes": 0, "endedEpisodes": 0}

        # Define field mappings: (field_name, is_live, counts_as)
        # Order matters: onAirEpisodes first so live status takes precedence
        # over any duplicate entries in archive lists
        field_mappings = [
            ("onAirEpisodes", True, "onAirEpisodes"),
            ("scheduledEpisodes", False, "scheduledEpisodes"),
            ("convertingArchiveEpisodes", False, "endedEpisodes"),
            ("freeArchiveEpisodes", False, "endedEpisodes"),
            ("endedEpisodes", False, "endedEpisodes"),  # Legacy fallback
        ]

        for field_name, is_live, count_key in field_mappings:
            page = data.get(field_name)
            if page is None:
                continue
            edges = page.get("edges") if isinstance(page, dict) else None
            if not isinstance(edges, list):
                # Skip missing fields gracefully (official query may not have all)
                continue
            counts[count_key] += len(edges)
            for edge in edges:
                node = edge.get("node") if isinstance(edge, dict) else None
                if not isinstance(node, dict) or not node.get("id"):
                    continue  # Skip invalid nodes
                raw_gid = str(node["id"])
                eid = str(numeric_episode(raw_gid))
                if eid in by_eid:
                    continue  # Avoid duplicates
                gid = episode_gid(eid)
                start_ts = parse_iso_epoch(node.get("startedAt"))
                if start_ts is None:
                    start_ts = parse_iso_epoch(node.get("startsAt"))
                if start_ts is None:
                    continue  # Skip episodes without valid timestamps
                end_ts = parse_iso_epoch(node.get("endedAt"))
                if end_ts is None:
                    end_ts = start_ts + LIVE_ESTIMATE_SECONDS
                program_id, series, cast = extract_program_fields(node)
                description = _extract_description(node)
                archive_cams = normalize_cameras(node.get("archiveStreamings"))
                # Use hasArchive field from official query if available
                has_archive = node.get("hasArchive", bool(archive_cams))
                if count_key == "endedEpisodes":
                    cameras = archive_cams
                else:
                    cameras = normalize_cameras(node.get("liveStreamings"))
                title = str(node.get("title") or "标题待公布")[:250]
                by_eid[eid] = EpisodeMeta(
                    eid=eid,
                    gid=gid,
                    title=title,
                    program_id=program_id,
                    series=series,
                    cast=cast,
                    description=description,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    is_live=is_live,
                    cameras=cameras,
                    has_archive=has_archive,
                )

        # Note: Since 2026-12-25, server uses fixed query limits (4, 2, 4, 4).
        # The truncated flags compare against user-requested limits for backward
        # compatibility, but actual truncation depends on fixed server limits.
        # Official limits: 4 on-air, 2 scheduled, 4 converting + 4 free = 8 ended
        meta = {
            "on_air_count": counts["onAirEpisodes"],
            "scheduled_count": counts["scheduledEpisodes"],
            "ended_count": counts["endedEpisodes"],
            "on_air_truncated": counts["onAirEpisodes"] >= min(int(on_air_limit), 4),
            "scheduled_truncated": counts["scheduledEpisodes"] >= min(int(scheduled_limit), 2),
            "ended_truncated": counts["endedEpisodes"] >= min(int(ended_limit), 8),
        }
        return list(by_eid.values()), meta

    def fetch_public_metadata(self, eid: str | int) -> PublicPageMeta:
        """Fetch and parse a NATSLIVE public episode page without credential headers."""
        if isinstance(eid, bool):
            raise ValueError("episode id must not be a boolean")
        eid_str = str(eid).strip()
        if not _POSITIVE_ID_RE.fullmatch(eid_str):
            raise ValueError(f"invalid episode id: {eid!r}")
        base = _validate_http_url(self.cfg.public_base, label="public base").rstrip("/")
        url = f"{base}/episodes/{eid_str}"
        status, html = self._public_html_transport(url, 8.0, 1024 * 1024)
        if status != 200:
            raise RuntimeError(f"PUBLIC_PAGE_HTTP_{status}")
        return extract_public_episode_html(html, expected_eid=eid_str)

    def lookup_episode(self, raw_ref: str, *, enrich_public: bool = False) -> dict:
        """Look up a single episode by ID, URL, or GID with optional public page enrichment."""
        eid, gid = parse_episode_ref(raw_ref)
        status, payload = self._graphql_with_program_fallback(
            self.RICH_EPISODE_LOOKUP_QUERY,
            self.BASIC_EPISODE_LOOKUP_QUERY,
            {"episodeId": gid},
            no_desc_query=self.NO_DESC_EPISODE_LOOKUP_QUERY,
        )
        if status != 200 or not isinstance(payload, dict) or payload.get("errors"):
            raise RuntimeError("UNBOUND_EPISODE")
        data = payload.get("data")
        node = data.get("node") if isinstance(data, dict) else None
        if not isinstance(node, dict) or not _gid_matches(node.get("id"), gid):
            raise RuntimeError("UNBOUND_EPISODE")

        live_cameras = list(normalize_cameras(node.get("liveStreamings")))
        archive_cameras = list(normalize_cameras(node.get("archiveStreamings")))
        now_ts = int(time.time())
        ended_ts = parse_iso_epoch(node.get("endedAt"))
        is_ended = ended_ts is not None and ended_ts <= now_ts
        has_live = bool(live_cameras) and not is_ended
        has_archive = bool(archive_cameras)
        episode_cameras = tuple(live_cameras if has_live else archive_cameras)

        started_ts = parse_iso_epoch(node.get("startedAt"))
        if started_ts is None:
            started_ts = parse_iso_epoch(node.get("startsAt"))
        if started_ts is not None:
            start_ts = started_ts
            end_ts = ended_ts if ended_ts is not None else start_ts + LIVE_ESTIMATE_SECONDS
        elif ended_ts is not None:
            end_ts = ended_ts
            start_ts = max(86_400, end_ts - LIVE_ESTIMATE_SECONDS)
        else:
            start_ts = now_ts
            end_ts = now_ts + LIVE_ESTIMATE_SECONDS

        program_id, series, cast = extract_program_fields(node)
        description = _extract_description(node)
        episode = EpisodeMeta(
            eid=eid,
            gid=gid,
            title=str(node.get("title") or "标题待公布")[:250],
            program_id=program_id,
            series=series,
            cast=cast,
            description=description,
            start_ts=start_ts,
            end_ts=end_ts,
            is_live=has_live,
            cameras=episode_cameras,
            has_archive=has_archive,
        )

        if enrich_public and not (episode.series and episode.program_id and episode.cast):
            try:
                public_meta = self.fetch_public_metadata(eid)
                episode = merge_episode_meta(episode, public_meta)
            except Exception as exc:
                self.log.warning("public metadata enrichment failed for eid=%s: %s", eid, exc)

        return {
            "episode": episode,
            "has_live": has_live,
            "has_archive": has_archive,
            "live_cameras": live_cameras,
            "archive_cameras": archive_cameras,
        }

    def probe_episode_live(self, gid: str) -> str | None:
        """Read-only probe returning 'live', 'not_live', or None on query/network error."""
        if not gid:
            return None
        try:
            status, payload = self._graphql(self.EPISODE_STATE_QUERY, {"episodeId": gid})
            if status != 200 or not isinstance(payload, dict) or payload.get("errors"):
                return None
            data = payload.get("data")
            node = data.get("node") if isinstance(data, dict) else None
            if not isinstance(node, dict):
                return "not_live"
            streams = node.get("liveStreamings")
            if isinstance(streams, list) and any(
                isinstance(s, dict) and isinstance(s.get("streamingUrl"), str) and s["streamingUrl"].strip()
                for s in streams
            ):
                return "live"
            return "not_live"
        except (CredentialError, ProxyConfigError):
            raise
        except Exception:
            return None

    @staticmethod
    def _find_live_owners(payload: object, eid: str) -> list[dict]:
        return [
            node
            for node in _walk_dicts(payload)
            if str(node.get("id")) == eid and ("live_streamings" in node or "liveStreamings" in node)
        ]

    @staticmethod
    def _find_any_live_nodes(payload: object) -> list[dict]:
        return [
            node
            for node in _walk_dicts(payload)
            if "id" in node and ("live_streamings" in node or "liveStreamings" in node)
        ]

    @classmethod
    def _bounds_strict(cls, payload: object, eid: str) -> tuple[str | None, str | None, bool]:
        owners = cls._find_live_owners(payload, eid)
        if len(owners) > 1:
            return None, None, True
        if len(owners) != 1:
            return None, None, False
        node = owners[0]
        return (
            clean_iso_timestamp(node.get("started_at") or node.get("startedAt")),
            clean_iso_timestamp(node.get("ended_at") or node.get("endedAt")),
            False,
        )

    def _graphql_bounds(self, eid: str) -> tuple[str | None, str | None]:
        gid = episode_gid(eid)
        status, payload = self._graphql(self.EPISODE_BOUNDS, {"episodeId": gid})
        if status != 200 or not isinstance(payload, dict) or payload.get("errors"):
            raise RuntimeError("BOUNDS_QUERY_FAILED")
        data = payload.get("data")
        node = data.get("node") if isinstance(data, dict) else None
        if not isinstance(node, dict) or not _gid_matches(node.get("id"), gid):
            return None, None
        return (
            clean_iso_timestamp(node.get("startedAt") or node.get("started_at")),
            clean_iso_timestamp(node.get("endedAt") or node.get("ended_at")),
        )

    def live_bounds(self, episode_id: int | str) -> tuple[str | None, str | None]:
        """Return authoritative (started_at, ended_at) merging REST and GraphQL bounds."""
        eid = str(numeric_episode(episode_id))
        started: str | None = None
        ended: str | None = None
        ambiguous = False
        rest_error: Exception | None = None
        status: int | None = None
        payload: dict = {}
        try:
            status, payload = self._rest_get(f"/live_episodes/{eid}?fields={self.LIVE_REST_FIELDS}")
        except (CredentialError, ProxyConfigError):
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            status, payload, rest_error = None, {}, exc
        if status == 200:
            started, ended, ambiguous = self._bounds_strict(payload, eid)
        if ambiguous:
            return None, None
        if not (started and ended):
            g_start, g_end = self._graphql_bounds(eid)
            started = started or g_start
            ended = ended or g_end
        if rest_error is not None and not (started and ended):
            raise rest_error
        return started, ended

    def list_live_cameras(self, episode_id: int | str) -> list[str]:
        eid = str(numeric_episode(episode_id))
        gid = episode_gid(eid)
        rest_status: int | None = None
        rest_payload: dict = {}
        try:
            rest_status, rest_payload = self._rest_get(f"/live_episodes/{eid}?fields={self.LIVE_REST_FIELDS}")
        except (CredentialError, ProxyConfigError):
            raise
        except (OSError, ValueError, RuntimeError):
            rest_status, rest_payload = None, {}

        if rest_status == 200 and isinstance(rest_payload, dict):
            owners = self._find_live_owners(rest_payload, eid)
            if len(owners) > 1:
                raise RuntimeError("UNBOUND_EPISODE")
            if len(owners) == 0:
                if self._find_any_live_nodes(rest_payload):
                    raise RuntimeError("UNBOUND_EPISODE")
            else:
                node = owners[0]
                raw_streams = node.get("live_streamings", node.get("liveStreamings"))
                streams = _find_streams(raw_streams if raw_streams is not None else [])
                if streams:
                    return _extract_camera_names(streams)

        status, payload = self._graphql(self.EPISODE_DETAIL, {"episodeId": gid})
        if status != 200:
            raise RuntimeError(f"EpisodeDetail HTTP {status}")
        data = payload.get("data") if isinstance(payload, dict) else None
        node = data.get("node") if isinstance(data, dict) else None
        if not isinstance(payload, dict) or payload.get("errors") or not isinstance(node, dict):
            raise RuntimeError("UNBOUND_EPISODE")
        if not _gid_matches(node.get("id"), gid):
            raise RuntimeError("UNBOUND_EPISODE")
        raw_streams = node.get("liveStreamings")
        streams = _find_streams(raw_streams if raw_streams is not None else [])
        return _extract_camera_names(streams)

    def list_archive_cameras(self, episode_ref: int | str) -> list[str]:
        eid = str(numeric_episode(episode_ref))
        gid = episode_gid(eid)
        status, payload = self._graphql(self.ARCHIVE_DETAIL, {"episodeId": gid})
        if status != 200:
            raise RuntimeError(f"ArchiveDetail HTTP {status}")
        data = payload.get("data") if isinstance(payload, dict) else None
        node = data.get("node") if isinstance(data, dict) else None
        if not isinstance(payload, dict) or payload.get("errors") or not isinstance(node, dict):
            raise RuntimeError("UNBOUND_EPISODE")
        if not _gid_matches(node.get("id"), gid):
            raise RuntimeError("UNBOUND_EPISODE")
        raw_streams = node.get("archiveStreamings")
        if raw_streams is None or (isinstance(raw_streams, list) and len(raw_streams) == 0):
            return []
        streams = _find_streams(raw_streams)
        if not streams:
            raise RuntimeError("STREAM_TARGET_NOT_FOUND")
        return _extract_camera_names(streams)

    def resolve_live(self, episode_id: int | str, camera: str = "main") -> StreamTarget:
        """Resolve a live stream URL from REST `/live_episodes/{eid}` with GraphQL fallback."""
        eid = str(numeric_episode(episode_id))
        gid = episode_gid(eid)
        preferred = _normalize_camera(camera)
        rest_started: str | None = None
        rest_ended: str | None = None
        rest_program_id = ""
        rest_series = ""
        rest_cast = ""
        rest_title = ""

        rest_status: int | None = None
        rest_payload: dict = {}
        try:
            rest_status, rest_payload = self._rest_get(f"/live_episodes/{eid}?fields={self.LIVE_REST_FIELDS}")
        except (CredentialError, ProxyConfigError):
            raise
        except (OSError, ValueError, RuntimeError):
            rest_status, rest_payload = None, {}

        if rest_status == 200 and isinstance(rest_payload, dict):
            owners = self._find_live_owners(rest_payload, eid)
            if len(owners) > 1:
                raise RuntimeError("UNBOUND_EPISODE")
            if len(owners) == 0:
                if self._find_any_live_nodes(rest_payload):
                    raise RuntimeError("UNBOUND_EPISODE")
            else:
                node = owners[0]
                rest_title = str(node.get("title") or "")
                rest_started = clean_iso_timestamp(node.get("started_at") or node.get("startedAt"))
                rest_ended = clean_iso_timestamp(node.get("ended_at") or node.get("endedAt"))
                rest_program_id, rest_series, rest_cast = extract_program_fields(node)
                raw_streams = node.get("live_streamings", node.get("liveStreamings"))
                streams = _find_streams(raw_streams if raw_streams is not None else [])
                if streams:
                    stream = _pick_stream(streams, preferred)
                    if not stream:
                        raise RuntimeError("STREAM_TARGET_NOT_FOUND")
                    return StreamTarget(
                        url=stream["url"],
                        mode="live",
                        episode_id=eid,
                        camera=_normalize_camera(stream["type"]),
                        title=rest_title,
                        started_at=rest_started,
                        ended_at=rest_ended,
                        program_id=rest_program_id,
                        series=rest_series,
                        cast=rest_cast,
                    )

        status, payload = self._graphql(self.EPISODE_DETAIL, {"episodeId": gid})
        if status != 200:
            raise RuntimeError(f"EpisodeDetail HTTP {status}")
        data = payload.get("data") if isinstance(payload, dict) else None
        node = data.get("node") if isinstance(data, dict) else None
        if not isinstance(payload, dict) or payload.get("errors") or not isinstance(node, dict):
            raise RuntimeError("UNBOUND_EPISODE")
        if not _gid_matches(node.get("id"), gid):
            raise RuntimeError("UNBOUND_EPISODE")
        raw_streams = node.get("liveStreamings")
        streams = _find_streams(raw_streams if raw_streams is not None else [])
        stream = _pick_stream(streams, preferred)
        if not stream:
            raise RuntimeError("STREAM_TARGET_NOT_FOUND")
        g_prog_id, g_series, g_cast = extract_program_fields(node)
        return StreamTarget(
            url=stream["url"],
            mode="live",
            episode_id=eid,
            camera=_normalize_camera(stream["type"]),
            title=str(node.get("title") or rest_title),
            started_at=rest_started or clean_iso_timestamp(node.get("startedAt") or node.get("started_at")),
            ended_at=rest_ended or clean_iso_timestamp(node.get("endedAt") or node.get("ended_at")),
            program_id=rest_program_id or g_prog_id,
            series=rest_series or g_series,
            cast=rest_cast or g_cast,
        )

    def resolve_archive(self, episode_ref: int | str, camera: str = "main") -> StreamTarget:
        """Resolve a VOD archive stream URL via GraphQL `ARCHIVE_DETAIL`."""
        eid = str(numeric_episode(episode_ref))
        gid = episode_gid(eid)
        preferred = _normalize_camera(camera)
        status, payload = self._graphql(self.ARCHIVE_DETAIL, {"episodeId": gid})
        if status != 200:
            raise RuntimeError(f"ArchiveDetail HTTP {status}")
        data = payload.get("data") if isinstance(payload, dict) else None
        node = data.get("node") if isinstance(data, dict) else None
        if not isinstance(payload, dict) or payload.get("errors") or not isinstance(node, dict):
            raise RuntimeError("UNBOUND_EPISODE")
        if not _gid_matches(node.get("id"), gid):
            raise RuntimeError("UNBOUND_EPISODE")
        raw_streams = node.get("archiveStreamings")
        if raw_streams is None or (isinstance(raw_streams, list) and len(raw_streams) == 0):
            raise RuntimeError("ARCHIVE_NOT_READY")
        streams = _find_streams(raw_streams)
        stream = _pick_stream(streams, preferred)
        if not stream:
            raise RuntimeError("STREAM_TARGET_NOT_FOUND")
        return StreamTarget(
            url=stream["url"],
            mode="vod",
            episode_id=eid,
            camera=_normalize_camera(stream["type"]),
            title=str(node.get("title") or ""),
        )
