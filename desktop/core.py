"""Single-writer reservation state machine; the P1 ledger owns media verdicts."""

from __future__ import annotations

import copy
import ctypes
import functools
import json
import os
import time
import unicodedata
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from uuid import uuid4


class PlanRecoveryRequired(OSError):
    """Raised when a damaged plan file must be preserved before any new write."""


def _atomic(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        state = self._snapshot_state()
        try:
            return method(self, *args, **kwargs)
        except OSError:
            self._restore_state(state)
            raise

    return wrapper


@dataclass(frozen=True)
class Episode:
    eid: str
    title: str
    series: str
    cast: str
    description: str
    start: int
    end: int
    gid: str = ""
    live: bool = False


@dataclass(frozen=True)
class Result:
    state: str
    detail: str = ""
    file: str = ""
    run: str = ""


@dataclass
class Task:
    important: bool = False
    replay: str = "unknown"
    phase: str = "wait"
    detail: str = ""
    files: list[str] = field(default_factory=list)
    runs: list[str] = field(default_factory=list)
    after: int = 0
    retries: int = 0
    broken: bool = False
    stopping: str = ""
    started: int = 0
    manual_replay: bool = False
    version: int = 0


STATUS = {
    "wait": "已预约",
    "live": "录制中",
    "vod": "补录中",
    "backup": "等待回放",
    "review": "待确认",
    "done": "已核验",
    "failed": "未完成",
    "cancelled": "已取消",
}
PENDING = {"wait", "backup", "live", "vod"}
ACTIVE = {"live", "vod"}


def normalized(value: str) -> str:
    text = "".join(unicodedata.normalize("NFKC", value).casefold().split())
    if os.name == "nt" and text:
        out = ctypes.create_unicode_buffer(len(text) * 3 + 2)
        if ctypes.windll.kernel32.LCMapStringW(
            0x804, 0x02000000, text, -1, out, len(out)
        ):
            text = out.value
    return text.translate(
        str.maketrans("島嶋藪澤櫻邊廣齋齊龍惠葉", "岛岛薮泽樱边广斋齐龙惠叶")
    )


def match(ep: Episode, query: str) -> str:
    q = normalized(query)
    if not q:
        return ""
    if q in normalized(ep.cast):
        return "cast"
    if any(q in normalized(x) for x in (ep.title, ep.series, ep.description)):
        return "mention"
    return ""


def capacity(
    active: int,
    cpu: float,
    memory: float,
    free_gb: float,
    rx_mbps: float,
    link_mbps: float,
    busy: bool = False,
) -> int:
    """Admit one extra capture at a time, retaining at least 2 GiB per stream."""
    if free_gb < 2 or memory >= 97:
        return 0
    if busy or cpu >= 82 or memory >= 85 or free_gb < 2 * (active + 1):
        return active
    if link_mbps <= 0:
        return max(1, active)
    if rx_mbps + 8 > link_mbps * 0.85:
        return active
    return active + 1


def power_plan(
    due: list[int], working: bool, stay: bool, now: int
) -> tuple[bool, int | None]:
    if working or (due and (stay or min(due) <= now + 300)):
        return True, None
    return False, min(due) - 300 if due else None


class Planner:
    def __init__(self, path: Path):
        self.path = path
        self.episodes: dict[str, Episode] = {}
        self.tasks: dict[str, Task] = {}
        self.follows: list[str] = []
        self.notices: list[dict] = []
        self.seen: set[str] = set()
        self.stay = False
        self.tip = False
        self.fresh = 0
        self.air: set[str] = set()
        self.upcoming: set[str] = set()
        self.recovering: set[str] = set()
        self._last = ""
        self.recovery_needed = False
        self.plan_error = ""
        self.recovery_backup: Path | None = None
        self.startup_error = ""
        self.schedule_truncated = False
        self._confirmed_not_live: dict[str, int] = {}
        raw_text: str | None = None
        if path.exists():
            try:
                raw_text = path.read_text(encoding="utf-8")
                data = json.loads(raw_text)
                if not isinstance(data, dict):
                    raise ValueError("plan root must be a JSON object")
                episodes = {k: Episode(**v) for k, v in data.get("episodes", {}).items()}
                tasks = {k: Task(**v) for k, v in data.get("tasks", {}).items()}
                follows = data.get("follows", [])
                notices = data.get("notices", [])
                seen = set(data.get("seen", []))
                if not isinstance(follows, list) or not isinstance(notices, list):
                    raise ValueError("follows/notices must be lists")
                stay = data.get("stay", False)
                tip = data.get("tip", False)
            except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError) as exc:
                self.recovery_needed = True
                self.plan_error = f"{type(exc).__name__}: {exc}"[:200]
                return
            self.episodes = episodes
            self.tasks = tasks
            self.follows = follows
            self.notices = notices
            self.seen = seen
            self.stay = stay
            self.tip = tip
        changed = False
        for t in self.tasks.values():
            if t.phase in ACTIVE:
                t.broken = True
                t.phase = (
                    "cancelled"
                    if t.stopping.startswith("cancel")
                    else ("wait" if t.phase == "live" else "backup")
                )
                t.detail = "上次运行中断，等待重新确认开播状态"
                t.stopping = ""
                changed = True
        # Recovery is not a new replay request. A fresh schedule must decide
        # whether the live reservation is still actionable before any VOD starts.
        self.recovering = {k for k, task in self.tasks.items() if task.phase == "backup"}
        if raw_text is None:
            self.save()
        elif changed:
            try:
                self.save()
            except OSError as exc:
                self.startup_error = f"{type(exc).__name__}: 无法写入预约计划"
                self._last = raw_text
        else:
            self._last = raw_text

    def _state_text(self) -> str:
        return json.dumps(
            {
                "episodes": self.episodes,
                "tasks": self.tasks,
                "follows": self.follows,
                "notices": self.notices,
                "seen": sorted(self.seen),
                "stay": self.stay,
                "tip": self.tip,
            },
            default=asdict,
            ensure_ascii=False,
        )

    def save(self) -> None:
        if self.recovery_needed:
            raise PlanRecoveryRequired("预约计划文件损坏，请先备份原文件并新建预约后再保存")
        text = self._state_text()
        if self._last == text:
            return
        self.path.parent.mkdir(exist_ok=True, parents=True)
        tmp = self.path.with_suffix(".new")
        try:
            with tmp.open("w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise
        self._last = text

    def _snapshot_state(self) -> dict:
        return {
            "episodes": copy.deepcopy(self.episodes),
            "tasks": copy.deepcopy(self.tasks),
            "follows": copy.deepcopy(self.follows),
            "notices": copy.deepcopy(self.notices),
            "seen": set(self.seen),
            "stay": self.stay,
            "tip": self.tip,
            "fresh": self.fresh,
            "air": set(self.air),
            "upcoming": set(self.upcoming),
            "recovering": set(self.recovering),
            "_last": self._last,
        }

    def _restore_state(self, state: dict) -> None:
        self.episodes.clear()
        self.episodes.update(state["episodes"])
        saved_tasks = state["tasks"]
        for k in list(self.tasks):
            if k not in saved_tasks:
                del self.tasks[k]
        for k, saved in saved_tasks.items():
            current = self.tasks.get(k)
            if current is None:
                self.tasks[k] = saved
                continue
            for name in Task.__dataclass_fields__:
                setattr(current, name, copy.deepcopy(getattr(saved, name)))
        self.follows[:] = state["follows"]
        self.notices[:] = state["notices"]
        self.seen.clear()
        self.seen.update(state["seen"])
        self.stay = state["stay"]
        self.tip = state["tip"]
        self.fresh = state["fresh"]
        self.air.clear()
        self.air.update(state["air"])
        self.upcoming.clear()
        self.upcoming.update(state["upcoming"])
        self.recovering.clear()
        self.recovering.update(state["recovering"])
        self._last = state["_last"]

    def backup_corrupt_plan(self) -> Path | None:
        if not self.recovery_needed:
            raise PlanRecoveryRequired("预约计划文件不需要恢复")
        backup = self.recovery_backup if (self.recovery_backup and self.recovery_backup.exists()) else None
        if self.path.exists():
            base = self.path.with_name(
                self.path.name + ".corrupt-" + time.strftime("%Y%m%d-%H%M%S")
            )
            backup = base
            n = 1
            while backup.exists():
                backup = base.with_name(f"{base.name}-{n}")
                n += 1
            os.replace(self.path, backup)
        self.recovery_backup = backup
        self.recovery_needed = False
        self.plan_error = ""
        self._last = ""
        try:
            self.save()
        except OSError:
            self.recovery_needed = True
            raise
        return backup

    @_atomic
    def update_settings(self, stay: bool, follows: list[str]) -> None:
        self.stay = stay
        self.follows = list(follows)
        self.save()

    @_atomic
    def note_run(self, k: str, name: str) -> None:
        t = self.tasks[k]
        if name not in t.runs:
            t.runs.append(name)
            self.save()

    def notify(self, k: str, title: str, body: str) -> None:
        self.notices.insert(
            0,
            {"id": uuid4().hex, "eid": k, "title": title, "body": body, "read": False},
        )
        self.notices = self.notices[:500]

    @_atomic
    def read_all(self) -> None:
        for n in self.notices:
            n["read"] = True
        self.save()

    @_atomic
    def follow(self, name: str) -> None:
        name = name.strip()
        if name and normalized(name) not in {normalized(n) for n in self.follows}:
            self.follows.append(name)
            for e in self.episodes.values():
                self._notice(e)
            self.save()

    @_atomic
    def unfollow(self, name: str) -> None:
        self.follows.remove(name)
        self.save()

    def _notice(self, e: Episode) -> None:
        for name in self.follows:
            kind = match(e, name)
            key = f"{e.eid}:{normalized(name)}"
            if not kind or key in self.seen:
                continue
            self.seen.add(key)
            title = ("出演名单 · " if kind == "cast" else "待确认 · 疑似出演 · ") + name
            body = "\n".join(
                x
                for x in (
                    e.series,
                    e.title,
                    e.cast,
                    e.description if kind == "mention" else "",
                )
                if x
            )
            self.notify(e.eid, title, body)

    def confirm_not_live(self, k: str, now: int) -> None:
        """Record single-episode probe confirmation ('not_live'); never overrides time guard."""
        self._confirmed_not_live[k] = int(now)

    @_atomic
    def update(self, episodes: list[Episode], now: int, *, truncated: bool = False) -> None:
        self.fresh = now
        self.schedule_truncated = bool(truncated)
        self.air = {e.eid for e in episodes if e.live}
        self.upcoming = {e.eid for e in episodes if not e.live}
        for k in self.air | self.upcoming:
            self._confirmed_not_live.pop(k, None)
        for k, old in list(self.episodes.items()):
            if old.live and k not in self.air:
                self.episodes[k] = replace(old, live=False)
            if k not in self.tasks and old.end < now - 86400 and k not in self.air:
                self.episodes.pop(k)
        for e in episodes:
            old = self.episodes.get(e.eid)
            if old:
                e = replace(
                    e,
                    series=e.series or old.series,
                    cast=e.cast or old.cast,
                    description=e.description or old.description,
                )
                if (
                    e.eid in self.tasks
                    and not e.live
                    and old.start != e.start
                    and self.tasks[e.eid].phase == "wait"
                ):
                    self.notify(e.eid, "开播时间有变 · 预约已更新", e.title)
            self.episodes[e.eid] = e
            self._notice(e)
        self.save()

    @_atomic
    def annotate(self, k: str, meta: tuple[str, str, str]) -> None:
        if k not in self.episodes:
            return
        cast, series, description = meta
        e = replace(self.episodes[k], cast=cast, series=series, description=description)
        self.episodes[k] = e
        self._notice(e)
        self.save()

    @_atomic
    def book(self, k: str, important: bool = False, replay: str = "unknown") -> None:
        if k not in self.episodes or replay not in ("yes", "no", "unknown"):
            raise ValueError("预约信息无效")
        t = self.tasks.setdefault(k, Task())
        if t.phase == "cancelled":
            self.recovering.discard(k)
            t.manual_replay = False
            t.broken = False
            t.phase = "wait"
            t.detail = ""
            t.after = 0
            t.retries = 0
        t.important = important
        t.replay = replay
        t.version += 1
        self.save()

    @_atomic
    def cancel(
        self,
        k: str,
        *,
        expected_version: int | None = None,
        expected_phase: str | None = None,
    ) -> bool:
        t = self.tasks[k]
        if t.phase in ("done", "cancelled"):
            return False
        if expected_version is not None and t.version != expected_version:
            return False
        if expected_phase is not None and t.phase != expected_phase:
            return False
        t.manual_replay = False
        if t.phase in ACTIVE:
            t.stopping = "cancel"
        else:
            t.phase = "cancelled"
            t.detail = "已取消，不再自动补录"
        t.version += 1
        self.save()
        return True

    @_atomic
    def retry(self, k: str) -> None:
        t = self.tasks[k]
        if t.phase not in ("failed", "review"):
            return
        t.phase = "backup"
        t.after = 0
        t.retries = 0
        t.manual_replay = True
        t.detail = "已手动请求补录"
        t.version += 1
        self.save()

    @_atomic
    def reacquire(self, k: str) -> bool:
        t = self.tasks.get(k)
        if t is None or t.phase != "done":
            return False
        t.phase = "backup"
        t.after = 0
        t.retries = 0
        t.manual_replay = True
        t.stopping = ""
        t.broken = False
        t.detail = "已请求重新获取失效归档"
        t.version += 1
        self.save()
        return True

    def _backup(self, k: str, now: int, *, ended: bool = False) -> None:
        t = self.tasks[k]
        if t.replay == "no" and not t.manual_replay:
            t.phase = "failed"
            t.detail += " · 已标记无回放"
        elif t.replay != "yes" and not t.manual_replay:
            t.phase = "review"
            t.detail += " · 回放情况未知，请确认后手动补录"
        else:
            t.phase = "backup"
            t.after = now if ended else max(now, self.episodes[k].end + 60)
            t.detail += " · 等待回放"
        self.notify(k, STATUS[t.phase], self.episodes[k].title + " · " + t.detail)

    def _schedule_fresh(self, now: int) -> bool:
        return bool(self.fresh and 0 <= now - self.fresh < 90)

    def _live_state(self, k: str, now: int) -> str:
        """Classify the episode from fresh schedule facts, never its estimated end."""
        if not self._schedule_fresh(now):
            return "unknown"
        if k in self.air:
            return "live"
        if k in self.upcoming:
            return "upcoming"
        return "ended"

    @_atomic
    def finish(self, k: str, r: Result, now: int, folder: str = "") -> None:
        t = self.tasks[k]
        live = t.phase == "live"
        stopping = t.stopping
        t.stopping = ""
        t.version += 1
        if folder and folder not in t.runs:
            t.runs.append(folder)
        if r.file and r.file not in t.files:
            t.files.append(r.file)
        if r.run and r.run not in t.runs:
            t.runs.append(r.run)
        t.detail = r.detail or r.state
        schedule_state = self._live_state(k, now) if live else ""
        if stopping.startswith("cancel"):
            t.phase = "cancelled"
            t.detail = "已停止，保留已有素材"
        elif r.state in ("VERIFIED", "ALREADY_COMPLETE"):
            t.phase = "done"
            t.detail = ("直播" if live else "回放") + "已通过完整性核验"
        elif r.state == "BUSY" or (not live and stopping):
            t.phase = "wait" if live else "backup"
            t.after = now + 15
        elif live and (stopping or r.state in ("INTERRUPTED", "FATAL")):
            if schedule_state == "ended":
                t.retries = 0
                self._backup(k, now, ended=True)
                self.save()
                return
            if t.retries < 3:
                t.phase = "wait"
                t.retries += 1
                t.after = now + min(90, 5 * t.retries)
                t.broken = True
                if schedule_state == "live":
                    t.detail += " · 仍在直播 · 等待接录"
                elif schedule_state == "upcoming":
                    t.detail += " · 尚未在播 · 等待开播确认"
                else:
                    t.detail += " · 开播状态未知 · 等待刷新确认"
            elif schedule_state in ("unknown", "upcoming"):
                t.phase = "review"
                t.detail += " · 尚未确认结束，自动接录已达上限，请刷新确认后手动处理"
            else:
                t.retries = 0
                self._backup(k, now)
                self.save()
                return
        elif live and r.state == "UNKNOWN" and not t.broken:
            t.phase = "review"
            t.detail += " · 是否补回放由你决定"
        elif live:
            t.retries = 0
            self._backup(k, now, ended=schedule_state == "ended")
            self.save()
            return
        elif t.replay == "yes" and t.retries < 5 and r.state not in ("UNKNOWN", "PARTIAL"):
            t.phase = "backup"
            t.after = now + (300, 900, 3600, 10800, 21600)[t.retries]
            t.retries += 1
            t.detail += f" · 将重试回放（{t.retries}/5）"
        else:
            t.phase = "failed"
        if t.phase not in PENDING:
            t.manual_replay = False
            self.notify(k, STATUS[t.phase], self.episodes[k].title + " · " + t.detail)
        self.save()

    @_atomic
    def tick(self, now: int, slots: int) -> list[tuple[str, str]]:
        actions = []
        touched: set[str] = set()
        active = [k for k, t in self.tasks.items() if t.phase in ACTIVE]
        fresh = self._schedule_fresh(now)
        for k in active:
            t = self.tasks[k]
            if t.stopping == "cancel":
                t.stopping = "cancel_sent"
                touched.add(k)
                actions.append(("stop", k))

        def rank(k: str) -> tuple[bool, bool, bool]:
            t = self.tasks[k]
            return (t.phase in ("live", "wait"), t.replay == "no", t.important)

        ready = []
        for k, t in self.tasks.items():
            e = self.episodes[k]
            missed_allowed = (
                (k in self._confirmed_not_live and now > e.end + 60)
                if self.schedule_truncated
                else (t.broken or now > e.end + 60)
            )
            if (
                t.phase == "wait"
                and fresh
                and k not in self.air
                and k not in self.upcoming
                and missed_allowed
            ):
                t.detail = "已错过直播窗口"
                t.retries = 0
                self._confirmed_not_live.pop(k, None)
                self._backup(k, now, ended=True)
                touched.add(k)
            if t.phase == "backup":
                if not fresh:
                    continue
                if k in self.recovering and (k in self.air or k in self.upcoming):
                    t.phase = "wait"
                    t.manual_replay = False
                    t.after = t.retries = 0
                    t.detail = "重新确认开播状态，优先接录直播"
                    touched.add(k)
                self.recovering.discard(k)
                if t.phase == "backup" and not t.manual_replay and t.replay != "yes":
                    self._backup(k, now)
                    touched.add(k)
                    continue
            if fresh and t.after <= now and (
                (t.phase == "wait" and k in self.air)
                or (t.phase == "backup" and k not in self.air and k not in self.upcoming)
            ):
                ready.append(k)
        for k in sorted(ready, key=rank, reverse=True):
            t = self.tasks[k]
            if len(active) < slots:
                t.phase = "live" if t.phase == "wait" else "vod"
                t.started = now
                t.detail = "主机位 · 最高画质"
                touched.add(k)
                actions.append((t.phase, k))
                active.append(k)
            else:
                if t.detail != "资源不足，等待空位":
                    t.detail = "资源不足，等待空位"
                    touched.add(k)
                if not slots or any(self.tasks[v].stopping for v in active):
                    continue
                choices = [
                    v
                    for v in active
                    if rank(v) < rank(k)
                    and (
                        self.tasks[v].phase == "vod"
                        or self.tasks[v].replay != "unknown"
                        or t.important
                        and not self.tasks[v].important
                    )
                ]
                if choices:
                    v = min(choices, key=rank)
                    self.tasks[v].stopping = "preempt"
                    touched.add(v)
                    actions.append(("stop", v))
                    self.notify(
                        v,
                        "资源冲突 · 将保留已录素材",
                        f"{self.episodes[v].title} 让位给 {self.episodes[k].title}",
                    )
                    break
        for k in touched:
            self.tasks[k].version += 1
        self.save()
        return actions
