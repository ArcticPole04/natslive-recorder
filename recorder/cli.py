"""Minimal CLI: list / record-live / record-vod / verify / doctor."""
from __future__ import annotations

import argparse
import getpass
import json
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

from . import doctor as doctor_mod
from . import naming
from . import service
from . import storage as storage_mod
from . import verify as verify_mod
from .credential import (
    OFFICIAL_LOGIN_URL,
    CredentialError,
    describe_credential_error,
    inspect_auth_file,
    parse_auth_file,
    parse_auth_input,
    setup_auth_state,
)
from .ledger import Busy, Ledger
from .service import (
    BOUNDS_RETRY_DELAYS,
    ROOT,
    auth_path,
    build_request,
    cfg_get,
    format_bytes,
    load_config,
    make_source,
    make_supervisor_cfg,
    make_tokens,
    media_root,
    monitor_once,
    numeric_episode,
    record,
    tools_root,
)
from .supervisor import Supervisor

__all__ = [
    "ROOT",
    "Supervisor",
    "build_parser",
    "cmd_auth_setup",
    "cmd_auth_status",
    "cmd_doctor",
    "cmd_list",
    "cmd_record_live",
    "cmd_record_vod",
    "cmd_verify",
    "load_config",
    "main",
    "make_source",
    "make_supervisor_cfg",
    "make_tokens",
    "monitor_once",
    "numeric_episode",
    "record",
    "show",
    "tools_root",
]

# Backward-compatible read/call aliases for legacy scripts and white-box tests.
# Canonical programmatic & monkeypatch surface is `recorder.service`; CLI
# commands below dispatch through `service.*` so patching `recorder.service.*`
# consistently intercepts both CLI and desktop code paths.
_BOUNDS_RETRY_DELAYS = BOUNDS_RETRY_DELAYS
_p = cfg_get
_auth_path = auth_path
_media_root = media_root
_fmt_bytes = format_bytes
_request = build_request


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


def cmd_auth_status(cfg: dict, *, as_json: bool = False) -> int:
    info = inspect_auth_file(
        service.auth_path(cfg),
        refresh_margin_s=int(service.cfg_get(cfg, "credential", "refresh_margin_s", 600)),
    )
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
        service.auth_path(cfg),
        service.cfg_get(cfg, "credential", "securetoken_url", "https://securetoken.googleapis.com/v1/token"),
        refresh_token=rt,
        api_key=ak,
        verify=not no_verify,
        force=force,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_list(cfg: dict) -> int:
    tokens = service.make_tokens(cfg)
    client = service.make_source(cfg, tokens)
    items = client.list_on_air()
    root = service.media_root(cfg)
    tm = naming.TitleMap(root)
    latest = {}
    if (root / ".natslive" / "recorder.sqlite").is_file():
        with Ledger(root).connection() as db:
            for row in db.execute("SELECT run_id,request,state FROM runs WHERE mode='live' ORDER BY rowid DESC"):
                req = json.loads(row["request"])
                latest.setdefault(
                    req["episode"],
                    {
                        "run_id": row["run_id"],
                        "state": row["state"],
                        "camera": req["camera"],
                        "quality": req["quality"],
                    },
                )
    for item in items:
        eid = str(item.get("episode_id", ""))
        try:
            numeric = str(service.numeric_episode(eid))
        except (ValueError, UnicodeDecodeError):
            numeric = eid
        item["last_run"] = latest.get(numeric)
        item["dir_name"] = (
            f"runs/{latest[numeric]['run_id']}"
            if numeric in latest
            else tm.find(numeric, "live") or tm.find(eid, "live")
        )
        item["streams"] = [{"type": s.get("type")} for s in item.get("streams", [])]
    print(json.dumps(items, ensure_ascii=False, indent=2))
    if not items:
        print("当前无在播节目（账号鉴权与接口查询均已成功）。", file=sys.stderr)
    return 0


def show(result):
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["verify"]["exit_code"])


def cmd_record_live(cfg, episode_id, preferred, **kwargs):
    return show(service.record(cfg, "live", episode_id, preferred, **kwargs))


def cmd_record_vod(cfg, episode_gid, playlist, preferred, **kwargs):
    return show(service.record(cfg, "vod", episode_gid, preferred, playlist=playlist, **kwargs))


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
            return _fail_fast(
                "INVALID_WORK_DIR",
                "指定的 --work 目录不存在（或其上级为无效/盘符根目录），已拒绝自动创建，请先确认工作目录。",
            )

    report = verify_mod.verify_and_commit(
        task_id=task,
        product_path=product,
        playlist_path=playlist,
        work_dir=work_base / "manual" / uuid.uuid4().hex,
        mode="vod",
        quarantine=False,
        tolerance_factor=float(service.cfg_get(cfg, "verify", "duration_tolerance_factor", 0.5)),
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
    ast_p = sub.add_parser("auth-status", help="只读脱敏检查本地登录状态")
    ast_p.add_argument("--json", action="store_true", dest="as_json")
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
        cfg = service.load_config(args.config)
        if args.cmd == "reconcile":
            state = Ledger(service.media_root(cfg)).reconcile(full=True)
            print(json.dumps(state, ensure_ascii=False))
            has_loss = bool(state["states"].get("LOST") or state["states"].get("REUSE_INVALIDATED"))
            return 1 if state["faults"] or has_loss else (2 if state["busy"] else 0)
        if args.cmd == "storage":
            info = storage_mod.inspect_storage(service.media_root(cfg))
            if args.as_json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                print(f"media_root: {info['media_root']} (ledger={info['ledger_status']})")
                print(
                    f"verified: {service.format_bytes(info['verified_bytes'])} | active: {service.format_bytes(info['active_bytes'])} | "
                    f"reclaimable: {service.format_bytes(info['reclaimable_bytes'])}"
                )
                if info["free_bytes"] is not None:
                    print(f"free: {info['free_bytes'] / (1024**3):.1f} GB")
                print(f"note: {info['retention_note']}")
                for c in info["candidates"]:
                    print(
                        f"  candidate {c['run_id']} [{c['state']}] {service.format_bytes(c['bytes'])} "
                        f"dirs={c['attempt_dirs']} - {c['reason']}"
                    )
            return 1 if info["ledger_status"] == "unreadable" else 0
        if args.cmd == "reclaim":
            res = storage_mod.reclaim_runs(service.media_root(cfg), args.run_id, confirm=args.execute)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["ok"] else 1
        if args.cmd == "monitor-once":
            payload, code = service.monitor_once(
                cfg,
                args.episode_id,
                preferred=args.preferred,
                quality=args.quality,
                max_runtime_s=args.max_runtime,
            )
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
            return cmd_record_vod(
                cfg,
                args.episode_gid,
                args.playlist,
                args.preferred,
                quality=args.quality,
                max_runtime_s=args.max_runtime,
            )
        if args.cmd == "verify":
            return cmd_verify(cfg, args.task, args.product, args.playlist, args.work)
    except CredentialError as e:
        print(f"credential error: {e.kind.value}", file=sys.stderr)
        print(f"detail: {describe_credential_error(e)}", file=sys.stderr)
        return verify_mod.EXIT_FATAL
    except (OSError, ValueError, sqlite3.Error, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired) as e:
        payload = {
            "status": "FATAL",
            "error": str(e) if isinstance(e, Busy) else type(e).__name__,
            "exit_code": 1,
        }
        kind = getattr(e, "kind", None)
        if isinstance(kind, str):
            payload["kind"] = kind
        print(json.dumps(payload), file=sys.stderr)
        return verify_mod.EXIT_FATAL
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
