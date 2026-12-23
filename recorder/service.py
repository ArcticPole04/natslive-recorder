"""Programmatic recorder application facade shared by CLI and desktop layers."""
from __future__ import annotations

import base64
import math
import os
import re
import sqlite3
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .credential import CredentialError, TokenManager
from .evidence import verdict
from .ledger import Busy, Ledger, Monitored
from .policy import SupervisorConfig, validate_segment_timeout, validate_thread_count
from .source import SourceClient, SourceConfig
from .supervisor import Supervisor, bounded_resolve
from .util import StorageError, clean_iso_timestamp, error_record

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = ROOT / "recorder" / "config.toml"
BOUNDS_RETRY_DELAYS = (3.0, 5.0)
_BENIGN_EVENT_REASONS = frozenset({"RESOLVING", "RUNNING", "END", "ALREADY_COMPLETE"})
_SAFE_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,47}$")


def cfg_get(cfg: dict, section: str, key: str, default=None):
    return cfg.get(section, {}).get(key, default)


def load_config(path: str | Path | None = None) -> dict:
    target = DEFAULT_CONFIG_PATH if path is None else Path(path)
    with open(target, "rb") as f:
        return tomllib.load(f)


def tools_root() -> tuple[Path, str]:
    """Return (root, source). Relative tool paths in config resolve under this root."""
    raw = os.environ.get("NATSLIVE_TOOLS_ROOT")
    if raw:
        return Path(raw).expanduser().resolve(), "NATSLIVE_TOOLS_ROOT"
    return ROOT, "default:repo_root"


def tool_path(rel) -> Path:
    path = Path(str(rel))
    if path.is_absolute():
        return path
    return tools_root()[0] / path


def media_root(cfg: dict) -> Path:
    return ROOT / cfg_get(cfg, "paths", "media_root", "media")


def auth_path(cfg: dict) -> Path:
    raw = str(cfg_get(cfg, "paths", "auth_state", "private_inputs/auth_state.json"))
    p = Path(raw)
    return p if p.is_absolute() else (ROOT / p)


def format_bytes(num_bytes: int | None) -> str:
    n = max(0, int(num_bytes or 0))
    if n < 1024:
        return f"{n} B"
    if n < 1048576:
        return f"{n / 1024:.1f} KB"
    if n < 1073741824:
        return f"{n / 1048576:.1f} MB"
    return f"{n / 1073741824:.2f} GB"


def make_tokens(cfg: dict, refresh_attempts: int | None = None) -> TokenManager:
    kwargs = {}
    if refresh_attempts is not None:
        kwargs["max_refresh_attempts"] = max(1, int(refresh_attempts))
    return TokenManager.from_file(
        ROOT / cfg_get(cfg, "paths", "auth_state"),
        cfg_get(cfg, "credential", "securetoken_url"),
        int(cfg_get(cfg, "credential", "refresh_margin_s", 600)),
        **kwargs,
    )


def make_source(cfg: dict, tokens: TokenManager) -> SourceClient:
    sc = SourceConfig(
        graphql_url=cfg_get(cfg, "source", "graphql_url"),
        rest_base=cfg_get(cfg, "source", "rest_base"),
        app_version=str(cfg_get(cfg, "source", "app_version", SourceConfig.app_version)),
        os_version=str(cfg_get(cfg, "source", "os_version", SourceConfig.os_version)),
        cdid=cfg_get(cfg, "source", "cdid", SourceConfig.cdid),
        version_code=str(cfg_get(cfg, "source", "version_code", SourceConfig.version_code)),
        device=cfg_get(cfg, "source", "device", SourceConfig.device),
        carrier=cfg_get(cfg, "source", "carrier", SourceConfig.carrier),
        extra=cfg_get(cfg, "source", "extra", SourceConfig.extra),
    )
    return SourceClient(sc, tokens)


def make_supervisor_cfg(cfg: dict) -> SupervisorConfig:
    s = cfg.get("supervisor", {})
    return SupervisorConfig(
        live_backend=s.get("live_backend", "streamlink"),
        vod_backend=s.get("vod_backend", "n_m3u8dl_re"),
        streamlink_pythonpath=str(tool_path(s.get("streamlink_pythonpath", ""))),
        n_m3u8dl_exe=str(tool_path(s.get("n_m3u8dl_exe", ""))),
        streamlink_retry_streams=int(s.get("streamlink_retry_streams", 2)),
        streamlink_retry_max=max(1, int(s.get("streamlink_retry_max", 3))),
        streamlink_segment_attempts=int(s.get("streamlink_segment_attempts", 12)),
        streamlink_playlist_reload_attempts=int(s.get("streamlink_playlist_reload_attempts", 10)),
        streamlink_segment_threads=validate_thread_count(s.get("streamlink_segment_threads", 1)),
        n_m3u8dl_thread_count=validate_thread_count(s.get("n_m3u8dl_thread_count"), allow_none=True),
        n_m3u8dl_retry_count=int(s.get("n_m3u8dl_retry_count", 20)),
        restart_max=int(s.get("restart_max", 10)),
        restart_base_s=float(s.get("restart_base_s", 2.0)),
        restart_cap_s=float(s.get("restart_cap_s", 30.0)),
        max_runtime_s=float(s.get("max_runtime_s", 14400)),
        startup_timeout_s=float(s.get("startup_timeout_s", 90)),
        stall_timeout_s=float(s.get("stall_timeout_s", 90)),
        streamlink_segment_timeout=validate_segment_timeout(s.get("streamlink_segment_timeout", 6.0)),
    )


def _safe_task_name(gid: str) -> str:
    """Reject traversal and reserved names instead of silently rewriting them."""
    if not gid or gid in (".", ".."):
        raise ValueError("empty or relative task name")
    if any(c in gid for c in ("\\", "/", ":", "*", "?", '"', "<", ">", "|")) or ".." in gid:
        raise ValueError(f"unsafe task name: {gid!r}")
    name = re.sub(r"[^A-Za-z0-9._-]", "_", gid).strip(". ")
    reserved = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
    if not name or name.upper().split(".")[0] in reserved:
        raise ValueError(f"unsafe task name: {gid!r}")
    return name


def build_request(mode, episode, preferred, quality) -> dict:
    if mode == "live":
        if int(episode) <= 0:
            raise ValueError("INVALID_EPISODE")
        episode = int(episode)
    elif mode == "vod":
        _safe_task_name(str(episode))
    else:
        raise ValueError("INVALID_MODE")
    camera = preferred.casefold().replace("_", "-")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", camera):
        raise ValueError("INVALID_CAMERA")
    if not re.fullmatch(r"best|[1-9][0-9]{1,3}p", quality):
        raise ValueError("INVALID_QUALITY")
    return dict(episode=str(episode), mode=mode, camera=camera, quality=quality)


def numeric_episode(gid) -> int:
    s = str(gid)
    if s.isdigit():
        return int(s)
    decoded = base64.b64decode(s + "=" * (-len(s) % 4), validate=True).decode("ascii")
    match = re.fullmatch(r"Episode-(\d+)", decoded)
    if not match:
        raise ValueError("INVALID_GLOBAL_EPISODE_ID")
    return int(match.group(1))


def record(
    cfg,
    mode,
    episode,
    preferred="main",
    *,
    quality="best",
    playlist=None,
    max_runtime_s=None,
    client=None,
    on_start=None,
    on_event=None,
    automatic=False,
):
    """Shared synchronous dispatch: no client, watcher or operator owns its own attempt paths."""
    request = build_request(mode, episode, preferred, quality)
    settings = make_supervisor_cfg(cfg)
    settings.validate()
    if max_runtime_s is not None and (not math.isfinite(max_runtime_s) or max_runtime_s <= 0):
        raise ValueError("INVALID_RUNTIME")
    if playlist and (mode != "vod" or Path(playlist).stat().st_size > 16 * 1024 * 1024):
        raise ValueError("INVALID_MANIFEST")
    assertion = Path(playlist).read_text(encoding="utf-8-sig") if playlist else None
    ledger = Ledger(media_root(cfg))
    limit = cfg_get(cfg, "supervisor", "max_concurrent", 2)
    with ledger.lease(request, limit, automatic=automatic) as (rid, work):
        source = client or make_source(cfg, make_tokens(cfg))
        if mode == "live":
            def resolver():
                return source.resolve_live(int(request["episode"]), request["camera"])
        else:
            def resolver():
                return source.resolve_archive(request["episode"], request["camera"])

        def _forward_event(summary: dict) -> None:
            if on_event is None:
                return
            try:
                on_event(summary)
            except Exception:
                pass

        def _on_alert(code: str, attempt_0based: int) -> None:
            if not _SAFE_CODE_RE.fullmatch(str(code)):
                return
            _forward_event({
                "event": "alert",
                "attempt": max(1, int(attempt_0based) + 1),
                "reason": str(code),
                "error": "",
                "http_status": 403 if code == "HTTP_403" else None,
            })

        def _note(item):
            ledger.note(rid, item)
            if on_event is not None and isinstance(item, dict):
                # Forward only sanitized allowlisted fields (never URLs, tokens, or file paths).
                raw_att = item.get("ordinal") if "ordinal" in item else item.get("attempt")
                att_1based = int(raw_att) + 1 if type(raw_att) is int and raw_att >= 0 else 0
                raw_reason = str(item.get("reason") or item.get("status") or "").strip()
                safe_reason = (
                    raw_reason
                    if (_SAFE_CODE_RE.fullmatch(raw_reason) and raw_reason not in _BENIGN_EVENT_REASONS)
                    else ""
                )
                err = item.get("error")
                raw_err_type = err.get("type") if isinstance(err, dict) else ""
                safe_err = (
                    raw_err_type[:40]
                    if (isinstance(raw_err_type, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,39}", raw_err_type))
                    else ""
                )
                alerts_list = item.get("alerts") if isinstance(item.get("alerts"), (list, tuple, set)) else ()
                http_status = 403 if (item.get("http_status") == 403 or "HTTP_403" in alerts_list) else None
                if att_1based > 1 or safe_reason or safe_err or http_status == 403:
                    _forward_event({
                        "event": str(item.get("event") or ("attempt" if raw_att is not None else "note")),
                        "attempt": att_1based,
                        "reason": safe_reason,
                        "error": safe_err,
                        "http_status": http_status,
                    })

        sup = Supervisor(
            resolver,
            mode,
            settings,
            work,
            f"{mode}_{episode}",
            note=_note,
            request=request,
            assertion=assertion,
            reuse=lambda digest: ledger.previous(request, digest),
            on_alert=_on_alert if on_event is not None else None,
        )
        if on_start:
            on_start(sup)
        result = sup.run(max_runtime_s)
        if result["previous"]:
            original = result.pop("previous")
            report = dict(
                status="ALREADY_COMPLETE",
                exit_code=0,
                reasons=[],
                reused_run=original["run_id"],
                product=original["product"],
                product_sha256=original["product_sha256"],
                plan_sha256=result["attempts"][0]["plan_sha256"],
            )
        else:
            bounds = sup.bounds
            bounds_error = None
            if (
                mode == "live"
                and result["reason"] == "END"
                and not result["restarts"]
                and not all(bounds)
                and hasattr(source, "live_bounds")
            ):
                b_start, b_end = bounds
                max_total_calls = 1 + len(BOUNDS_RETRY_DELAYS)
                total_calls = 0
                exc_calls = 0
                retry_index = 0
                while True:
                    total_calls += 1
                    try:
                        fetched = bounded_resolve(lambda: source.live_bounds(int(episode)), 15)
                        if not (isinstance(fetched, (tuple, list)) and len(fetched) == 2):
                            raise ValueError("INVALID_BOUNDS_RESULT")
                        f_start = clean_iso_timestamp(fetched[0])
                        f_end = clean_iso_timestamp(fetched[1])
                    except Exception as exc:
                        exc_calls += 1
                        bounds_error = error_record(exc)
                        if exc_calls >= 2 or total_calls >= max_total_calls:
                            break
                        if not BOUNDS_RETRY_DELAYS:
                            break
                        retry_index = min(exc_calls - 1, len(BOUNDS_RETRY_DELAYS) - 1)
                        if sup.stop_event.wait(BOUNDS_RETRY_DELAYS[retry_index]):
                            break
                        continue
                    new_start = b_start or f_start
                    new_end = b_end or f_end
                    added = new_start != b_start or new_end != b_end
                    b_start, b_end = new_start, new_end
                    bounds = (b_start, b_end)
                    if all(bounds) or added:
                        bounds_error = None
                    if all(bounds):
                        break
                    if total_calls >= max_total_calls:
                        break
                    if retry_index >= len(BOUNDS_RETRY_DELAYS):
                        break
                    delay = BOUNDS_RETRY_DELAYS[retry_index]
                    retry_index += 1
                    if sup.stop_event.wait(delay):
                        break
                if bounds_error is not None and result.get("attempts"):
                    result["attempts"][-1]["bounds_error"] = bounds_error
            report = verdict(rid, request, result, work, bounds, bounds_error=bounds_error)
        return {"supervisor": result, "verify": ledger.finish(rid, report)}


def monitor_once(cfg, episode_ids, *, max_runtime_s=None, preferred="main", quality="best", client=None):
    """Opt-in, allowlisted monitor dispatch. Never treat 'seen' as 'recorded'."""
    if not episode_ids:
        raise ValueError("NO_WATCH_TARGET")
    source = client or make_source(cfg, make_tokens(cfg))
    on_air = {numeric_episode(item["episode_id"]) for item in source.list_on_air()}
    targets = sorted(on_air.intersection(episode_ids))
    if not targets:
        return {"status": "NO_MATCH", "results": []}, 2

    def one(eid):
        try:
            return record(
                cfg,
                "live",
                eid,
                preferred,
                quality=quality,
                max_runtime_s=max_runtime_s,
                client=source,
                automatic=True,
            )["verify"]
        except Monitored as prior:
            return {
                "episode": eid,
                "status": "ALREADY_MONITORED",
                "previous_run": prior.rid,
                "previous_status": prior.status,
                "previous_started": prior.started,
                "previous_changed": prior.changed,
                "exit_code": 2,
            }
        except (Busy, CredentialError, OSError, StorageError, RuntimeError, ValueError, sqlite3.Error) as exc:
            return {
                "episode": eid,
                "status": str(exc) if isinstance(exc, Busy) else type(exc).__name__,
                "exit_code": 1,
            }

    with ThreadPoolExecutor(max_workers=min(32, len(targets))) as workers:
        results = list(workers.map(one, targets))
    codes = {r["exit_code"] for r in results}
    return {"status": "CHECKED", "results": results}, 1 if 1 in codes else max(codes)
