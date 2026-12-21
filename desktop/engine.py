"""Record one explicitly booked target through the existing P1 ledger."""

from __future__ import annotations

import base64
import threading
from pathlib import Path

from recorder import cli
from recorder.ledger import Busy

from .core import Episode, Result


def translate(report: dict, cancelled: bool) -> Result:
    state = report["status"]
    codes = set(report.get("reasons", []))
    if state not in ("VERIFIED", "ALREADY_COMPLETE"):
        if cancelled:
            state = "INTERRUPTED"
        elif state == "PARTIAL" and not codes.intersection(
            {
                "COVERAGE_GAP",
                "BACKEND_INCOMPLETE",
                "NO_PRODUCT",
                "DURATION_MISMATCH",
                "DECODE_FAILED",
            }
        ):
            state = "UNKNOWN"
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
) -> Result:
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
        if str(cli.numeric_episode(target)) != ep.eid:
            raise ValueError("场次不一致")

    def started(sup):
        sup.stop_event = cancel
        if progress is not None:
            progress(Path(sup.out_dir))

    try:
        response = cli.record(
            settings,
            kind,
            target,
            client=client,
            on_start=started,
            on_event=on_event,
            quality="best",
            preferred="main",
        )
    except Busy:
        return Result("BUSY", "正在使用录制资源")
    return translate(response["verify"], cancel.is_set())
