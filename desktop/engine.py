"""Record one explicitly booked target through the existing P1 ledger."""

from __future__ import annotations

import base64
import re
import threading
from pathlib import Path

from recorder import service
from recorder.ledger import Busy

from .core import (
    SECONDARY_CAMERA,
    Episode,
    Result,
    validate_max_runtime_s,
    validate_quality,
)

_CAMERA_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")


def _resolve_secondary_camera(
    source: object, kind: str, ep: Episode, target: str
) -> tuple[str | None, Result | None]:
    if kind == "live":
        if not hasattr(source, "list_live_cameras"):
            return None, Result("FATAL", "当前来源不支持副机位探测")
        cameras = source.list_live_cameras(int(ep.eid))
    else:
        if not hasattr(source, "list_archive_cameras"):
            return None, Result("FATAL", "当前来源不支持副机位探测")
        try:
            cameras = source.list_archive_cameras(target)
        except RuntimeError as exc:
            if str(exc) == "STREAM_TARGET_NOT_FOUND":
                return None, Result("FATAL", "未找到可识别机位 · STREAM_TARGET_NOT_FOUND")
            raise
    recognized = [
        c
        for c in (cameras or ())
        if isinstance(c, str) and c != "unknown" and _CAMERA_RE.fullmatch(c)
    ]
    if kind == "vod" and not cameras:
        return None, Result("ARCHIVE_NOT_READY", "回放暂未上架，稍后将自动重试")
    if not recognized:
        return None, Result("FATAL", "未找到可识别机位 · STREAM_TARGET_NOT_FOUND")
    others = [c for c in recognized if c != "main"]
    if not others:
        return None, Result("NO_CAMERA", "本场未提供副机位")
    if "sub" in others:
        return "sub", None
    if "second" in others:
        return "second", None
    return others[0], None


def translate(report: dict, cancelled: bool, *, camera: str | None = None) -> Result:
    state = report["status"]
    codes = set(report.get("reasons", []))
    if state not in ("VERIFIED", "ALREADY_COMPLETE") and cancelled:
        state = "INTERRUPTED"
    if state == "FATAL" and not cancelled and report.get("mode") == "vod":
        if "ARCHIVE_NOT_READY" in codes and codes <= {
            "ARCHIVE_NOT_READY",
            "NO_PRODUCT",
        }:
            return Result(
                "ARCHIVE_NOT_READY",
                "回放暂未上架或暂不可用，稍后将自动重试",
                "",
                report.get("run_id", ""),
            )
        resolved_camera = (
            camera
            if camera is not None
            else (report.get("request") or {}).get("camera")
        )
        if (
            "STREAM_TARGET_NOT_FOUND" in codes
            and codes <= {"STREAM_TARGET_NOT_FOUND", "NO_PRODUCT"}
            and isinstance(resolved_camera, str)
            and resolved_camera
            and resolved_camera != "main"
        ):
            return Result(
                "NO_CAMERA",
                "本场未提供副机位",
                "",
                report.get("run_id", ""),
            )
    msg = {
        "UNKNOWN": "证据不足，无法确认录全",
        "INTERRUPTED": "任务中断",
        "PARTIAL": "片段缺失或录制未完成",
        "FATAL": "未生成可用文件",
        "VERIFIED": "归档已核验",
        "ALREADY_COMPLETE": "已有归档已复核",
    }.get(state, "录制异常")
    code = ", ".join(sorted(codes))[:160]
    return Result(
        state,
        msg + (" · " + code if code else ""),
        str(report.get("product") or ""),
        report.get("run_id", ""),
    )


def record(
    ep: Episode,
    kind: str,
    limit: int,
    cancel: threading.Event,
    cfg: dict,
    client: object = None,
    progress=None,
    on_event=None,
    *,
    camera: str = "main",
    on_camera=None,
    quality: str = "best",
    max_runtime_s: int | float | None = None,
) -> Result:
    quality = validate_quality(quality)
    max_runtime_s = validate_max_runtime_s(max_runtime_s, allow_none=True)
    if cancel.is_set():
        return Result("INTERRUPTED", "已停止")
    cfg_limit = int(cfg.get("supervisor", {}).get("max_concurrent", 2))
    effective_limit = max(1, min(cfg_limit, max(1, int(limit))))
    settings = {
        **cfg,
        "supervisor": {
            **cfg.get("supervisor", {}),
            "max_concurrent": effective_limit,
        },
    }
    target = ep.eid
    if kind == "vod":
        target = (
            ep.gid
            if ep.gid and not ep.gid.isdecimal()
            else base64.b64encode(f"Episode-{ep.eid}".encode()).decode().rstrip("=")
        )
        if str(service.numeric_episode(target)) != ep.eid:
            raise ValueError("场次不一致")

    preferred = (camera or "main").strip().casefold().replace("_", "-")
    if not _CAMERA_RE.fullmatch(preferred):
        raise ValueError("无效机位")
    source = client
    if preferred == SECONDARY_CAMERA:
        source = client or service.make_source(settings, service.make_tokens(settings))
        resolved, early = _resolve_secondary_camera(source, kind, ep, target)
        if early is not None:
            return early
        preferred = str(resolved)
        if on_camera is not None:
            try:
                on_camera(preferred)
            except Exception:
                pass

    def started(sup):
        sup.stop_event = cancel
        if progress is not None:
            progress(Path(sup.out_dir))

    try:
        response = service.record(
            settings,
            kind,
            target,
            client=source,
            on_start=started,
            on_event=on_event,
            quality=quality,
            max_runtime_s=max_runtime_s,
            preferred=preferred,
        )
    except Busy:
        return Result("BUSY", "正在使用录制资源")
    return translate(response["verify"], cancel.is_set(), camera=preferred)
