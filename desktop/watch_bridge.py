"""Layer-5 UI bridge for read-only local live watching (V2 duck-typed over DesktopBackend)."""
from __future__ import annotations

import logging
import time
from pathlib import Path

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from . import theme
from .live_watch import (
    LiveWatchServer,
    WatchStream,
    discover_players,
    launch_external_player,
    stream_slug,
)

LOG = logging.getLogger(__name__)


def build_v2_watch_stream(view: object, *, active: bool = True) -> WatchStream:
    """Convert a V2 ActiveJobView-like object into a LiveWatchServer WatchStream."""
    eid = str(view.eid)
    camera = str(getattr(view, "camera", "main") or "main")
    task_key = eid if camera == "main" else f"{eid}::{camera}"
    staging_file = Path(view.staging_path)
    media_root = Path(view.output_dir)
    title = str(getattr(view, "title", "") or eid)
    camera_label = "主机位" if camera == "main" else "副机位"
    segment_index = getattr(view, "segment_index", None)
    run_token = str(getattr(view, "run_token", "") or "")
    return WatchStream(
        stream_id=stream_slug(task_key),
        task_key=task_key,
        episode_id=eid,
        title=title,
        camera=camera,
        camera_label=camera_label,
        run_dir=staging_file.parent,
        media_root=media_root,
        active=active,
        staging_file=staging_file,
        segment_index=segment_index,
        run_token=run_token,
    )


def _backend_active_views(win) -> list[object]:
    backend = getattr(win, "backend", None)
    if backend is None:
        return []
    fn = getattr(backend, "active_streams", None)
    if not callable(fn):
        return []
    try:
        views = fn()
    except Exception:
        LOG.warning("backend.active_streams() failed", exc_info=True)
        return []
    return list(views or ())


def refresh_watch_snapshot(win, *, views: list[object] | None = None) -> list[WatchStream]:
    views = _backend_active_views(win) if views is None else list(views)
    if getattr(win, "offline", False) and not views:
        with win._watch_lock:
            win._watch_snapshot = []
            win._recent_watch_streams.clear()
        return []
    views.sort(
        key=lambda v: (
            str(getattr(v, "eid", "")),
            0 if str(getattr(v, "camera", "main")) == "main" else 1,
            str(getattr(v, "camera", "")),
        )
    )

    now_m = time.monotonic()
    active_streams: list[WatchStream] = []
    active_ids: set[str] = set()
    for view in views:
        ws = build_v2_watch_stream(view, active=True)
        active_streams.append(ws)
        active_ids.add(ws.stream_id)

    # Snapshot prior ended candidates under lock, perform filesystem checks OUTSIDE lock.
    with win._watch_lock:
        prior = dict(win._recent_watch_streams)
    ttl_s = float(getattr(win, "_watch_recent_ttl_s", 120.0))
    cap = int(getattr(win, "_watch_recent_cap", 8))
    ended_candidates: list[tuple[str, WatchStream, float]] = []
    for sid, (cached, ended_at) in prior.items():
        if sid in active_ids:
            continue
        ts_ended = ended_at if ended_at is not None else now_m
        if (now_m - ts_ended) > ttl_s:
            continue
        if cached.staging_file is not None:
            if not cached.staging_file.is_file():
                continue
        elif not cached.run_dir.is_dir():
            continue
        ended_candidates.append((sid, cached, ts_ended))
    ended_candidates.sort(key=lambda row: row[2], reverse=True)
    ended_candidates = ended_candidates[:cap]

    next_recent: dict[str, tuple[WatchStream, float | None]] = {}
    out: list[WatchStream] = list(active_streams)
    for ws in active_streams:
        next_recent[ws.stream_id] = (ws, None)
    for sid, cached, ts_ended in ended_candidates:
        ended_ws = WatchStream(
            stream_id=cached.stream_id,
            task_key=cached.task_key,
            episode_id=cached.episode_id,
            title=cached.title,
            camera=cached.camera,
            camera_label=cached.camera_label,
            run_dir=cached.run_dir,
            media_root=cached.media_root,
            active=False,
            staging_file=cached.staging_file,
            segment_index=cached.segment_index,
            run_token=cached.run_token,
        )
        next_recent[sid] = (ended_ws, ts_ended)
        out.append(ended_ws)

    with win._watch_lock:
        win._recent_watch_streams = next_recent
        win._watch_snapshot = out

    srv = win._watch_server
    if srv is not None:
        valid_runs: set[str] = set()
        for ws in out:
            try:
                valid_runs.add(str(ws.run_dir.resolve()))
            except OSError:
                continue
        srv.cache.prune(valid_runs)
    return list(out)


def collect_watch_streams(win) -> list[WatchStream]:
    with win._watch_lock:
        return list(win._watch_snapshot)


def episode_live_watch_streams(
    win, eid: str, *, views: list[object] | None = None
) -> list[WatchStream]:
    if not eid:
        return []
    views = _backend_active_views(win) if views is None else list(views)
    if not views:
        return []
    streams: list[WatchStream] = []
    for view in views:
        if str(getattr(view, "eid", "")) != str(eid):
            continue
        streams.append(build_v2_watch_stream(view, active=True))
    streams.sort(key=lambda s: (0 if s.camera == "main" else 1, s.camera))
    return streams


def ensure_watch_server(win) -> LiveWatchServer | None:
    if getattr(win, "offline", False) and not _backend_active_views(win):
        return None
    if win._watch_server is None or not win._watch_server.running:
        srv = LiveWatchServer(lambda: collect_watch_streams(win))
        srv.start()
        win._watch_server = srv
    return win._watch_server


def stop_watch_server(win) -> None:
    srv = win._watch_server
    win._watch_server = None
    with win._watch_lock:
        win._watch_snapshot = []
        win._recent_watch_streams.clear()
    if srv is not None:
        srv.stop()


def open_external_watch(
    win,
    player_kind: str,
    streams: list[WatchStream],
    srv: LiveWatchServer,
    players: dict[str, Path],
) -> None:
    dual = len(streams) > 1
    try:
        for idx, s in enumerate(streams):
            launch_external_player(
                player_kind,
                srv.ts_url(s.stream_id, from_mode="live"),
                title=f"{s.camera_label} · {s.title}",
                muted=dual and idx > 0,
                new_instance=dual,
                players=players,
            )
        if dual:
            win.status.setText(f"已用 {player_kind} 打开双机位实时流（副机位默认静音防回声）。")
        else:
            win.status.setText(f"已用 {player_kind} 打开 {streams[0].camera_label} 实时流。")
    except (OSError, ValueError) as exc:
        win.status.setText(f"无法启动外部播放器（{player_kind}）：{exc}")


def copy_watch_url(win, url: str, label_text: str) -> None:
    cb = W.QApplication.clipboard()
    if cb is not None:
        cb.setText(url)
    win.status.setText(f"已复制 {label_text}（仅限本机 127.0.0.1 访问）。")


def open_watch_live_menu(win) -> None:
    if getattr(win, "offline", False) and not _backend_active_views(win):
        return
    if not win.key:
        return
    ep_streams = episode_live_watch_streams(win, win.key)
    if not ep_streams:
        win.status.setText("当前场次没有正在进行的直播录制（回放补录请在下载完成后查看素材）。")
        return
    srv = ensure_watch_server(win)
    if srv is None:
        return
    refresh_watch_snapshot(win)
    players = discover_players()
    menu = W.QMenu(win)
    watch_url = srv.watch_page_url(episode_id=win.key, theme_mode=theme.current_mode())

    def _open_watch_browser(url: str) -> None:
        if G.QDesktopServices.openUrl(C.QUrl(url)) is False:
            LOG.warning("QDesktopServices.openUrl failed for local watch URL")
            win.status.setText("无法自动打开浏览器，可选择下方「复制地址」手动访问。")

    menu.addAction(
        "浏览器实时观看（双屏 / 画中画 / 拖动回看）",
        lambda _checked=False, url=watch_url: _open_watch_browser(url),
    )
    menu.addSeparator()
    if len(ep_streams) > 1 and "vlc" in players:
        menu.addAction(
            "VLC 双窗口同时打开双机位（副机位静音）",
            lambda _checked=False, items=tuple(ep_streams): open_external_watch(
                win, "vlc", list(items), srv, players
            ),
        )
    any_ext = False
    for player_kind, player_title in (("vlc", "VLC"), ("ffplay", "ffplay"), ("mpv", "mpv")):
        if player_kind not in players:
            continue
        any_ext = True
        for s in ep_streams:
            menu.addAction(
                f"{player_title} 打开 {s.camera_label}（低延迟实时流）",
                lambda _checked=False, pk=player_kind, item=s: open_external_watch(
                    win, pk, [item], srv, players
                ),
            )
    if not any_ext:
        hint = menu.addAction("未检测到 VLC / ffplay / mpv（可复制下方地址）")
        hint.setEnabled(False)
    menu.addSeparator()
    for s in ep_streams:
        ts_u = srv.ts_url(s.stream_id, from_mode="live")
        hls_u = srv.hls_url(s.stream_id)
        menu.addAction(
            f"复制 {s.camera_label} 实时流地址（TS）",
            lambda _checked=False, u=ts_u, lbl=f"{s.camera_label} TS 实时流地址": copy_watch_url(win, u, lbl),
        )
        menu.addAction(
            f"复制 {s.camera_label} 回看流地址（HLS）",
            lambda _checked=False, u=hls_u, lbl=f"{s.camera_label} HLS 地址": copy_watch_url(win, u, lbl),
        )
    menu.exec(win.watch_btn.mapToGlobal(C.QPoint(0, 0)))
