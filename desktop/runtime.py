"""Single UI-thread dispatcher. Workers return inert data to a queue."""

from __future__ import annotations

import inspect
import queue
import shutil
import sqlite3
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path

import psutil

from recorder import cli
from recorder.credential import CredentialError, inspect_auth_file
from recorder.doctor import nearest_existing_dir

from .core import (
    Planner,
    Result,
    capacity,
    normalize_cfg_max_runtime_s,
    power_plan,
    task_camera,
    task_episode_id,
)
from .engine import record
from .source import details, fetch_with_meta, probe_episode_state
from .windows import Power

# TRANSIENT is intentionally excluded: transient network errors use normal 30s retry, not auth_error latch.
_AUTH_ERROR_KINDS = ("NEEDS_REAUTH", "INVALID_STATE", "PERMISSION_DENIED", "CLOCK_SKEW")
AUTH_ERROR_MESSAGES = {
    "NEEDS_REAUTH": "登录凭据已失效或被吊销，请点击「账号接入」重新授权；正在进行的录制不受影响直至切流",
    "INVALID_STATE": "尚未配置有效登录状态，请点击「账号接入」完成本地凭据配置",
    "PERMISSION_DENIED": "API 权限被拒绝（403），请点击「账号接入」核对 API Key 或网络环境",
    "CLOCK_SKEW": "本机系统时间偏差过大，请校准 Windows 系统时间后重试",
}
_AUTH_ERROR_MESSAGES = AUTH_ERROR_MESSAGES


def background(events: queue.Queue, topic: str, key: str, fn: Callable, *args) -> None:
    def work() -> None:
        # Preserve a terminal event even for an unexpected worker failure.
        event = (topic + "_error", key, "WorkerError")
        try:
            value = fn(*args)
        except CredentialError as error:
            # Must precede RuntimeError because CredentialError subclasses RuntimeError;
            # emit enum kind only (never error.detail) to prevent any secret echo.
            event = (topic + "_error", key, f"CredentialError:{error.kind.value}")
        except (
            OSError,
            RuntimeError,
            ValueError,
            LookupError,
            TypeError,
            AttributeError,
            OverflowError,
            sqlite3.Error,
            HTTPException,
            subprocess.SubprocessError,
        ) as error:
            event = (topic + "_error", key, type(error).__name__)
        else:
            event = (topic, key, value)
        finally:
            events.put(event)

    threading.Thread(
        target=work, name="desktop-" + topic, daemon=topic != "finish"
    ).start()


class Meter:
    def __init__(self, root: Path, max_concurrent: int = 2):
        self.root = root
        self.max_concurrent = max(1, min(32, int(max_concurrent)))
        self.last = None

    def measure(self, count: int) -> tuple[int, str]:
        now = time.monotonic()
        target = nearest_existing_dir(self.root)
        if target is None:
            raise FileNotFoundError(f"media_root_unavailable: {self.root}")
        free = shutil.disk_usage(target).free / 1024**3
        cpu = psutil.cpu_percent()
        mem = psutil.virtual_memory().percent
        net = psutil.net_io_counters(pernic=True)
        stats = psutil.net_if_stats()
        disks = psutil.disk_io_counters()
        written = disks.write_time if disks else 0
        speed = 0
        rx = 0
        busy = False
        if self.last:
            last, prev, old = self.last
            elapsed = max(0.1, now - last)
            busy = (written - old) > elapsed * 850
            for name, v in net.items():
                if (
                    name not in prev
                    or name not in stats
                    or not stats[name].isup
                    or stats[name].speed <= 0
                ):
                    continue
                rate = (v.bytes_recv - prev[name].bytes_recv) * 8 / elapsed / 1e6
                if rate > rx:
                    rx, speed = rate, stats[name].speed
        self.last = (now, net, written)
        if not speed:
            speed = max((n.speed for n in stats.values() if n.isup), default=0)
        n = min(self.max_concurrent, capacity(count, cpu, mem, free, rx, speed, busy))
        return n, f"CPU {cpu:.0f}%    接收 {rx:.1f} Mbps    剩余 {free:.1f} GB" + (
            "    暂缓新增" if n <= count else ""
        )


class Runtime:
    def __init__(
        self, p: Planner, cfg: dict, client: object, power: Power, meter: Meter
    ):
        self.p = p
        self.cfg = cfg
        self.client = client
        self.power = power
        self.meter = meter
        self.events = queue.Queue()
        self._deferred: deque[tuple[str, str, object]] = deque()
        self.running: dict[str, threading.Event] = {}
        self.pending = False
        self.next_fetch = 0
        self.next_info: dict[str, int] = {}
        self.info = ""
        self.sync = "正在同步节目表…"
        self.health = ""
        self.power_error = ""
        self.auth_error = ""
        self.closing = False
        self.folders: dict[str, Path] = {}
        self.live_alerts: dict[str, str] = {}
        self._task_saw_403: set[str] = set()
        self.task_started: dict[str, int] = {}
        self.schedule_truncated = False
        self._next_probe: dict[str, int] = {}
        self._probing: set[str] = set()
        self.last_update = 0
        self.request_at = 0
        self.missing: set[str] = set()
        self.next_meta = 0
        self.source_ids: list[str] = []
        self._reconcile_recovered_tasks()

    def _configured_max_concurrent(self) -> int | None:
        mc = getattr(self.p, "max_concurrent", None)
        if type(mc) is int and 1 <= mc <= 8:
            return mc
        cfg = self.cfg if isinstance(self.cfg, dict) else {}
        sup = cfg.get("supervisor")
        if isinstance(sup, dict) and "max_concurrent" in sup:
            raw = sup["max_concurrent"]
            value = raw if type(raw) is int else 2
            return max(1, min(32, value))
        meter_mc = getattr(self.meter, "max_concurrent", None)
        if type(meter_mc) is int:
            return max(1, min(32, meter_mc))
        return None

    def _effective_max_concurrent(self) -> int:
        mc = self._configured_max_concurrent()
        return 2 if mc is None else mc

    def _reconcile_recovered_tasks(self) -> None:
        if not any(
            t.pending_check_run and t.phase != "review"
            for t in self.p.tasks.values()
        ):
            return
        media_root = getattr(self.meter, "root", None)
        if media_root is None and isinstance(self.cfg, dict):
            media_root = cli._media_root(self.cfg)
        if media_root is None:
            return
        try:
            self.p.reconcile_recovered(media_root)
        except OSError:
            pass

    def _receive(self, now: int) -> None:
        while True:
            if self._deferred:
                event = self._deferred[0]
                from_queue = False
            else:
                try:
                    event = self.events.get_nowait()
                except queue.Empty:
                    return
                from_queue = True
            topic, k, value = event
            try:
                self._handle_event(topic, k, value, now)
            except OSError:
                if from_queue:
                    self._deferred.appendleft(event)
                raise
            if not from_queue:
                self._deferred.popleft()

    def _auth_updated_after(self, ts: float) -> bool:
        raw_path = (self.cfg or {}).get("paths", {}).get("auth_state")
        if not raw_path:
            return False
        p = Path(str(raw_path))
        if not p.is_absolute():
            p = cli.ROOT / p
        info = inspect_auth_file(p)
        updated = max(float(info.get("obtained_at") or 0.0), float(info.get("mtime") or 0.0))
        return updated > float(ts)

    @staticmethod
    def _parse_cred_kind(value: object) -> str:
        text = str(value or "")
        if text.startswith("CredentialError:"):
            return text.split(":", 1)[1]
        return ""

    def _handle_event(self, topic: str, k: str, value, now: int) -> None:
        if topic == "schedule":
            if not 0 <= now - self.request_at < 90:
                self.pending = False
                self.next_fetch = 0
                self.sync = "休眠或请求超时，重新确认开播状态…"
                return
            if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], dict):
                episodes, meta = value
                truncated = bool(meta.get("on_air_truncated") or meta.get("scheduled_truncated"))
            else:
                episodes = value
                truncated = False
            self.pending = True
            self.p.update(episodes, now, truncated=truncated)
            self.pending = False
            self.auth_error = ""
            self.schedule_truncated = truncated
            self.last_update = now
            self.source_ids = [e.eid for e in episodes]
            self.sync = "更新于 " + time.strftime("%H:%M:%S", time.localtime(now)) + (
                " · 列表已达上限，远期场次可能截断" if truncated else ""
            )
            self.next_fetch = now + 120
        elif topic == "schedule_error":
            self.pending = False
            kind = self._parse_cred_kind(value)
            if kind in _AUTH_ERROR_KINDS:
                if self._auth_updated_after(self.request_at):
                    self.next_fetch = now + 5
                    self.sync = "检测到新凭据，正在重新同步节目表…"
                else:
                    self.auth_error = kind
                    self.next_fetch = now + 600
                    self.sync = AUTH_ERROR_MESSAGES[kind]
            elif kind == "TRANSIENT":
                self.next_fetch = now + 30
                self.sync = "凭据刷新遇到临时网络错误，稍后自动重试"
            else:
                self.next_fetch = now + 30
                self.sync = f"同步失败（{value}）· 检查网络与 P1 配置，稍后自动重试"
        elif topic.startswith("info"):
            if topic == "info":
                self.p.annotate(k, value)
                self.next_info[k] = now + 3600
                self.missing.discard(k)
            else:
                self.next_info[k] = now + 300
                self.missing.add(k)
            self.info = ""
            self.next_meta = now + 1
        elif topic == "folder":
            self.p.note_run(k, value.name)
            self.folders[k] = value
        elif topic == "camera":
            if k in self.p.tasks and isinstance(value, str) and value:
                self.p.note_camera(k, value)
        elif topic == "rec_event":
            if isinstance(value, dict):
                parts = []
                att = int(value.get("attempt") or 0)
                if att > 1:
                    parts.append(f"第 {att} 次尝试")
                reason = str(value.get("reason") or value.get("error") or "").strip()
                http_s = value.get("http_status")
                if http_s == 403 or reason == "HTTP_403":
                    self._task_saw_403.add(k)
                if k in self._task_saw_403:
                    parts.append("HTTP 403")
                if reason and reason != "HTTP_403":
                    parts.append(reason[:48])
                if parts:
                    self.live_alerts[k] = " · ".join(parts)
        elif topic in ("probe_ep", "probe_ep_error"):
            self._probing.discard(k)
            self._next_probe[k] = now + 60
            if topic == "probe_ep" and value == "not_live":
                self.p.confirm_not_live(k, now)
            elif topic == "probe_ep" and value == "live":
                self.p.air.add(k)
        elif topic in ("finish", "finish_error"):
            if topic == "finish_error":
                kind = self._parse_cred_kind(value)
                if kind in _AUTH_ERROR_KINDS:
                    ref_ts = self.task_started.get(k, self.request_at)
                    if not self._auth_updated_after(ref_ts):
                        self.auth_error = kind
                    value = Result("FATAL", AUTH_ERROR_MESSAGES[kind])
                else:
                    value = Result("FATAL", f"无法录制（{value}），请检查配置和磁盘")
            folder = self.folders.get(k)
            self.p.finish(k, value, now, folder=folder.name if folder else "")
            self.running.pop(k, None)
            self.folders.pop(k, None)
            self.live_alerts.pop(k, None)
            self._task_saw_403.discard(k)
            self.task_started.pop(k, None)

    def step(self, now: int) -> None:
        self._receive(now)
        if self.closing:
            return
        p = self.p
        due = [
            p.episodes[task_episode_id(k)].start if t.phase == "wait" else t.after
            for k, t in p.tasks.items()
            if t.phase in ("wait", "backup")
        ]
        hold, arm = power_plan(due, bool(self.running), p.stay, now)
        try:
            self.power.apply(hold, arm)
            self.power_error = ""
        except OSError:
            self.power_error = "无法请求唤醒，请让电脑保持运行"
        near = any(
            t.phase == "wait" and p.episodes[task_episode_id(k)].start <= now + 600
            for k, t in p.tasks.items()
        )
        if not self.pending and (
            now >= self.next_fetch
            or (
                near
                and self.last_update
                and now - self.last_update >= 8
                and self.next_fetch == self.last_update + 120
            )
        ):
            self.pending = True
            self.request_at = now
            background(self.events, "schedule", "", fetch_with_meta, self.client)
        if self.schedule_truncated and self.client is not None:
            for k, t in p.tasks.items():
                eid = task_episode_id(k)
                e = p.episodes.get(eid)
                if (
                    e is not None
                    and t.phase == "wait"
                    and eid not in p.air
                    and eid not in p.upcoming
                    and now > e.end + 60
                    and eid not in self._probing
                    and self._next_probe.get(eid, 0) <= now
                ):
                    self._probing.add(eid)
                    background(self.events, "probe_ep", eid, probe_episode_state, self.client, e.gid)
                    break
        if not self.info and now >= self.next_meta:
            for k in self.source_ids:
                if self.next_info.get(k, 0) <= now:
                    self.info = k
                    background(self.events, "info", k, details, k)
                    break
        configured_mc = self._configured_max_concurrent()
        if configured_mc is not None and hasattr(self.meter, "max_concurrent"):
            self.meter.max_concurrent = configured_mc
        try:
            slots, self.health = self.meter.measure(len(self.running))
        except FileNotFoundError as exc:
            slots = 0
            if "media_root_unavailable" in str(exc):
                self.health = "媒体目录所在磁盘或路径不可用，已暂停新增任务"
            else:
                self.health = "无法读取资源或媒体目录，已暂停新增任务"
        except (OSError, psutil.Error, RuntimeError, NotImplementedError):
            slots = 0
            self.health = "无法读取资源或媒体目录，已暂停新增任务"
        if configured_mc is not None:
            slots = min(slots, configured_mc)
        self._reconcile_recovered_tasks()
        for kind, k in p.tick(now, slots):
            if kind == "stop":
                if k in self.running:
                    self.running[k].set()
                continue
            stop = threading.Event()
            self.running[k] = stop
            self.task_started[k] = now
            eff_quality = p.effective_quality(p.tasks[k])
            eff_max_runtime_s = p.effective_max_runtime_s(p.tasks[k])

            def notify(path: Path, key: str = k) -> None:
                self.events.put(("folder", key, path))

            def on_rec_event(summary: dict, key: str = k) -> None:
                self.events.put(("rec_event", key, summary))

            def on_camera(resolved: str, key: str = k) -> None:
                self.events.put(("camera", key, resolved))

            def _effective_cfg(max_runtime_s=eff_max_runtime_s) -> dict:
                base = dict(self.cfg) if isinstance(self.cfg, dict) else {}
                raw_sup = base.get("supervisor")
                sup = dict(raw_sup) if isinstance(raw_sup, dict) else {}
                threads = getattr(self.p, "download_threads", None)
                if type(threads) is int and 1 <= threads <= 10:
                    sup["streamlink_segment_threads"] = threads
                    sup["n_m3u8dl_thread_count"] = threads
                eff_mc = self._configured_max_concurrent()
                if eff_mc is not None:
                    sup["max_concurrent"] = eff_mc
                if max_runtime_s is not None:
                    sup["max_runtime_s"] = max_runtime_s
                elif "max_runtime_s" in sup:
                    sup["max_runtime_s"] = normalize_cfg_max_runtime_s(
                        sup["max_runtime_s"]
                    )
                base["supervisor"] = sup
                return base

            effective_cfg = _effective_cfg()
            eid = task_episode_id(k)
            cam = task_camera(k, p.tasks[k])

            def _run_record(
                ep=p.episodes[eid],
                rk=kind,
                sl=slots,
                st=stop,
                cf=effective_cfg,
                cl=self.client,
                nt=notify,
                ev=on_rec_event,
                cm=cam,
                oc=on_camera,
                q=eff_quality,
                mr=eff_max_runtime_s,
            ):
                target_fn = (
                    record.side_effect
                    if callable(getattr(record, "side_effect", None))
                    else record
                )
                params = inspect.signature(target_fn).parameters
                has_varkw = any(
                    param.kind == inspect.Parameter.VAR_KEYWORD
                    for param in params.values()
                )
                if cm != "main" and not ("camera" in params or has_varkw):
                    raise RuntimeError("RECORD_BACKEND_NO_CAMERA_SUPPORT")
                kwargs: dict[str, object] = {}
                if "on_event" in params or has_varkw:
                    kwargs["on_event"] = ev
                if "camera" in params or has_varkw:
                    kwargs["camera"] = cm
                if "on_camera" in params or has_varkw:
                    kwargs["on_camera"] = oc
                if "quality" in params or has_varkw:
                    kwargs["quality"] = q
                if mr is not None and ("max_runtime_s" in params or has_varkw):
                    kwargs["max_runtime_s"] = mr
                return record(ep, rk, sl, st, cf, cl, nt, **kwargs)

            background(self.events, "finish", k, _run_record)

    def shutdown(self) -> None:
        if self.closing:
            return
        self.closing = True
        for event in self.running.values():
            event.set()
        self.power.close()


def production(p: Planner) -> Runtime:
    cfg = cli.load_config(cli.ROOT / "recorder" / "config.toml")
    client = cli.make_source(cfg, cli.make_tokens(cfg))
    if type(p.max_concurrent) is int and 1 <= p.max_concurrent <= 8:
        max_c = p.max_concurrent
    else:
        raw_mc = cfg.get("supervisor", {}).get("max_concurrent", 2)
        max_c = max(1, min(32, raw_mc)) if type(raw_mc) is int else 2
    return Runtime(p, cfg, client, Power(), Meter(cli._media_root(cfg), max_concurrent=max_c))
