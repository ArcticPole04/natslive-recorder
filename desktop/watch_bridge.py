"""Layer-5 UI bridge for read-only local live watching (delegated from Window)."""
from __future__ import annotations

import logging
import time
from pathlib import Path

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

LOG = logging.getLogger(__name__)

from .core import camera_label, task_camera, task_episode_id
from .live_watch import (
    LiveWatchServer,
    WatchStream,
    discover_players,
    launch_external_player,
    stream_slug,
)


def build_watch_stream(win, tk: str, t, root: Path, folder: Path, *, active: bool) -> WatchStream:
    eid = task_episode_id(tk)
    ep = win.p.episodes.get(eid)
    title = ep.title if ep else eid
    cam = t.resolved_camera or task_camera(tk, t)
    return WatchStream(
        stream_id=stream_slug(tk),
        task_key=tk,
        episode_id=eid,
        title=title,
        camera=cam,
        camera_label=camera_label(tk, t),
        run_dir=folder,
        media_root=root,
        active=active,
    )


def refresh_watch_snapshot(win) -> list[WatchStream]:
    if win.offline and win.runtime is None:
        with win._watch_lock:
            win._watch_snapshot = []
            win._recent_watch_streams.clear()
        return []
    root = win._ledger_root()
    runtime = win.runtime
    if root is None or runtime is None:
        with win._watch_lock:
            win._watch_snapshot = []
        return []
    folders = getattr(runtime, "folders", None)
    if not isinstance(folders, dict):
        with win._watch_lock:
            win._watch_snapshot = []
        return []
    now_m = time.monotonic()
    active_streams: list[WatchStream] = []
    active_ids: set[str] = set()
    items = sorted(
        list(win.p.tasks.items()),
        key=lambda pair: (
            task_episode_id(pair[0]),
            0 if task_camera(pair[0], pair[1]) == "main" else 1,
            pair[0],
        ),
    )
    for tk, t in items:
        if t.phase != "live":
            continue
        folder = folders.get(tk)
        if not isinstance(folder, Path):
            continue
        ws = build_watch_stream(win, tk, t, root, folder, active=True)
        active_streams.append(ws)
        active_ids.add(ws.stream_id)

    # Snapshot prior ended candidates under lock, perform filesystem checks OUTSIDE lock.
    with win._watch_lock:
        prior = dict(win._recent_watch_streams)
    ended_candidates: list[tuple[str, WatchStream, float]] = []
    for sid, (cached, ended_at) in prior.items():
        if sid in active_ids:
            continue
        ts_ended = ended_at if ended_at is not None else now_m
        if (now_m - ts_ended) > win._watch_recent_ttl_s:
            continue
        if not cached.run_dir.is_dir():
            continue
        ended_candidates.append((sid, cached, ts_ended))
    ended_candidates.sort(key=lambda row: row[2], reverse=True)
    ended_candidates = ended_candidates[: win._watch_recent_cap]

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


def episode_live_watch_streams(win, eid: str) -> list[WatchStream]:
    if not eid or (win.offline and win.runtime is None):
        return []
    root = win._ledger_root()
    runtime = win.runtime
    if root is None or runtime is None:
        return []
    folders = getattr(runtime, "folders", None)
    if not isinstance(folders, dict):
        return []
    streams: list[WatchStream] = []
    for tk, t in win.p.episode_tasks(eid):
        if t.phase != "live":
            continue
        folder = folders.get(tk)
        if not isinstance(folder, Path):
            continue
        streams.append(build_watch_stream(win, tk, t, root, folder, active=True))
    return streams


def ensure_watch_server(win) -> LiveWatchServer | None:
    if win.offline and win.runtime is None:
        return None
    if win._watch_server is None or not win._watch_server.running:
        srv = LiveWatchServer(win._collect_watch_streams)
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
    if win.offline and win.runtime is None:
        return
    if not win.key:
        return
    ep_streams = win._episode_live_watch_streams(win.key)
    if not ep_streams:
        win.status.setText("当前场次没有正在进行的直播录制（回放补录请在下载完成后查看素材）。")
        return
    srv = win._ensure_watch_server()
    if srv is None:
        return
    win._refresh_watch_snapshot()
    players = discover_players()
    menu = W.QMenu(win)
    watch_url = srv.watch_page_url(episode_id=win.key)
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
            lambda _checked=False, items=tuple(ep_streams): win._open_external_watch(
                "vlc", list(items), srv, players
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
                lambda _checked=False, pk=player_kind, item=s: win._open_external_watch(
                    pk, [item], srv, players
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
            lambda _checked=False, u=ts_u, lbl=f"{s.camera_label} TS 实时流地址": win._copy_watch_url(u, lbl),
        )
        menu.addAction(
            f"复制 {s.camera_label} 回看流地址（HLS）",
            lambda _checked=False, u=hls_u, lbl=f"{s.camera_label} HLS 地址": win._copy_watch_url(u, lbl),
        )
    menu.exec(win.watch_btn.mapToGlobal(C.QPoint(0, 0)))
