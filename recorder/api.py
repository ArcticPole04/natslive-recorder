"""V2 unified urllib3 API client for NATSLIVE GraphQL, REST, and public pages.

Replaces the split control-plane HTTP paths across `recorder/source.py` and
`desktop/source.py` while preserving all reliability, binding, and credential
single-flight contracts.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

import urllib3

from .auth import AuthManager, CredentialError, CredentialErrorKind
from .metadata import (
    EpisodeMeta,
    PublicPageMeta,
    episode_gid,
    extract_program_fields,
    extract_public_episode_html,
    merge_episode_meta,
    normalize_archive_status,
    normalize_cameras,
    normalize_live_status,
    numeric_episode,
    parse_episode_ref,
    parse_iso_epoch,
)
from .retry import RetryError, RetryPolicy, request_json
from .util import (
    ProxyConfigError,
    build_logger,
    clean_iso_timestamp,
    redact_error,
    resolve_proxy_for_url,
)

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


class Urllib3Transport:
    """Proxy-aware, thread-safe urllib3 transport with strict redirect and size controls."""

    def __init__(
        self,
        *,
        proxy_mode: str = "system",
        proxy_url: str = "",
        proxy_provider: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._proxy_mode = proxy_mode
        self._proxy_url = proxy_url
        self._proxy_provider = proxy_provider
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
        if self._proxy_provider is not None:
            proxy_mode, proxy_url = self._proxy_provider()
        else:
            proxy_mode, proxy_url = self._proxy_mode, self._proxy_url
        resolved = resolve_proxy_for_url(
            url,
            proxy_mode=proxy_mode,
            proxy_url=proxy_url,
            getproxies_fn=urllib.request.getproxies,
            proxy_bypass_fn=urllib.request.proxy_bypass,
        )
        if resolved is not None:
            sanitized, basic_auth = resolved
            proxy_headers = (
                urllib3.make_headers(proxy_basic_auth=basic_auth)
                if basic_auth is not None
                else None
            )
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

    # Official ScheduledEpisodes query - paginated full upcoming schedule + all on-air episodes
    SCHEDULED_EPISODES_QUERY = (
        "query ScheduledEpisodes($cursor: String, $includeOnAirEpisodes: Boolean!) { onAirEpisodes: episodes(liveStatus: ON_AIR, orderBy: { orderDirection: ASC episodeOrderField: STARTED_AT } ) @include(if: $includeOnAirEpisodes) { edges { node { __typename ...episodeFields guests: episodeGuests { __typename ...episodeGuestFields } teachers { __typename ...teacherFields } program { __typename ...programFields } } } } scheduledEpisodes: episodes(liveStatus: SCHEDULED, orderBy: { orderDirection: ASC episodeOrderField: STARTS_AT } , after: $cursor) { edges { node { __typename ...episodeFields guests: episodeGuests { __typename ...episodeGuestFields } teachers { __typename ...teacherFields } program { __typename ...programFields } } } pageInfo { endCursor hasNextPage } } }  fragment episodeFields on Episode { id part title description coverImageUrl(geometry: {  } , format: JPG) digestAnimationUrl liveStatus startsAt endsAt startedAt endedAt promotionalText isCancelled isSpecialLive orientation hasArchive viewerHasSubscribed requiresGoldSubscription }  fragment episodeGuestFields on EpisodeGuest { id name }  fragment teacherFields on Teacher { id name introduction iconImageUrl(geometry: {  } , format: JPG) }  fragment programFields on Program { id title description coverImageUrl(geometry: { width: 1280 } , format: JPG) }"
    )

    # Official FavoriteEpisodeList query - viewer's subscribed on-air/scheduled/ended episodes
    FAVORITE_EPISODE_LIST_QUERY = (
        "query FavoriteEpisodeList($cursor: String, $includeOnAirEpisodes: Boolean!, $includeScheduledEpisodes: Boolean!) { onAirEpisodes: episodes(liveStatus: ON_AIR, orderBy: { orderDirection: DESC episodeOrderField: STARTED_AT } , viewerHasSubscribed: true) @include(if: $includeOnAirEpisodes) { edges { node { __typename ...episodeFields hasSpecialTime guests: episodeGuests { __typename ...episodeGuestFields } teachers { __typename ...teacherFields } program { __typename ...programFields } } } } scheduledEpisodes: episodes(liveStatus: SCHEDULED, orderBy: { orderDirection: ASC episodeOrderField: STARTS_AT } , viewerHasSubscribed: true) @include(if: $includeScheduledEpisodes) { edges { node { __typename ...episodeFields hasSpecialTime guests: episodeGuests { __typename ...episodeGuestFields } teachers { __typename ...teacherFields } program { __typename ...programFields } } } } endedEpisodes: episodes(liveStatus: ENDED, orderBy: { orderDirection: DESC episodeOrderField: STARTS_AT } , viewerHasSubscribed: true, after: $cursor) { edges { node { __typename ...episodeFields hasArchive hasSpecialTime guests: episodeGuests { __typename ...episodeGuestFields } teachers { __typename ...teacherFields } program { __typename ...programFields } } } pageInfo { endCursor hasNextPage } } viewer { __typename ...userFields } }  fragment episodeFields on Episode { id part title description coverImageUrl(geometry: {  } , format: JPG) digestAnimationUrl liveStatus startsAt endsAt startedAt endedAt promotionalText isCancelled isSpecialLive orientation hasArchive viewerHasSubscribed requiresGoldSubscription }  fragment episodeGuestFields on EpisodeGuest { id name }  fragment teacherFields on Teacher { id name introduction iconImageUrl(geometry: {  } , format: JPG) }  fragment programFields on Program { id title description coverImageUrl(geometry: { width: 1280 } , format: JPG) }  fragment userFields on User { id name iconImageUrl(geometry: {  } , format: JPG) gold platinum identityProviders firebaseUid useFirebaseAuthentication messageToken }"
    )

    # Official Category query - per-category converting/free/gold archives + scheduled episodes
    CATEGORY_QUERY = (
        "query Category($categoryId: ID!) { node(id: $categoryId) { __typename ... on Category { __typename ...categoryFields convertingArchiveEpisodes: episodes(archiveKind: CONVERTING, liveStatus: ENDED, orderBy: { orderDirection: DESC episodeOrderField: STARTED_AT } , first: 10) { edges { node { __typename ...episodeFields teachers { __typename ...teacherFields } program { __typename ...programFields } } } } freeArchiveEpisodes: episodes(archiveKind: FREE, liveStatus: ENDED, orderBy: { orderDirection: DESC episodeOrderField: STARTED_AT } , first: 10) { edges { node { __typename ...episodeFields teachers { __typename ...teacherFields } program { __typename ...programFields } liveStreamings { __typename ...liveStreamingFields } } } } goldArchiveEpisodes: episodes(archiveKind: GOLD, liveStatus: ENDED, orderBy: { orderDirection: DESC episodeOrderField: STARTED_AT } , first: 10) { edges { node { __typename ...episodeFields teachers { __typename ...teacherFields } program { __typename ...programFields } liveStreamings { __typename ...liveStreamingFields } } } } specialVideos(orderBy: { orderDirection: DESC specialVideoOrderField: PUBLISHES_AT } , first: 30) { edges { node { __typename ...specialVideoFields episode { __typename ...episodeFields teachers { __typename ...teacherFields } program { __typename ...programFields } } } } } specialShopProducts(orderBy: { orderDirection: DESC specialShopProductOrderField: OPENED_AT } , publicationStatus: OPEN, stockStatus: IN_STOCK_AND_NOT_CLOSED, first: 3) { edges { node { __typename ...specialShopProductFields episode { __typename ...episodeFields teachers { __typename ...teacherFields } } } } } scheduledEpisodes: episodes(liveStatus: SCHEDULED, orderBy: { orderDirection: ASC episodeOrderField: STARTS_AT } ) { edges { cursor node { __typename ...episodeFields guests: episodeGuests { __typename ...episodeGuestFields } teachers { __typename ...teacherFields } program { __typename ...programFields } } } pageInfo { hasNextPage } } planningEpisodes: episodes(liveStatus: PLANNING, orderBy: { orderDirection: DESC episodeOrderField: ID } ) { edges { cursor node { __typename ...episodeFields planningText teachers { __typename ...teacherFields } program { __typename ...programFields teachers { __typename ...teacherFields } latestRecipes { __typename ...recipeFields imageUrl(geometry: { width: 200 } , format: JPG) } } } } pageInfo { hasNextPage } } endedArchivePrograms: programs(orderBy: { orderDirection: DESC programOrderField: LATEST_ARCHIVED_AT } ) { edges { cursor node { __typename ...programFields teachers { __typename ...teacherFields } latestRecipes { __typename ...recipeFields imageUrl(geometry: { width: 200 } , format: JPG) } } } pageInfo { hasNextPage endCursor } } liveCafeLotteries(first: 3, lotteryKind: NORMAL, lotteryStatus: OPEN, orderBy: { orderDirection: DESC liveCafeLotteryOrderField: STARTS_AT } ) { edges { node { id url viewerHasEntry startsAt endsAt episode { __typename ...episodeFields teachers { __typename ...teacherFields } program { __typename ...programFields } } } } } } } }  fragment categoryFields on Category { id name sortNo }  fragment episodeFields on Episode { id part title description coverImageUrl(geometry: {  } , format: JPG) digestAnimationUrl liveStatus startsAt endsAt startedAt endedAt promotionalText isCancelled isSpecialLive orientation hasArchive viewerHasSubscribed requiresGoldSubscription }  fragment teacherFields on Teacher { id name introduction iconImageUrl(geometry: {  } , format: JPG) }  fragment programFields on Program { id title description coverImageUrl(geometry: { width: 1280 } , format: JPG) }  fragment liveStreamingFields on LiveStreaming { id streamingType streamingUrl }  fragment specialVideoFields on SpecialVideo { id streamingUrl thumbnailUrl publishesAt }  fragment baseSpecialShopProductFields on SpecialShopProduct { id name summary description postage price publicationStatus gmBenefits gmBenefitsDescription storageType shipping warning }  fragment specialShopProductFields on SpecialShopProduct { __typename ...baseSpecialShopProductFields images { id imageUrl(geometry: {  } , format: JPG) } openedAt closedAt }  fragment episodeGuestFields on EpisodeGuest { id name }  fragment recipeFields on Recipe { id name description }"
    )

    MAX_SCHEDULED_PAGES = 5
    MAX_FAVORITE_PAGES = 3
    MAX_CATEGORIES = 10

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
        proxy_mode: str = "system",
        proxy_url: str = "",
        proxy_provider: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        self.cfg = cfg or ApiConfig()
        self.tokens = tokens
        self._default_transport: Urllib3Transport | None = None
        if json_transport is None or public_html_transport is None:
            self._default_transport = Urllib3Transport(
                proxy_mode=proxy_mode,
                proxy_url=proxy_url,
                proxy_provider=proxy_provider,
            )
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

    def _graphql_supplemental(
        self,
        query: str,
        variables: dict[str, Any],
        *,
        op_name: str,
    ) -> dict | None:
        """Run a best-effort supplemental GraphQL query for schedule expansion.

        Auth and proxy configuration errors propagate immediately; transient
        HTTP/network/schema errors are logged and return None so callers keep
        episodes already collected from TopPage.
        """
        try:
            status, payload = self._graphql(
                query,
                variables,
                return_400_payload=True,
                operation_name=op_name,
            )
        except (CredentialError, ProxyConfigError):
            raise
        except Exception as exc:
            self.log.warning(
                "Supplemental GraphQL %s failed: %s",
                op_name,
                redact_error(exc),
            )
            return None
        if status != 200 or not isinstance(payload, dict):
            self.log.warning(
                "Supplemental GraphQL %s returned HTTP %s",
                op_name,
                status,
            )
            return None
        errors = payload.get("errors")
        if errors:
            first_msg = ""
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                first_msg = str(errors[0].get("message") or "")[:200]
            self.log.warning(
                "Supplemental GraphQL %s returned errors: %r",
                op_name,
                first_msg,
            )
            return None
        data = payload.get("data")
        if not isinstance(data, dict):
            self.log.warning("Supplemental GraphQL %s returned invalid data", op_name)
            return None
        return data

    @staticmethod
    def _extract_viewer_is_gold(data: object) -> bool | None:
        if not isinstance(data, dict):
            return None
        if "viewer" in data and data.get("viewer") is None:
            return False
        viewer = data.get("viewer")
        if not isinstance(viewer, dict):
            return None
        if "gold" in viewer or "platinum" in viewer:
            return bool(viewer.get("gold") or viewer.get("platinum"))
        return None

    @staticmethod
    def _derive_archive_state(
        node: dict,
        *,
        archive_cams: tuple[str, ...] | list[str],
        is_ended_source: bool,
        source_field: str = "",
        viewer_is_gold: bool | None = None,
    ) -> tuple[bool, str]:
        if node.get("isCancelled") is True:
            return False, "unavailable"
        if source_field == "convertingArchiveEpisodes":
            return False, "converting"
        if archive_cams:
            return True, "available"
        raw_has_archive = node.get("hasArchive")
        requires_gold = node.get("requiresGoldSubscription") is True
        raw_live_status = normalize_live_status(node.get("liveStatus"))
        is_ended = is_ended_source or raw_live_status == "ENDED"
        if source_field == "goldArchiveEpisodes" or (requires_gold and raw_has_archive is True):
            if viewer_is_gold is not True:
                return False, "gold_required"
            return True, "available"
        if source_field == "freeArchiveEpisodes" or raw_has_archive is True:
            if requires_gold and viewer_is_gold is not True:
                return False, "gold_required"
            return True, "available"
        if is_ended and raw_has_archive is False:
            return False, "unavailable"
        return False, ""

    @staticmethod
    def _diagnose_empty_live_node(node: dict, *, now_ts: int | None = None) -> str | None:
        if node.get("isCancelled") is True:
            return "EPISODE_CANCELLED"
        live_status = normalize_live_status(node.get("liveStatus"))
        now = int(time.time()) if now_ts is None else int(now_ts)
        ended_ts = parse_iso_epoch(node.get("endedAt"))
        if live_status == "ENDED" or (ended_ts is not None and ended_ts <= now):
            return "EPISODE_LIVE_ENDED"
        if live_status in ("SCHEDULED", "PLANNING"):
            return "EPISODE_NOT_STARTED"
        return None

    @classmethod
    def _diagnose_empty_archive_node(
        cls,
        node: dict,
        *,
        data: object = None,
        now_ts: int | None = None,
    ) -> str:
        if node.get("isCancelled") is True:
            return "EPISODE_CANCELLED"
        raw_has_archive = node.get("hasArchive")
        requires_gold = node.get("requiresGoldSubscription") is True
        viewer_is_gold = cls._extract_viewer_is_gold(data)
        if raw_has_archive is True and requires_gold and viewer_is_gold is not True:
            return "ARCHIVE_MEMBERSHIP_REQUIRED"
        live_status = normalize_live_status(node.get("liveStatus"))
        now = int(time.time()) if now_ts is None else int(now_ts)
        ended_ts = parse_iso_epoch(node.get("endedAt"))
        is_ended = live_status == "ENDED" or (ended_ts is not None and ended_ts <= now)
        if raw_has_archive is False and is_ended:
            return "ARCHIVE_UNAVAILABLE"
        return "ARCHIVE_NOT_READY"

    @classmethod
    def _parse_schedule_node(
        cls,
        node: object,
        *,
        is_live: bool,
        is_ended_source: bool,
        source_field: str = "",
        viewer_is_gold: bool | None = None,
    ) -> tuple[EpisodeMeta, bool] | None:
        if not isinstance(node, dict) or not node.get("id"):
            return None
        try:
            eid = str(numeric_episode(str(node["id"])))
        except ValueError:
            return None
        gid = episode_gid(eid)
        live_status = normalize_live_status(node.get("liveStatus"))
        if not live_status:
            if is_live:
                live_status = "ON_AIR"
            elif is_ended_source:
                live_status = "ENDED"
            elif source_field == "scheduledEpisodes":
                live_status = "SCHEDULED"
        is_cancelled = node.get("isCancelled") is True
        if is_cancelled and live_status == "ON_AIR":
            live_status = "ENDED"
        start_ts = parse_iso_epoch(node.get("startedAt"))
        if start_ts is None:
            start_ts = parse_iso_epoch(node.get("startsAt"))
        if start_ts is None and live_status != "PLANNING":
            return None
        end_ts = parse_iso_epoch(node.get("endedAt"))
        if end_ts is not None and start_ts is not None and end_ts < start_ts:
            end_ts = None
        if end_ts is None:
            candidate_end = parse_iso_epoch(node.get("endsAt"))
            if candidate_end is not None and (start_ts is None or candidate_end >= start_ts):
                end_ts = candidate_end
        has_explicit_end = end_ts is not None
        if end_ts is None and start_ts is not None:
            end_ts = start_ts + LIVE_ESTIMATE_SECONDS
        program_id, series, cast = extract_program_fields(node)
        description = _extract_description(node)
        archive_cams = normalize_cameras(node.get("archiveStreamings"))
        has_archive, archive_status = cls._derive_archive_state(
            node,
            archive_cams=archive_cams,
            is_ended_source=is_ended_source,
            source_field=source_field,
            viewer_is_gold=viewer_is_gold,
        )
        effective_live = bool(is_live and not is_cancelled and live_status != "ENDED")
        cameras = archive_cams if is_ended_source else normalize_cameras(node.get("liveStreamings"))
        title = str(node.get("title") or "标题待公布")[:250]
        return (
            EpisodeMeta(
                eid=eid,
                gid=gid,
                title=title,
                program_id=program_id,
                series=series,
                cast=cast,
                description=description,
                start_ts=start_ts,
                end_ts=end_ts,
                is_live=effective_live,
                cameras=cameras,
                has_archive=has_archive,
                live_status=live_status,
                archive_status=archive_status,
                is_cancelled=is_cancelled,
            ),
            has_explicit_end,
        )

    @staticmethod
    def _merge_archive_state(
        existing: EpisodeMeta,
        incoming: EpisodeMeta,
    ) -> tuple[bool, str]:
        if existing.is_cancelled or incoming.is_cancelled:
            return False, "unavailable"
        # Playable archive stream URLs from either side beat speculative hints.
        if incoming.archive_status == "available" and incoming.cameras:
            return True, "available"
        if existing.archive_status == "available" and existing.cameras:
            return True, "available"
        rank = {
            "": 0,
            "unavailable": 1,
            "available": 2,
            "converting": 3,
            "gold_required": 4,
        }
        st_ex = normalize_archive_status(existing.archive_status)
        st_in = normalize_archive_status(incoming.archive_status)
        chosen = st_in if rank.get(st_in, 0) > rank.get(st_ex, 0) else st_ex
        if chosen:
            return (chosen == "available"), chosen
        return (existing.has_archive or incoming.has_archive), ""

    @classmethod
    def _merge_schedule_episode(
        cls,
        existing: EpisodeMeta,
        incoming: EpisodeMeta,
        *,
        existing_explicit_end: bool = False,
        incoming_explicit_end: bool = False,
    ) -> tuple[EpisodeMeta, bool]:
        merged_cancelled = bool(existing.is_cancelled or incoming.is_cancelled)
        if existing.is_live and not incoming.is_live and not merged_cancelled:
            return existing, existing_explicit_end
        if not existing.is_live and incoming.is_live and not merged_cancelled:
            title = (
                existing.title
                if incoming.title == "标题待公布" and existing.title != "标题待公布"
                else incoming.title
            )
            start_ts = incoming.start_ts if incoming.start_ts is not None else existing.start_ts
            if (
                incoming_explicit_end
                and incoming.end_ts is not None
                and (start_ts is None or incoming.end_ts >= start_ts)
            ):
                end_ts, explicit_end = incoming.end_ts, True
            elif (
                existing_explicit_end
                and existing.end_ts is not None
                and (start_ts is None or existing.end_ts >= start_ts)
            ):
                end_ts, explicit_end = existing.end_ts, True
            else:
                end_ts = incoming.end_ts if incoming.end_ts is not None else existing.end_ts
                explicit_end = False
            return (
                EpisodeMeta(
                    eid=incoming.eid,
                    gid=incoming.gid,
                    title=title,
                    program_id=incoming.program_id or existing.program_id,
                    series=incoming.series or existing.series,
                    cast=incoming.cast or existing.cast,
                    description=incoming.description or existing.description,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    is_live=True,
                    cameras=incoming.cameras,
                    has_archive=incoming.has_archive,
                    live_status=incoming.live_status or "ON_AIR",
                    archive_status=incoming.archive_status,
                    is_cancelled=False,
                ),
                explicit_end,
            )

        title = (
            incoming.title
            if existing.title == "标题待公布" and incoming.title != "标题待公布"
            else existing.title
        )
        start_ts = existing.start_ts if existing.start_ts is not None else incoming.start_ts
        if (
            existing_explicit_end
            and existing.end_ts is not None
            and (start_ts is None or existing.end_ts >= start_ts)
        ):
            end_ts, explicit_end = existing.end_ts, True
        elif (
            incoming_explicit_end
            and incoming.end_ts is not None
            and (start_ts is None or incoming.end_ts >= start_ts)
        ):
            end_ts, explicit_end = incoming.end_ts, True
        else:
            end_ts = existing.end_ts if existing.end_ts is not None else incoming.end_ts
            explicit_end = False
        has_archive, archive_status = cls._merge_archive_state(existing, incoming)
        live_status = existing.live_status or incoming.live_status
        if merged_cancelled and live_status == "ON_AIR":
            live_status = (
                incoming.live_status
                if (incoming.live_status and incoming.live_status != "ON_AIR")
                else "ENDED"
            )
        elif incoming.live_status == "ENDED" and not existing.is_live:
            live_status = "ENDED"
        return (
            EpisodeMeta(
                eid=existing.eid,
                gid=existing.gid,
                title=title,
                program_id=existing.program_id or incoming.program_id,
                series=existing.series or incoming.series,
                cast=existing.cast or incoming.cast,
                description=existing.description or incoming.description,
                start_ts=start_ts,
                end_ts=end_ts,
                is_live=existing.is_live and not merged_cancelled,
                cameras=existing.cameras or incoming.cameras,
                has_archive=has_archive,
                live_status=live_status,
                archive_status=archive_status,
                is_cancelled=merged_cancelled,
            ),
            explicit_end,
        )

    def fetch_schedule(
        self,
        on_air_limit: int = 30,
        scheduled_limit: int = 100,
        ended_limit: int = 120,
    ) -> tuple[list[EpisodeMeta], dict]:
        """Fetch ON_AIR, SCHEDULED, and ENDED episodes using official allowlisted queries.

        Starts with `TopPage` (preserving `liveStreamings` cameras for on-air
        episodes and discovering category IDs), then enriches best-effort with
        paginated `ScheduledEpisodes`, `FavoriteEpisodeList`, and per-category
        `Category` archive queries while staying 100% character-for-character
        compliant with the NATSLIVE v26.12.5 APK allowlist.
        """
        on_air_lim = max(0, int(on_air_limit))
        scheduled_lim = max(0, int(scheduled_limit))
        ended_lim = max(0, int(ended_limit))

        status, payload = self._graphql_with_program_fallback(
            self.TOPPAGE_QUERY,
            self.TOPPAGE_QUERY,
            no_desc_query=self.TOPPAGE_QUERY,
            remember_fallback=True,
        )
        if status != 200 or not isinstance(payload, dict) or payload.get("errors"):
            raise RuntimeError("SCHEDULE_QUERY_FAILED")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("SCHEDULE_DATA_INVALID")

        by_eid: dict[str, EpisodeMeta] = {}
        explicit_end_by_eid: dict[str, bool] = {}
        top_counts = {"onAirEpisodes": 0, "scheduledEpisodes": 0, "endedEpisodes": 0}
        bucket_sets: dict[str, set[str]] = {
            "on_air": set(),
            "scheduled": set(),
            "ended": set(),
        }
        bucket_order: dict[str, list[str]] = {
            "on_air": [],
            "scheduled": [],
            "ended": [],
        }

        def add_to_bucket(bucket: str, eid: str) -> None:
            if eid not in bucket_sets[bucket]:
                bucket_sets[bucket].add(eid)
                bucket_order[bucket].append(eid)

        def remove_from_bucket(bucket: str, eid: str) -> None:
            if eid in bucket_sets[bucket]:
                bucket_sets[bucket].discard(eid)
                bucket_order[bucket] = [item for item in bucket_order[bucket] if item != eid]

        viewer_is_gold_box: list[bool | None] = [self._extract_viewer_is_gold(data)]

        def ingest_connection(
            container: dict,
            field_name: str,
            *,
            is_live: bool,
            bucket: str,
            top_count_key: str | None = None,
        ) -> tuple[bool, int, dict | None]:
            page = container.get(field_name)
            if not isinstance(page, dict):
                return False, 0, None
            edges = page.get("edges")
            if not isinstance(edges, list):
                return False, 0, None
            if top_count_key is not None:
                top_counts[top_count_key] += len(edges)
            for edge in edges:
                node = edge.get("node") if isinstance(edge, dict) else None
                parsed_pair = self._parse_schedule_node(
                    node,
                    is_live=is_live,
                    is_ended_source=(bucket == "ended"),
                    source_field=field_name,
                    viewer_is_gold=viewer_is_gold_box[0],
                )
                if parsed_pair is None:
                    continue
                parsed, inc_explicit_end = parsed_pair
                existing = by_eid.get(parsed.eid)
                if existing is None:
                    by_eid[parsed.eid] = parsed
                    explicit_end_by_eid[parsed.eid] = inc_explicit_end
                    target_bucket = bucket
                    if bucket == "on_air" and (parsed.is_cancelled or not parsed.is_live):
                        target_bucket = "scheduled"
                        if top_count_key == "onAirEpisodes":
                            top_counts["onAirEpisodes"] = max(0, top_counts["onAirEpisodes"] - 1)
                    add_to_bucket(target_bucket, parsed.eid)
                else:
                    merged, merged_explicit_end = self._merge_schedule_episode(
                        existing,
                        parsed,
                        existing_explicit_end=explicit_end_by_eid.get(parsed.eid, False),
                        incoming_explicit_end=inc_explicit_end,
                    )
                    by_eid[parsed.eid] = merged
                    explicit_end_by_eid[parsed.eid] = merged_explicit_end
                    if merged.is_live:
                        add_to_bucket("on_air", parsed.eid)
                        remove_from_bucket("scheduled", parsed.eid)
                        remove_from_bucket("ended", parsed.eid)
                    elif merged.is_cancelled and parsed.eid in bucket_sets["on_air"]:
                        remove_from_bucket("on_air", parsed.eid)
                        top_counts["onAirEpisodes"] = max(0, top_counts["onAirEpisodes"] - 1)
                        add_to_bucket("scheduled" if bucket == "on_air" else bucket, parsed.eid)
                    elif (
                        parsed.eid not in bucket_sets["scheduled"]
                        and parsed.eid not in bucket_sets["ended"]
                    ):
                        target_bucket = (
                            "scheduled"
                            if (bucket == "on_air" and (merged.is_cancelled or not merged.is_live))
                            else bucket
                        )
                        add_to_bucket(target_bucket, parsed.eid)
            page_info = page.get("pageInfo")
            return True, len(edges), page_info if isinstance(page_info, dict) else None

        # Step 1: Parse TopPage (onAirEpisodes first so live status & cameras win)
        for field_name, is_live, bucket, count_key in (
            ("onAirEpisodes", True, "on_air", "onAirEpisodes"),
            ("scheduledEpisodes", False, "scheduled", "scheduledEpisodes"),
            ("convertingArchiveEpisodes", False, "ended", "endedEpisodes"),
            ("freeArchiveEpisodes", False, "ended", "endedEpisodes"),
            ("endedEpisodes", False, "ended", "endedEpisodes"),
        ):
            ingest_connection(
                data,
                field_name,
                is_live=is_live,
                bucket=bucket,
                top_count_key=count_key,
            )

        # Extract official category IDs and envelope indicators returned by TopPage
        categories_conn = data.get("categories")
        categories_edges = (
            categories_conn.get("edges") if isinstance(categories_conn, dict) else None
        )
        has_categories_field = isinstance(categories_edges, list)
        has_top_envelope = has_categories_field or ("viewer" in data)
        viewer_logged_in = isinstance(data.get("viewer"), dict)
        category_ids: list[str] = []
        if has_categories_field:
            seen_cids: set[str] = set()
            for edge in categories_edges:
                node = edge.get("node") if isinstance(edge, dict) else None
                cid = node.get("id") if isinstance(node, dict) else None
                if isinstance(cid, str):
                    cid_clean = cid.strip()
                    if cid_clean and cid_clean not in seen_cids:
                        seen_cids.add(cid_clean)
                        category_ids.append(cid_clean)

        # Step 2: Best-effort paginated ScheduledEpisodes (full schedule + all on-air)
        need_scheduled = (
            (scheduled_lim > 2 and top_counts["scheduledEpisodes"] >= 2)
            or (on_air_lim > 4 and top_counts["onAirEpisodes"] >= 4)
            or (has_top_envelope and (scheduled_lim > 0 or on_air_lim > 0))
        )
        scheduled_on_air_ran = False
        on_air_supplement_failed = False
        scheduled_ran = False
        scheduled_supplement_failed = False
        scheduled_has_more = False
        if need_scheduled:
            cursor: str | None = None
            seen_cursors: set[str] = set()
            for page_idx in range(self.MAX_SCHEDULED_PAGES):
                include_on_air = page_idx == 0 and on_air_lim > 0
                sub_data = self._graphql_supplemental(
                    self.SCHEDULED_EPISODES_QUERY,
                    {"cursor": cursor, "includeOnAirEpisodes": include_on_air},
                    op_name="ScheduledEpisodes",
                )
                if sub_data is None:
                    if include_on_air:
                        on_air_supplement_failed = True
                    if scheduled_lim > 0:
                        scheduled_supplement_failed = True
                    break
                if include_on_air:
                    on_air_ok, _, _ = ingest_connection(
                        sub_data, "onAirEpisodes", is_live=True, bucket="on_air"
                    )
                    if on_air_ok:
                        scheduled_on_air_ran = True
                    else:
                        on_air_supplement_failed = True
                if scheduled_lim == 0:
                    break
                sched_ok, edge_count, page_info = ingest_connection(
                    sub_data, "scheduledEpisodes", is_live=False, bucket="scheduled"
                )
                if not sched_ok:
                    scheduled_supplement_failed = True
                    break
                scheduled_ran = True
                if not isinstance(page_info, dict) or not isinstance(
                    page_info.get("hasNextPage"), bool
                ):
                    scheduled_supplement_failed = True
                    break
                if not page_info["hasNextPage"]:
                    break
                raw_cursor = page_info.get("endCursor")
                next_cursor = raw_cursor.strip() if isinstance(raw_cursor, str) else ""
                if not next_cursor or edge_count == 0 or next_cursor in seen_cursors:
                    scheduled_has_more = True
                    break
                if len(bucket_sets["scheduled"]) >= scheduled_lim:
                    scheduled_has_more = True
                    break
                if page_idx + 1 >= self.MAX_SCHEDULED_PAGES:
                    scheduled_has_more = True
                    break
                seen_cursors.add(next_cursor)
                cursor = next_cursor

        # Step 3: Best-effort FavoriteEpisodeList (subscribed live/scheduled/ended)
        favorites_on_air_ran = False
        favorites_sched_ran = False
        favorites_ended_ran = False
        favorite_has_more = False
        ended_supplement_failed = False
        need_favorites = viewer_logged_in and (
            on_air_lim > 0 or scheduled_lim > 0 or ended_lim > 0
        )
        if need_favorites:
            cursor = None
            seen_cursors = set()
            for page_idx in range(self.MAX_FAVORITE_PAGES):
                include_on_air = page_idx == 0 and on_air_lim > 0
                include_sched = page_idx == 0 and scheduled_lim > 0
                if (
                    page_idx == 0
                    and not include_on_air
                    and not include_sched
                    and len(bucket_sets["ended"]) >= ended_lim
                ):
                    favorite_has_more = True
                    break
                fav_data = self._graphql_supplemental(
                    self.FAVORITE_EPISODE_LIST_QUERY,
                    {
                        "cursor": cursor,
                        "includeOnAirEpisodes": include_on_air,
                        "includeScheduledEpisodes": include_sched,
                    },
                    op_name="FavoriteEpisodeList",
                )
                if fav_data is None:
                    if include_on_air and not scheduled_on_air_ran:
                        on_air_supplement_failed = True
                    if include_sched and not scheduled_ran:
                        scheduled_supplement_failed = True
                    if ended_lim > 0:
                        ended_supplement_failed = True
                    break
                if viewer_is_gold_box[0] is None:
                    viewer_is_gold_box[0] = self._extract_viewer_is_gold(fav_data)
                if include_on_air:
                    fav_air_ok, _, _ = ingest_connection(
                        fav_data, "onAirEpisodes", is_live=True, bucket="on_air"
                    )
                    if fav_air_ok:
                        favorites_on_air_ran = True
                if include_sched:
                    fav_sched_ok, _, _ = ingest_connection(
                        fav_data, "scheduledEpisodes", is_live=False, bucket="scheduled"
                    )
                    if fav_sched_ok:
                        favorites_sched_ran = True
                if ended_lim == 0:
                    break
                ended_ok, edge_count, page_info = ingest_connection(
                    fav_data, "endedEpisodes", is_live=False, bucket="ended"
                )
                if not ended_ok:
                    ended_supplement_failed = True
                    break
                favorites_ended_ran = True
                if not isinstance(page_info, dict) or not isinstance(
                    page_info.get("hasNextPage"), bool
                ):
                    ended_supplement_failed = True
                    break
                if not page_info["hasNextPage"]:
                    break
                raw_cursor = page_info.get("endCursor")
                next_cursor = raw_cursor.strip() if isinstance(raw_cursor, str) else ""
                if not next_cursor or edge_count == 0 or next_cursor in seen_cursors:
                    favorite_has_more = True
                    break
                if len(bucket_sets["ended"]) >= ended_lim:
                    favorite_has_more = True
                    break
                if page_idx + 1 >= self.MAX_FAVORITE_PAGES:
                    favorite_has_more = True
                    break
                seen_cursors.add(next_cursor)
                cursor = next_cursor

        # Step 4: Best-effort Category queries (gold/free/converting archives + fallback scheduled)
        categories_ran = False
        categories_sched_ran = False
        category_truncated = len(category_ids) > self.MAX_CATEGORIES
        if category_ids and ended_lim > 0:
            for idx, cid in enumerate(category_ids[: self.MAX_CATEGORIES]):
                if len(bucket_sets["ended"]) >= ended_lim:
                    category_truncated = True
                    break
                cat_data = self._graphql_supplemental(
                    self.CATEGORY_QUERY,
                    {"categoryId": cid},
                    op_name="Category",
                )
                if cat_data is None:
                    ended_supplement_failed = True
                    continue
                cat_node = cat_data.get("node")
                if not isinstance(cat_node, dict):
                    self.log.warning(
                        "Supplemental GraphQL Category returned invalid node for category index=%d",
                        idx,
                    )
                    ended_supplement_failed = True
                    continue
                cat_archive_ok = True
                any_archive_conn = False
                for field_name in (
                    "convertingArchiveEpisodes",
                    "freeArchiveEpisodes",
                    "goldArchiveEpisodes",
                ):
                    ok, _, _ = ingest_connection(
                        cat_node, field_name, is_live=False, bucket="ended"
                    )
                    if ok:
                        any_archive_conn = True
                    else:
                        cat_archive_ok = False
                if any_archive_conn:
                    categories_ran = True
                if not cat_archive_ok:
                    ended_supplement_failed = True
                if scheduled_lim > 0:
                    cat_sched_ok, _, _ = ingest_connection(
                        cat_node, "scheduledEpisodes", is_live=False, bucket="scheduled"
                    )
                    cat_plan_ok, _, _ = ingest_connection(
                        cat_node, "planningEpisodes", is_live=False, bucket="scheduled"
                    )
                    if cat_sched_ok or cat_plan_ok:
                        categories_sched_ran = True

        # Enforce caller-requested bucket limits consistently on returned episodes
        on_air_all = bucket_order["on_air"]
        scheduled_all = bucket_order["scheduled"]
        ended_all = bucket_order["ended"]

        on_air_clipped = len(on_air_all) > on_air_lim
        scheduled_clipped = len(scheduled_all) > scheduled_lim
        ended_clipped = len(ended_all) > ended_lim

        kept_on_air = on_air_all[:on_air_lim]
        kept_scheduled = scheduled_all[:scheduled_lim]
        kept_ended = ended_all[:ended_lim]

        supplemental_ended_ran = favorites_ended_ran or categories_ran

        if on_air_lim == 0:
            on_air_count = 0
            on_air_truncated = (
                on_air_clipped
                or top_counts["onAirEpisodes"] > 0
                or on_air_supplement_failed
            )
        elif scheduled_on_air_ran or favorites_on_air_ran:
            on_air_count = len(kept_on_air)
            if scheduled_on_air_ran:
                on_air_truncated = on_air_clipped or on_air_supplement_failed
            else:
                on_air_truncated = (
                    on_air_clipped
                    or on_air_supplement_failed
                    or top_counts["onAirEpisodes"] >= min(on_air_lim, 4)
                )
        else:
            on_air_count = len(kept_on_air) if on_air_clipped else top_counts["onAirEpisodes"]
            on_air_truncated = (
                on_air_clipped
                or on_air_supplement_failed
                or top_counts["onAirEpisodes"] >= min(on_air_lim, 4)
            )

        if scheduled_lim == 0:
            scheduled_count = 0
            scheduled_truncated = (
                scheduled_clipped
                or top_counts["scheduledEpisodes"] > 0
                or scheduled_supplement_failed
            )
        elif scheduled_ran:
            scheduled_count = len(kept_scheduled)
            scheduled_truncated = (
                scheduled_clipped or scheduled_has_more or scheduled_supplement_failed
            )
        else:
            if favorites_sched_ran or categories_sched_ran:
                scheduled_count = len(kept_scheduled)
            else:
                scheduled_count = (
                    len(kept_scheduled)
                    if scheduled_clipped
                    else top_counts["scheduledEpisodes"]
                )
            scheduled_truncated = (
                scheduled_clipped
                or scheduled_supplement_failed
                or top_counts["scheduledEpisodes"] >= min(scheduled_lim, 2)
            )

        if ended_lim == 0:
            ended_count = 0
            ended_truncated = (
                ended_clipped
                or top_counts["endedEpisodes"] > 0
                or ended_supplement_failed
            )
        elif supplemental_ended_ran:
            ended_count = len(kept_ended)
            ended_truncated = (
                ended_clipped
                or favorite_has_more
                or category_truncated
                or ended_supplement_failed
            )
        else:
            ended_count = len(kept_ended) if ended_clipped else top_counts["endedEpisodes"]
            ended_truncated = (
                ended_clipped
                or ended_supplement_failed
                or top_counts["endedEpisodes"] >= min(ended_lim, 8)
            )

        meta = {
            "on_air_count": on_air_count,
            "scheduled_count": scheduled_count,
            "ended_count": ended_count,
            "on_air_truncated": on_air_truncated,
            "scheduled_truncated": scheduled_truncated,
            "ended_truncated": ended_truncated,
        }
        ordered_eps = [by_eid[eid] for eid in (*kept_on_air, *kept_scheduled, *kept_ended)]
        return ordered_eps, meta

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
        live_status = normalize_live_status(node.get("liveStatus"))
        is_cancelled = node.get("isCancelled") is True
        if is_cancelled and live_status == "ON_AIR":
            live_status = "ENDED"
        is_ended = (
            is_cancelled
            or live_status == "ENDED"
            or (ended_ts is not None and ended_ts <= now_ts)
        )
        has_live = bool(live_cameras) and not is_ended
        if not live_status:
            if has_live:
                live_status = "ON_AIR"
            elif is_ended:
                live_status = "ENDED"
        viewer_is_gold = self._extract_viewer_is_gold(data)
        has_archive, archive_status = self._derive_archive_state(
            node,
            archive_cams=archive_cameras,
            is_ended_source=is_ended,
            viewer_is_gold=viewer_is_gold,
        )
        episode_cameras = tuple(live_cameras if has_live else archive_cameras)

        started_ts = parse_iso_epoch(node.get("startedAt"))
        if started_ts is None:
            started_ts = parse_iso_epoch(node.get("startsAt"))
        if started_ts is not None:
            start_ts: int | None = started_ts
            end_ts: int | None = ended_ts if ended_ts is not None else start_ts + LIVE_ESTIMATE_SECONDS
        elif ended_ts is not None:
            end_ts = ended_ts
            start_ts = max(86_400, end_ts - LIVE_ESTIMATE_SECONDS)
        elif live_status == "PLANNING":
            start_ts = None
            end_ts = None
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
            live_status=live_status,
            archive_status=archive_status,
            is_cancelled=is_cancelled,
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
            "live_status": live_status,
            "archive_status": archive_status,
            "is_cancelled": is_cancelled,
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
            diag_err = self._diagnose_empty_archive_node(node, data=data)
            if diag_err != "ARCHIVE_NOT_READY":
                raise RuntimeError(diag_err)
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
        if not streams:
            diag_err = self._diagnose_empty_live_node(node)
            if diag_err is not None:
                raise RuntimeError(diag_err)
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
            raise RuntimeError(self._diagnose_empty_archive_node(node, data=data))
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
