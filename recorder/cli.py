"""Minimal CLI: list / record-live / record-vod / verify / doctor."""
from __future__ import annotations

import argparse
import base64
import getpass
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tomllib
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import doctor as doctor_mod
from . import naming
from . import storage as storage_mod
from . import verify as verify_mod
from .credential import (
    OFFICIAL_LOGIN_URL,
    CredentialError,
    TokenManager,
    describe_credential_error,
    inspect_auth_file,
    parse_auth_file,
    parse_auth_input,
    setup_auth_state,
)
from .source import SourceClient, SourceConfig, _clean_iso_timestamp
from .supervisor import Supervisor, SupervisorConfig, validate_segment_timeout, validate_thread_count
from .util import StorageError, error_record
from .ledger import Busy, Ledger, Monitored
from .evidence import verdict
from .supervisor import bounded_resolve

ROOT = Path(__file__).resolve().parents[1]
_BOUNDS_RETRY_DELAYS = (3.0, 5.0)


def load_config(path: str | Path) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def _p(cfg: dict, section: str, key: str, default=None):
    return cfg.get(section, {}).get(key, default)


def tools_root():
    """Return (root, source). Relative tool paths in config resolve under this root."""
    raw = os.environ.get("NATSLIVE_TOOLS_ROOT")
    if raw:
        return Path(raw).expanduser().resolve(), "NATSLIVE_TOOLS_ROOT"
    return ROOT, "default:repo_root"


def _tool_path(rel):
    path = Path(str(rel))
    if path.is_absolute():
        return path
    return tools_root()[0] / path


def make_tokens(cfg: dict, refresh_attempts: int | None = None) -> TokenManager:
    kwargs = {}
    if refresh_attempts is not None:
        kwargs["max_refresh_attempts"] = max(1, int(refresh_attempts))
    return TokenManager.from_file(
        ROOT / _p(cfg, "paths", "auth_state"),
        _p(cfg, "credential", "securetoken_url"),
        int(_p(cfg, "credential", "refresh_margin_s", 600)),
        **kwargs,
    )


def make_source(cfg: dict, tokens: TokenManager) -> SourceClient:
    sc = SourceConfig(
        graphql_url=_p(cfg, "source", "graphql_url"),
        rest_base=_p(cfg, "source", "rest_base"),
        app_version=str(_p(cfg, "source", "app_version", SourceConfig.app_version)),
        os_version=str(_p(cfg, "source", "os_version", SourceConfig.os_version)),
        cdid=_p(cfg, "source", "cdid", SourceConfig.cdid),
        version_code=str(_p(cfg, "source", "version_code", SourceConfig.version_code)),
        device=_p(cfg, "source", "device", SourceConfig.device),
        carrier=_p(cfg, "source", "carrier", SourceConfig.carrier),
        extra=_p(cfg, "source", "extra", SourceConfig.extra),
    )
    return SourceClient(sc, tokens)


def make_supervisor_cfg(cfg: dict) -> SupervisorConfig:
    s = cfg.get("supervisor", {})
    return SupervisorConfig(
        live_backend=s.get("live_backend", "streamlink"),
        vod_backend=s.get("vod_backend", "n_m3u8dl_re"),
        streamlink_pythonpath=str(_tool_path(s.get("streamlink_pythonpath", ""))),
        n_m3u8dl_exe=str(_tool_path(s.get("n_m3u8dl_exe", ""))),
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


def cmd_doctor(cfg: dict, *, deep: bool = False, as_json: bool = False) -> int:
    report = doctor_mod.run_doctor(cfg, deep=deep, check_desktop=deep)
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1
    print(f"tools_root: {report['tools_root']} ({report['tools_source']})")
    for c in report["checks"]:
        line = f"{c['name']}: {c['status']} [{c['detail']}]"
        if c["hint"]:
            line += f" -> {c['hint']}"
        print(line)
    print(f"summary: {report['summary']}")
    return 0 if report["ok"] else 1


def _auth_path(cfg: dict) -> Path:
    raw = str(_p(cfg, "paths", "auth_state", "private_inputs/auth_state.json"))
    p = Path(raw)
    return p if p.is_absolute() else (ROOT / p)


def cmd_auth_status(cfg: dict, *, as_json: bool = False) -> int:
    info = inspect_auth_file(_auth_path(cfg), refresh_margin_s=int(_p(cfg, "credential", "refresh_margin_s", 600)))
    ok = info["status"] in ("ready", "expired")
    if as_json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    print(f"auth_state: {info['status']} [{info['path']}]")
    if not ok:
        print("hint: 请运行 python -m recorder.cli auth-setup 或在桌面端点击「账号接入」完成配置。")
    elif info["seconds_remaining"] is not None:
        print(f"id_token_remaining_s: {info['seconds_remaining']}")
    return 0 if ok else 1


def cmd_auth_setup(
    cfg: dict,
    *,
    from_file: str | None = None,
    no_verify: bool = False,
    force: bool = False,
) -> int:
    if from_file:
        rt, ak = parse_auth_file(from_file)
    else:
        print("本地账号接入（不收集密码、不代登录，仅保存本人登录产生的本地续期凭据）")
        print(f"1. 请在浏览器自行打开官方登录页并登录：{OFFICIAL_LOGIN_URL}")
        print("2. 从浏览器 DevTools (IndexedDB -> firebaseLocalStorageDb) 复制对象 JSON，或分别取出 refresh_token 与 api_key。")
        first = getpass.getpass("粘贴单行 JSON 或直接输入 refresh_token（输入不回显）: ")
        if first.lstrip().startswith("{"):
            rt, ak = parse_auth_input(first)
        else:
            ak = getpass.getpass("输入公开 Firebase api_key（输入不回显）: ")
            rt = first
    summary = setup_auth_state(
        _auth_path(cfg),
        _p(cfg, "credential", "securetoken_url", "https://securetoken.googleapis.com/v1/token"),
        refresh_token=rt,
        api_key=ak,
        verify=not no_verify,
        force=force,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _which(name: str) -> bool:
    import shutil
    return shutil.which(name) is not None


def _media_root(cfg: dict) -> Path:
    return ROOT / _p(cfg, "paths", "media_root", "media")


def cmd_list(cfg: dict) -> int:
    tokens = make_tokens(cfg)
    client = make_source(cfg, tokens)
    items = client.list_on_air()
    tm = naming.TitleMap(_media_root(cfg))
    root = _media_root(cfg)
    latest = {}
    if (root / ".natslive" / "recorder.sqlite").is_file():
        with Ledger(root).connection() as db:
            for row in db.execute("SELECT run_id,request,state FROM runs WHERE mode='live' ORDER BY rowid DESC"):
                req = json.loads(row["request"])
                latest.setdefault(req["episode"], {"run_id": row["run_id"], "state": row["state"],
                                                    "camera": req["camera"], "quality": req["quality"]})
    for item in items:
        eid = str(item.get("episode_id", ""))
        try:
            numeric = str(numeric_episode(eid))
        except (ValueError, UnicodeDecodeError):
            numeric = eid
        item["last_run"] = latest.get(numeric)
        item["dir_name"] = (f"runs/{latest[numeric]['run_id']}" if numeric in latest else
                            tm.find(numeric, "live") or tm.find(eid, "live"))
        item["streams"] = [{"type": s.get("type")} for s in item.get("streams", [])]
    print(json.dumps(items, ensure_ascii=False, indent=2))
    if not items:
        print("当前无在播节目（账号鉴权与接口查询均已成功）。", file=sys.stderr)
    return 0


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


def _ensure_within(base: Path, child: Path) -> Path:
    base_r = base.resolve()
    child_r = child.resolve()
    if not child_r.is_relative_to(base_r):
        raise ValueError(f"path escapes work dir: {child}")
    return child_r


def _request(mode, episode, preferred, quality):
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


def record(cfg, mode, episode, preferred="main", *, quality="best", playlist=None,
           max_runtime_s=None, client=None, on_start=None, on_event=None, automatic=False):
    """Shared synchronous dispatch: no client, watcher or operator owns its own attempt paths."""
    request = _request(mode, episode, preferred, quality)
    settings = make_supervisor_cfg(cfg)
    settings.validate()
    if max_runtime_s is not None and (not math.isfinite(max_runtime_s) or max_runtime_s <= 0):
        raise ValueError("INVALID_RUNTIME")
    if playlist and (mode != "vod" or Path(playlist).stat().st_size > 16 * 1024 * 1024):
        raise ValueError("INVALID_MANIFEST")
    assertion = Path(playlist).read_text(encoding="utf-8-sig") if playlist else None
    ledger = Ledger(_media_root(cfg))
    limit = _p(cfg, "supervisor", "max_concurrent", 2)
    with ledger.lease(request, limit, automatic=automatic) as (rid, work):
        source = client or make_source(cfg, make_tokens(cfg))
        if mode == "live":
            def resolver():
                return source.resolve_live(int(request["episode"]), request["camera"])
        else:
            def resolver():
                return source.resolve_archive(request["episode"], request["camera"])

        _BENIGN_EVENT_REASONS = frozenset({"RESOLVING", "RUNNING", "END", "ALREADY_COMPLETE"})
        _SAFE_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,47}$")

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
                safe_err = raw_err_type[:40] if (isinstance(raw_err_type, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,39}", raw_err_type)) else ""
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

        sup = Supervisor(resolver, mode, settings, work, f"{mode}_{episode}",
                         note=_note, request=request, assertion=assertion,
                         reuse=lambda digest: ledger.previous(request, digest),
                         on_alert=_on_alert if on_event is not None else None)
        if on_start:
            on_start(sup)
        result = sup.run(max_runtime_s)
        if result["previous"]:
            original = result.pop("previous")
            report = dict(status="ALREADY_COMPLETE", exit_code=0, reasons=[], reused_run=original["run_id"],
                          product=original["product"], product_sha256=original["product_sha256"],
                          plan_sha256=result["attempts"][0]["plan_sha256"])
        else:
            bounds = sup.bounds
            bounds_error = None
            if (mode == "live" and result["reason"] == "END" and not result["restarts"]
                    and not all(bounds) and hasattr(source, "live_bounds")):
                b_start, b_end = bounds
                max_total_calls = 1 + len(_BOUNDS_RETRY_DELAYS)
                total_calls = 0
                exc_calls = 0
                retry_index = 0
                while True:
                    total_calls += 1
                    try:
                        fetched = bounded_resolve(lambda: source.live_bounds(int(episode)), 15)
                        if not (isinstance(fetched, (tuple, list)) and len(fetched) == 2):
                            raise ValueError("INVALID_BOUNDS_RESULT")
                        f_start = _clean_iso_timestamp(fetched[0])
                        f_end = _clean_iso_timestamp(fetched[1])
                    except Exception as exc:
                        exc_calls += 1
                        bounds_error = error_record(exc)
                        if exc_calls >= 2 or total_calls >= max_total_calls:
                            break
                        if not _BOUNDS_RETRY_DELAYS:
                            break
                        retry_index = min(exc_calls - 1, len(_BOUNDS_RETRY_DELAYS) - 1)
                        if sup.stop_event.wait(_BOUNDS_RETRY_DELAYS[retry_index]):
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
                    if retry_index >= len(_BOUNDS_RETRY_DELAYS):
                        break
                    delay = _BOUNDS_RETRY_DELAYS[retry_index]
                    retry_index += 1
                    if sup.stop_event.wait(delay):
                        break
                if bounds_error is not None and result.get("attempts"):
                    result["attempts"][-1]["bounds_error"] = bounds_error
            report = verdict(rid, request, result, work, bounds, bounds_error=bounds_error)
        return {"supervisor": result, "verify": ledger.finish(rid, report)}


def show(result):
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["verify"]["exit_code"])


def cmd_record_live(cfg, episode_id, preferred, **kwargs):
    return show(record(cfg, "live", episode_id, preferred, **kwargs))


def cmd_record_vod(cfg, episode_gid, playlist, preferred, **kwargs):
    return show(record(cfg, "vod", episode_gid, preferred, playlist=playlist, **kwargs))


def numeric_episode(gid):
    s = str(gid)
    if s.isdigit():
        return int(s)
    decoded = base64.b64decode(s + "=" * (-len(s) % 4), validate=True).decode("ascii")
    match = re.fullmatch(r"Episode-(\d+)", decoded)
    if not match:
        raise ValueError("INVALID_GLOBAL_EPISODE_ID")
    return int(match.group(1))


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
            return record(cfg, "live", eid, preferred, quality=quality,
                          max_runtime_s=max_runtime_s, client=source, automatic=True)["verify"]
        except Monitored as prior:
            return {"episode": eid, "status": "ALREADY_MONITORED", "previous_run": prior.rid,
                    "previous_status": prior.status, "previous_started": prior.started,
                    "previous_changed": prior.changed, "exit_code": 2}
        except (Busy, CredentialError, OSError, StorageError, RuntimeError, ValueError, sqlite3.Error) as exc:
            return {"episode": eid, "status": str(exc) if isinstance(exc, Busy) else type(exc).__name__,
                    "exit_code": 1}

    with ThreadPoolExecutor(max_workers=min(32, len(targets))) as workers:
        results = list(workers.map(one, targets))
    codes = {r["exit_code"] for r in results}
    return {"status": "CHECKED", "results": results}, 1 if 1 in codes else max(codes)


def _fmt_bytes(num_bytes: int | None) -> str:
    n = max(0, int(num_bytes or 0))
    if n < 1024:
        return f"{n} B"
    if n < 1048576:
        return f"{n / 1024:.1f} KB"
    if n < 1073741824:
        return f"{n / 1048576:.1f} MB"
    return f"{n / 1073741824:.2f} GB"


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfig = getattr(stream, "reconfigure", None)
        if callable(reconfig):
            try:
                reconfig(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def cmd_verify(cfg, task: str, product: str, playlist: str, work: str) -> int:
    # Operator-supplied files have no backend receipts. Diagnostic only; never
    # replace a recording's own immutable manifest or grant reuse/publication.
    prod_path = Path(product)
    pl_path = Path(playlist)
    work_base = Path(work)

    def _fail_fast(reason: str, note: str) -> int:
        report = {
            "task_id": task,
            "mode": "vod",
            "product": str(prod_path),
            "coverage": "UNKNOWN",
            "status": "FATAL",
            "exit_code": verify_mod.EXIT_FATAL,
            "reasons": [reason],
            "diagnostic_only": True,
            "note": note,
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return verify_mod.EXIT_FATAL

    if not prod_path.is_file() or prod_path.stat().st_size == 0:
        return _fail_fast("NO_PRODUCT", "产品文件不存在或为空，未创建诊断目录或索引记录。")
    if not pl_path.is_file():
        return _fail_fast("PLAYLIST_MISSING", "播放清单文件不存在，未创建诊断目录或索引记录。")
    if work_base.exists() and not work_base.is_dir():
        return _fail_fast("INVALID_WORK_DIR", "指定的 --work 路径不是目录，未创建诊断目录或索引记录。")
    if not work_base.exists():
        resolved_parent = work_base.resolve(strict=False).parent
        is_drive_root_child = work_base.is_absolute() and resolved_parent == Path(resolved_parent.anchor)
        if not resolved_parent.is_dir() or is_drive_root_child:
            return _fail_fast("INVALID_WORK_DIR", "指定的 --work 目录不存在（或其上级为无效/盘符根目录），已拒绝自动创建，请先确认工作目录。")

    report = verify_mod.verify_and_commit(
        task_id=task, product_path=product, playlist_path=playlist,
        work_dir=work_base / "manual" / uuid.uuid4().hex, mode="vod", quarantine=False,
        tolerance_factor=float(_p(cfg, "verify", "duration_tolerance_factor", 0.5)),
    )
    report["diagnostic_only"] = True
    reasons = report.get("reasons") or []
    if report.get("status") == "UNKNOWN" and "UNBOUND_MANUAL_INPUT" in reasons:
        report["note"] = "技术解码与时长校验通过，但手动事后校验缺少录制期后端回执，仅作诊断参考，不能签发正式归档资格（VERIFIED）。"
    elif report.get("status") == "PARTIAL":
        report["note"] = "手动诊断发现完整性或技术异常（详见 reasons），仅作诊断参考，未签发正式归档资格。"
    else:
        report["note"] = "手动诊断未通过（详见 reasons），仅作诊断参考，未签发正式归档资格。"
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(report["exit_code"])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="recorder")
    p.add_argument("--config", default=str(ROOT / "recorder" / "config.toml"))
    sub = p.add_subparsers(dest="cmd", required=True)
    doc = sub.add_parser("doctor")
    doc.add_argument("--deep", action="store_true", help="验证工具可执行性、凭据完整度、写盘与硬链接能力")
    doc.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出诊断结果")
    ast = sub.add_parser("auth-status", help="只读脱敏检查本地登录状态")
    ast.add_argument("--json", action="store_true", dest="as_json")
    asu = sub.add_parser("auth-setup", help="本地自助配置或导入 auth_state.json（不接收密码或命令行明文凭据）")
    asu.add_argument("--from-file", default=None, help="从本地 JSON 文件导入（支持 auth_state 或 firebaseLocalStorageDb 导出）")
    asu.add_argument("--no-verify", action="store_true", help="跳过联网校验，仅做格式校验并落盘")
    asu.add_argument("--force", action="store_true", help="配合 --no-verify 强制覆盖已有有效凭据")
    sub.add_parser("list")
    rl = sub.add_parser("record-live")
    rl.add_argument("--episode-id", type=int, required=True)
    rl.add_argument("--preferred", default="main")
    rv = sub.add_parser("record-vod")
    rv.add_argument("--episode-gid", required=True)
    rv.add_argument("--playlist", default=None)
    rv.add_argument("--preferred", default="main")
    mon = sub.add_parser("monitor-once", help="record only listed episodes currently on air")
    mon.add_argument("--episode-id", type=int, action="append", required=True)
    mon.add_argument("--preferred", default="main")
    for cmd in (rl, rv, mon):
        cmd.add_argument("--quality", default="best", help="best or a specific height such as 720p")
        cmd.add_argument("--max-runtime", type=float, default=None, help="overall capture deadline in seconds")
    sub.add_parser("reconcile", help="recover incomplete publications and rebuild JSON exports")
    sto = sub.add_parser("storage", help="只读查看媒体目录空间占用、保留原因与安全可回收候选")
    sto.add_argument("--json", action="store_true", dest="as_json")
    rec = sub.add_parser("reclaim", help="回收所选终态运行的 runs/<run_id>/aNNN/ 临时素材（默认 DRY-RUN，仅移入回收站）")
    rec.add_argument("--run-id", action="append", required=True, help="32 位十六进制运行编号（可重复指定）")
    rec.add_argument("--execute", action="store_true", help="显式确认执行回收（不加则仅干跑预览）")
    vf = sub.add_parser("verify")
    vf.add_argument("--task", required=True)
    vf.add_argument("--product", required=True)
    vf.add_argument("--playlist", required=True)
    vf.add_argument("--work", required=True)
    return p


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
        if args.cmd == "reconcile":
            state = Ledger(_media_root(cfg)).reconcile(full=True)
            print(json.dumps(state, ensure_ascii=False))
            has_loss = bool(state["states"].get("LOST") or state["states"].get("REUSE_INVALIDATED"))
            return 1 if state["faults"] or has_loss else (2 if state["busy"] else 0)
        if args.cmd == "storage":
            info = storage_mod.inspect_storage(_media_root(cfg))
            if args.as_json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                print(f"media_root: {info['media_root']} (ledger={info['ledger_status']})")
                print(f"verified: {_fmt_bytes(info['verified_bytes'])} | active: {_fmt_bytes(info['active_bytes'])} | reclaimable: {_fmt_bytes(info['reclaimable_bytes'])}")
                if info["free_bytes"] is not None:
                    print(f"free: {info['free_bytes'] / (1024**3):.1f} GB")
                print(f"note: {info['retention_note']}")
                for c in info["candidates"]:
                    print(f"  candidate {c['run_id']} [{c['state']}] {_fmt_bytes(c['bytes'])} dirs={c['attempt_dirs']} - {c['reason']}")
            return 1 if info["ledger_status"] == "unreadable" else 0
        if args.cmd == "reclaim":
            res = storage_mod.reclaim_runs(_media_root(cfg), args.run_id, confirm=args.execute)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["ok"] else 1
        if args.cmd == "monitor-once":
            payload, code = monitor_once(cfg, args.episode_id, preferred=args.preferred,
                                         quality=args.quality, max_runtime_s=args.max_runtime)
            print(json.dumps(payload, ensure_ascii=False))
            return code
        if args.cmd == "doctor":
            return cmd_doctor(cfg, deep=args.deep, as_json=args.as_json)
        if args.cmd == "auth-status":
            return cmd_auth_status(cfg, as_json=args.as_json)
        if args.cmd == "auth-setup":
            return cmd_auth_setup(cfg, from_file=args.from_file, no_verify=args.no_verify, force=args.force)
        if args.cmd == "list":
            return cmd_list(cfg)
        if args.cmd == "record-live":
            return cmd_record_live(cfg, args.episode_id, args.preferred, quality=args.quality, max_runtime_s=args.max_runtime)
        if args.cmd == "record-vod":
            return cmd_record_vod(cfg, args.episode_gid, args.playlist, args.preferred, quality=args.quality, max_runtime_s=args.max_runtime)
        if args.cmd == "verify":
            return cmd_verify(cfg, args.task, args.product, args.playlist, args.work)
    except CredentialError as e:
        print(f"credential error: {e.kind.value}", file=sys.stderr)
        print(f"detail: {describe_credential_error(e)}", file=sys.stderr)
        return verify_mod.EXIT_FATAL
    except (OSError, ValueError, sqlite3.Error, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired) as e:
        payload = {"status": "FATAL", "error": str(e) if isinstance(e, Busy) else type(e).__name__,
                   "exit_code": 1}
        kind = getattr(e, "kind", None)
        if isinstance(kind, str):
            payload["kind"] = kind
        print(json.dumps(payload), file=sys.stderr)
        return verify_mod.EXIT_FATAL
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
