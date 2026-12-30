"""Thin V2 operations CLI delegating directly to the unified core modules."""
from __future__ import annotations

import argparse
import concurrent.futures
import inspect
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from .api import ProxyConfigError, SourceClient
from .auth import AuthManager, CredentialError, default_data_dir, parse_auth_input
from .db import DB_FILENAME, AppDB
from .diagnostics import format_diagnostic_bundle, run_diagnostics
from .orchestrator import JobOrchestrator, JobRunOutcome
from .util import app_base_dir, redact, redact_error

__all__ = ["build_parser", "main"]

_REPO_ROOT = app_base_dir(__file__)
_OK_GRADES = frozenset({"COMPLETE", "USABLE"})


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _emit_error(message: str, *, as_json: bool) -> None:
    safe_msg = redact_error(message)
    if as_json:
        _emit_json({"ok": False, "error": safe_msg})
    else:
        print(f"错误: {safe_msg}", file=sys.stderr)


def _format_quality(artifact: dict[str, Any]) -> str:
    height = artifact.get("height")
    width = artifact.get("width")
    if height:
        return f"{width}x{height}" if width else f"{height}p"
    return "-"


def _outcome_to_dict(outcome: JobRunOutcome) -> dict[str, Any]:
    return {
        "job_id": outcome.job_id,
        "eid": outcome.eid,
        "camera": outcome.camera,
        "mode": outcome.mode,
        "final_state": outcome.final_state,
        "grade": outcome.grade,
        "file_path": str(outcome.file_path) if outcome.file_path is not None else None,
        "artifact_id": outcome.artifact_id,
        "superseded_live": outcome.superseded_live,
        "quality_degraded": outcome.quality_degraded,
        "kept_both": outcome.kept_both,
        "summary": redact(outcome.summary),
        "error": redact_error(outcome.error) if outcome.error else "",
    }


def _episode_title_map(db: AppDB, eids: set[str]) -> dict[str, str]:
    titles: dict[str, str] = {}
    for eid in eids:
        ep = db.get_episode(eid)
        if ep and ep.get("title"):
            titles[eid] = str(ep["title"])
    return titles


def _resolve_output_dir(data_dir: Path, override: str | None, *, read_only: bool = False) -> str | None:
    if override:
        return override
    db_path = data_dir.resolve() / DB_FILENAME
    if not db_path.is_file():
        return None
    if read_only:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro&immutable=1", uri=True, timeout=5)
        try:
            try:
                row = conn.execute("SELECT value_json FROM settings WHERE key='output_dir'").fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return None
                raise
            if not row or row[0] is None:
                return None
            try:
                value = json.loads(row[0])
            except (ValueError, TypeError):
                value = row[0]
            return str(value or "").strip() or None
        finally:
            conn.close()
    raw = str(AppDB(data_dir).get_setting("output_dir") or "").strip()
    return raw or None


def _invoke_run_job(
    orchestrator: Any,
    job_id: str,
    *,
    container_override: str | None,
    output_dir_override: str | None,
) -> JobRunOutcome:
    run_job = orchestrator.run_job
    kwargs: dict[str, Any] = {}
    if isinstance(orchestrator, JobOrchestrator):
        kwargs["container_override"] = container_override
        kwargs["output_dir_override"] = output_dir_override
    else:
        params = inspect.signature(run_job).parameters
        has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_var_kw or "container_override" in params:
            kwargs["container_override"] = container_override
        if has_var_kw or "output_dir_override" in params:
            kwargs["output_dir_override"] = output_dir_override
    return run_job(job_id, **kwargs)


def _read_proxy_settings(data_dir: Path, *, read_only: bool = False) -> tuple[str, str]:
    db_path = data_dir.resolve() / DB_FILENAME
    if not db_path.is_file():
        return "system", ""
    if read_only:
        has_live_shm = db_path.with_name(f"{db_path.name}-shm").exists()
        uris = (
            (f"{db_path.as_uri()}?mode=ro", f"{db_path.as_uri()}?mode=ro&immutable=1")
            if has_live_shm
            else (f"{db_path.as_uri()}?mode=ro&immutable=1",)
        )
        rows = None
        for idx, uri in enumerate(uris):
            conn = None
            try:
                conn = sqlite3.connect(uri, uri=True, timeout=5)
                rows = conn.execute(
                    "SELECT key, value_json FROM settings WHERE key IN ('proxy_mode', 'proxy_url')"
                ).fetchall()
                break
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return "system", ""
                if idx + 1 < len(uris):
                    continue
                raise
            finally:
                if conn is not None:
                    conn.close()
        if rows is None:
            return "system", ""
        vals: dict[str, str] = {}
        for k, raw in rows:
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                parsed = raw
            vals[str(k)] = str(parsed or "").strip()
        return vals.get("proxy_mode") or "system", vals.get("proxy_url") or ""
    db = AppDB(data_dir)
    try:
        mode = str(db.get_setting("proxy_mode", "system") or "system").strip()
        url = str(db.get_setting("proxy_url", "") or "").strip()
        return mode, url
    finally:
        db.close()


def _cmd_record(
    args: argparse.Namespace,
    data_dir: Path,
    output_dir: str | None,
    *,
    auth_factory: Callable[[Path], Any] | None = None,
    source_factory: Callable[[Any], Any] | None = None,
    orchestrator_factory: Callable[[AppDB, Any], Any] | None = None,
) -> int:
    db = AppDB(data_dir)
    source: Any = None
    orchestrator: Any = None
    try:
        def _proxy_cfg() -> tuple[str, str]:
            return (
                str(db.get_setting("proxy_mode", "system") or "system").strip(),
                str(db.get_setting("proxy_url", "") or "").strip(),
            )

        auth = (
            auth_factory(data_dir)
            if auth_factory is not None
            else AuthManager(data_dir, proxy_provider=_proxy_cfg)
        )
        source = (
            source_factory(auth)
            if source_factory is not None
            else SourceClient(tokens=auth, proxy_provider=_proxy_cfg)
        )
        orchestrator = (orchestrator_factory or (lambda d, s: JobOrchestrator(d, s)))(db, source)

        orchestrator.startup_recovery()
        cameras = ("main", "secondary") if args.camera == "both" else (args.camera,)
        added = orchestrator.add_episode_by_ref(
            args.episode_ref,
            cameras=cameras,
            mode=args.mode,
            quality_override=args.quality,
            max_runtime_override=args.max_runtime,
            enrich_public=not args.no_enrich,
        )
        jobs = list(added.get("jobs") or [])

        def _run_one(job: dict[str, Any]) -> JobRunOutcome:
            return _invoke_run_job(
                orchestrator,
                job["job_id"],
                container_override=args.container,
                output_dir_override=output_dir,
            )

        if len(jobs) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
                outcomes = list(pool.map(_run_one, jobs))
        else:
            outcomes = [_run_one(job) for job in jobs]
        ok = bool(outcomes) and all(o.grade in _OK_GRADES for o in outcomes)

        episode = added.get("episode")
        ep_id = getattr(episode, "eid", "") if episode is not None else ""
        ep_title = getattr(episode, "title", "") if episode is not None else ""
        if args.json:
            _emit_json({
                "ok": ok,
                "eid": ep_id,
                "title": ep_title,
                "mode": added.get("mode", args.mode),
                "jobs": [_outcome_to_dict(o) for o in outcomes],
            })
        else:
            label = f"{ep_title} ({ep_id})" if ep_title else ep_id or args.episode_ref
            print(f"录制完成: {label} | mode={added.get('mode', args.mode)}")
            for o in outcomes:
                dest = f" -> {o.file_path}" if o.file_path else ""
                err = f" ({redact_error(o.error)})" if o.error else ""
                print(f"- [{o.grade}] {o.camera} state={o.final_state}{dest}{err}")
        return 0 if ok else 1
    finally:
        if orchestrator is not None:
            try:
                orchestrator.shutdown()
            except Exception:
                pass
        elif source is not None:
            try:
                source.close()
            except Exception:
                pass


def _cmd_status(args: argparse.Namespace, data_dir: Path) -> int:
    db = AppDB(data_dir)
    jobs = db.list_jobs()
    artifacts = db.list_artifacts(active_only=True)
    notices = db.list_notices(unread_only=True)

    eids = {str(j.get("eid") or "") for j in jobs} | {str(a.get("eid") or "") for a in artifacts}
    titles = _episode_title_map(db, {e for e in eids if e})

    job_items = [
        {
            "job_id": j["job_id"],
            "eid": j["eid"],
            "title": titles.get(j["eid"], ""),
            "camera": j["camera"],
            "mode": j["mode"],
            "state": j["state"],
            "retries": j.get("retries", 0),
            "last_error": redact_error(j.get("last_error", "")) if j.get("last_error") else "",
        }
        for j in jobs
    ]
    artifact_items = [
        {
            "artifact_id": a["artifact_id"],
            "eid": a["eid"],
            "title": titles.get(a["eid"], ""),
            "camera": a["camera"],
            "grade": a["grade"],
            "quality": _format_quality(a),
            "file_path": a["file_path"],
        }
        for a in artifacts
    ]
    notice_items = [
        {
            "id": n["id"],
            "level": n["level"],
            "title": redact(n["title"]),
            "body": redact(n["body"]),
            "created_at": n["created_at"],
        }
        for n in notices
    ]

    if args.json:
        _emit_json({
            "ok": True,
            "jobs": job_items,
            "artifacts": artifact_items,
            "notices": notice_items,
        })
        return 0

    print(f"任务: {len(job_items)}")
    for j in job_items:
        label = j["title"] or j["eid"]
        err = f" err={j['last_error']}" if j["last_error"] else ""
        print(f"- [{j['state']}] {label} ({j['camera']}, {j['mode']}){err}")

    print(f"成片: {len(artifact_items)}")
    for a in artifact_items:
        label = a["title"] or a["eid"]
        print(f"- [{a['grade']}] {label} | {a['camera']} | {a['quality']} | {a['file_path']}")

    print(f"未读通知: {len(notice_items)}")
    for n in notice_items:
        print(f"- [{n['level'].upper()}] {n['title']}: {n['body']}")
    return 0


def _cmd_doctor(
    args: argparse.Namespace,
    data_dir: Path,
    output_dir: str | None,
    *,
    auth_factory: Callable[[Path], Any] | None = None,
) -> int:
    resolved_output = _resolve_output_dir(data_dir, output_dir, read_only=bool(args.read_only))
    manager = auth_factory(data_dir) if auth_factory is not None else None
    report = run_diagnostics(
        data_dir,
        resolved_output,
        probe_write=not args.read_only,
        auth_manager=manager,
    )
    if args.json:
        payload = report.to_dict()
        if args.bundle:
            payload["bundle"] = format_diagnostic_bundle(report)
        _emit_json(payload)
    elif args.bundle:
        print(format_diagnostic_bundle(report))
    else:
        print(f"诊断结论: {report.summary} (ok={report.ok})")
        for item in report.checks:
            hint = f" | 建议: {item.hint}" if item.hint else ""
            print(f"- [{item.status.upper()}] {item.label}: {item.summary}{hint}")
    return 0 if report.ok else 1


def _cmd_auth_status(
    args: argparse.Namespace,
    data_dir: Path,
    *,
    auth_factory: Callable[[Path], Any] | None = None,
) -> int:
    manager = (auth_factory or AuthManager)(data_dir)
    exists = manager.exists()
    acl = manager.acl_status() if exists else {"exists": False, "file_broad": None, "dir_broad": None, "principals": []}
    broad = bool(acl.get("file_broad") or acl.get("dir_broad"))
    if args.json:
        _emit_json({
            "ok": exists,
            "exists": exists,
            "acl_protected": (not broad) if exists else None,
            "file_broad": acl.get("file_broad"),
            "dir_broad": acl.get("dir_broad"),
            "principals": list(acl.get("principals") or []),
        })
    elif not exists:
        print("账号凭据: 缺失（请运行 auth import 导入）")
    elif broad:
        print("账号凭据: 已存在（警告：ACL 权限偏宽，建议重新导入以收紧权限）")
    else:
        print("账号凭据: 已存在（ACL 受保护）")
    return 0 if exists else 1


def _cmd_auth_import(
    args: argparse.Namespace,
    data_dir: Path,
    *,
    auth_factory: Callable[[Path], Any] | None = None,
) -> int:
    if args.stdin:
        raw_text = sys.stdin.read()
    else:
        raw_text = Path(args.file).read_text(encoding="utf-8-sig")

    refresh_token, api_key = parse_auth_input(raw_text)
    if auth_factory is not None:
        manager = auth_factory(data_dir)
    else:
        p_mode, p_url = _read_proxy_settings(data_dir, read_only=True)
        manager = AuthManager(data_dir, proxy_provider=lambda: (p_mode, p_url))
    manager.save(
        refresh_token=refresh_token,
        api_key=api_key,
        verify=not args.no_verify,
        force=args.force,
    )
    acl = manager.acl_status()
    broad = bool(acl.get("file_broad") or acl.get("dir_broad"))
    if args.json:
        _emit_json({
            "ok": True,
            "verified": not args.no_verify,
            "acl_protected": not broad,
        })
    else:
        acl_text = "受保护" if not broad else "警告：偏宽"
        verify_text = "已校验" if not args.no_verify else "未校验（离线）"
        print(f"凭据已安全保存（{verify_text}，ACL {acl_text}）")
    return 0


def _cmd_migrate_v1(args: argparse.Namespace, data_dir: Path) -> int:
    v1_root = Path(args.v1_root) if args.v1_root else _REPO_ROOT
    result = AppDB(data_dir).migrate_from_v1(v1_root)
    ok = not bool(result.get("auth_error"))
    if args.json:
        _emit_json({"ok": ok, **result})
    elif result.get("skipped"):
        print("V1 迁移已跳过（此前已完成）")
    else:
        settings_list = ", ".join(result.get("settings_migrated") or []) or "无"
        auth_state = "失败" if result.get("auth_error") else ("已迁移" if result.get("auth_migrated") else "无需迁移")
        print(f"V1 迁移完成: 凭据={auth_state} | 设置={settings_list}")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="recorder.cli", description="NATSLIVE V2 极薄运维 CLI")
    parser.add_argument("--data-dir", default=None, help="数据目录（默认 .natslive-data）")
    parser.add_argument("--output-dir", default=None, help="临时覆盖成片输出目录")
    parser.add_argument("--json", action="store_true", help="输出纯 JSON 到 stdout")

    sub = parser.add_subparsers(dest="command", required=True)

    p_rec = sub.add_parser("record", help="录入并执行单集录制任务")
    p_rec.add_argument("episode_ref", help="单集 ID 或 URL")
    p_rec.add_argument("--mode", choices=("auto", "live", "vod"), default="auto")
    p_rec.add_argument("--camera", choices=("main", "secondary", "both"), default="main")
    p_rec.add_argument("--quality", default=None)
    p_rec.add_argument("--container", choices=("mp4", "ts"), default=None)
    p_rec.add_argument("--max-runtime", type=int, default=None)
    p_rec.add_argument("--no-enrich", action="store_true", help="跳过公开页元数据补全")

    sub.add_parser("status", help="查看任务、成片与未读通知")

    p_doc = sub.add_parser("doctor", help="运行 4 项环境自检")
    p_doc.add_argument("--read-only", action="store_true", help="跳过输出目录写入探测")
    p_doc.add_argument("--bundle", action="store_true", help="输出脱敏排障包")

    p_auth = sub.add_parser("auth", help="账号凭据状态与导入")
    auth_sub = p_auth.add_subparsers(dest="auth_command", required=True)
    auth_sub.add_parser("status", help="检查凭据存在性与 ACL 状态")
    p_imp = auth_sub.add_parser("import", help="导入本地凭据 JSON")
    src_group = p_imp.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--file", default=None, help="凭据 JSON 文件路径")
    src_group.add_argument("--stdin", action="store_true", help="从标准输入读取凭据 JSON")
    p_imp.add_argument("--no-verify", action="store_true", help="离线保存不联网校验")
    p_imp.add_argument("--force", action="store_true", help="强制覆盖现有凭据")

    p_mig = sub.add_parser("migrate-v1", help="从旧版 V1 状态非破坏性迁移")
    p_mig.add_argument("--v1-root", default=None, help="V1 仓库根目录")

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    auth_factory: Callable[[Path], Any] | None = None,
    source_factory: Callable[[Any], Any] | None = None,
    orchestrator_factory: Callable[[AppDB, Any], Any] | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir) if args.data_dir else default_data_dir()

    try:
        if args.command == "record":
            return _cmd_record(
                args,
                data_dir,
                args.output_dir,
                auth_factory=auth_factory,
                source_factory=source_factory,
                orchestrator_factory=orchestrator_factory,
            )
        if args.command == "status":
            return _cmd_status(args, data_dir)
        if args.command == "doctor":
            return _cmd_doctor(args, data_dir, args.output_dir, auth_factory=auth_factory)
        if args.command == "auth":
            if args.auth_command == "status":
                return _cmd_auth_status(args, data_dir, auth_factory=auth_factory)
            return _cmd_auth_import(args, data_dir, auth_factory=auth_factory)
        if args.command == "migrate-v1":
            return _cmd_migrate_v1(args, data_dir)
        raise ValueError(f"unsupported command: {args.command}")
    except (ValueError, CredentialError, ProxyConfigError, OSError, RuntimeError, sqlite3.Error) as exc:
        _emit_error(str(exc), as_json=bool(args.json))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
