"""Single-writer reservation state machine; the P1 ledger owns media verdicts."""

from __future__ import annotations

import copy
import ctypes
import functools
import json
import math
import os
import re
import time
import unicodedata
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from recorder.ledger import read_ledger
from recorder.util import sha256_file

_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CAMERA_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_QUALITY_RE = re.compile(r"^(?:best|[1-9][0-9]{1,3}p)$")
SECONDARY_CAMERA = "secondary"
QUALITY_CHOICES = ("best", "1080p", "720p", "480p", "360p")
UI_THEME_CHOICES = ("system", "light", "dark")
MIN_MAX_RUNTIME_S = 60
MAX_MAX_RUNTIME_S = 86400
DEFAULT_MAX_RUNTIME_S = 14400
_UNSET = object()


def validate_quality(value: object, *, allow_none: bool = False) -> str | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError("画质无效")
    if not isinstance(value, str) or not _QUALITY_RE.fullmatch(value):
        raise ValueError(f"画质无效: {value!r}")
    return value


def validate_max_runtime_s(value: object, *, allow_none: bool = False) -> int | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError("录制时长上限无效")
    if type(value) is not int or not (MIN_MAX_RUNTIME_S <= value <= MAX_MAX_RUNTIME_S):
        raise ValueError(f"录制时长上限无效: {value!r}")
    return value


def normalize_cfg_max_runtime_s(
    raw: object, default: int = DEFAULT_MAX_RUNTIME_S
) -> int:
    if type(raw) is int and MIN_MAX_RUNTIME_S <= raw <= MAX_MAX_RUNTIME_S:
        return raw
    if (
        type(raw) is float
        and math.isfinite(raw)
        and raw.is_integer()
        and MIN_MAX_RUNTIME_S <= int(raw) <= MAX_MAX_RUNTIME_S
    ):
        return int(raw)
    return default

_MIN_VALID_EPOCH = 86_400
_MAX_VALID_EPOCH = 4_102_444_800


def _valid_epoch(value: object) -> bool:
    if type(value) is not int or not (_MIN_VALID_EPOCH <= value <= _MAX_VALID_EPOCH):
        return False
    try:
        datetime.fromtimestamp(value, UTC).astimezone()
    except (OSError, OverflowError, ValueError):
        return False
    return True


def normalize_camera(camera: str | None) -> str:
    value = (camera or "main").strip().casefold().replace("_", "-")
    if not _CAMERA_RE.fullmatch(value) or value == "unknown":
        raise ValueError(f"无效机位名: {camera!r}")
    return value


def _strict_camera_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cam = value.strip().casefold().replace("_", "-")
    if not _CAMERA_RE.fullmatch(cam) or cam == "unknown":
        return None
    return cam


def task_key(eid: str, camera: str = "main") -> str:
    cam = normalize_camera(camera)
    return eid if cam == "main" else f"{eid}::{cam}"


def task_episode_id(key: str) -> str:
    return key.split("::", 1)[0]


def task_camera(key: str, task: Task | None = None) -> str:
    if task is not None and task.camera:
        return task.camera
    if "::" in key:
        return key.split("::", 1)[1]
    return "main"


def camera_label(key: str, task: Task | None = None) -> str:
    cam = task_camera(key, task)
    if cam == "main":
        return "主机位"
    resolved = task.resolved_camera if task is not None else ""
    if resolved:
        return f"副机位（{resolved}）"
    if cam == SECONDARY_CAMERA:
        return "副机位"
    return f"机位 {cam}"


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
    cameras: tuple[str, ...] = ()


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
    camera_retries: int = 0
    broken: bool = False
    stopping: str = ""
    started: int = 0
    manual_replay: bool = False
    version: int = 0
    active_run: str = ""
    pending_check_run: str = ""
    pending_check_mode: str = ""
    camera: str = "main"
    resolved_camera: str = ""
    quality: str | None = None
    max_runtime_s: int | None = None


def is_protected_task(task: Task | None) -> bool:
    if task is None:
        return False
    return task.phase in ("live", "vod", "done") or bool(task.pending_check_run)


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
        self.download_threads: int | None = None
        self.max_concurrent: int | None = None
        self.quality: str | None = None
        self.max_runtime_s: int | None = None
        self.ui_theme: str = "system"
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
                for ep_k, ep in episodes.items():
                    raw_cams = ep.cameras
                    if not isinstance(raw_cams, (list, tuple)):
                        raise ValueError("episode cameras must be a list")
                    cams: list[str] = []
                    for raw_cam in raw_cams:
                        if (
                            not isinstance(raw_cam, str)
                            or not _CAMERA_RE.fullmatch(raw_cam)
                            or raw_cam == "unknown"
                        ):
                            raise ValueError("episode camera invalid")
                        if raw_cam not in cams:
                            cams.append(raw_cam)
                    episodes[ep_k] = replace(ep, cameras=tuple(cams))
                tasks = {k: Task(**v) for k, v in data.get("tasks", {}).items()}
                follows = data.get("follows", [])
                notices = data.get("notices", [])
                seen = set(data.get("seen", []))
                if not isinstance(follows, list) or not isinstance(notices, list):
                    raise ValueError("follows/notices must be lists")
                for k, task in tasks.items():
                    if not isinstance(k, str) or not task_episode_id(k):
                        raise ValueError("task key must be a non-empty string")
                    if not isinstance(task.files, list) or not isinstance(task.runs, list):
                        raise ValueError("task files/runs must be lists")
                    if not all(isinstance(x, str) for x in task.files) or not all(isinstance(x, str) for x in task.runs):
                        raise ValueError("task files/runs entries must be strings")
                    if not all(
                        isinstance(x, str)
                        for x in (
                            task.phase,
                            task.stopping,
                            task.active_run,
                            task.pending_check_run,
                            task.pending_check_mode,
                            task.camera,
                            task.resolved_camera,
                        )
                    ):
                        raise ValueError("task string fields must be strings")
                    if not _CAMERA_RE.fullmatch(task.camera) or task.camera == "unknown":
                        raise ValueError("task camera invalid")
                    if task.resolved_camera:
                        if not _CAMERA_RE.fullmatch(task.resolved_camera) or task.resolved_camera == "unknown":
                            raise ValueError("task resolved_camera invalid")
                        if task.camera == SECONDARY_CAMERA and task.resolved_camera == "main":
                            raise ValueError("secondary task cannot resolve to main camera")
                        if task.camera != SECONDARY_CAMERA and task.resolved_camera != task.camera:
                            raise ValueError("explicit camera task resolved_camera mismatch")
                    if type(task.camera_retries) is not int or task.camera_retries < 0:
                        raise ValueError("task camera_retries must be non-negative int")
                    if task.quality is not None:
                        validate_quality(task.quality)
                    if task.max_runtime_s is not None:
                        validate_max_runtime_s(task.max_runtime_s)
                    if k != task_key(task_episode_id(k), task.camera):
                        raise ValueError("task key does not match camera")
                stay = data.get("stay", False)
                tip = data.get("tip", False)
                raw_threads = data.get("download_threads")
                if raw_threads is not None:
                    if type(raw_threads) is not int or not (1 <= raw_threads <= 10):
                        raise ValueError("download_threads must be int in 1..10 or null")
                download_threads = raw_threads
                raw_mc = data.get("max_concurrent")
                if raw_mc is not None:
                    if type(raw_mc) is not int or not (1 <= raw_mc <= 8):
                        raise ValueError("max_concurrent must be int in 1..8 or null")
                max_concurrent = raw_mc
                raw_quality = data.get("quality")
                if raw_quality is not None:
                    validate_quality(raw_quality)
                quality = raw_quality
                raw_runtime = data.get("max_runtime_s")
                if raw_runtime is not None:
                    validate_max_runtime_s(raw_runtime)
                max_runtime_s = raw_runtime
                raw_theme = data.get("ui_theme", "system")
                if not isinstance(raw_theme, str) or raw_theme not in UI_THEME_CHOICES:
                    raise ValueError("ui_theme must be system, light, or dark")
                ui_theme = raw_theme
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
            self.download_threads = download_threads
            self.max_concurrent = max_concurrent
            self.quality = quality
            self.max_runtime_s = max_runtime_s
            self.ui_theme = ui_theme
        changed = False
        for t in self.tasks.values():
            if t.phase in ACTIVE:
                if t.stopping.startswith("cancel"):
                    t.phase = "cancelled"
                    t.active_run = ""
                    t.pending_check_run = ""
                    t.pending_check_mode = ""
                else:
                    prev_mode = "live" if t.phase == "live" else "vod"
                    cand_rid = ""
                    if isinstance(t.active_run, str) and _RUN_ID_RE.fullmatch(t.active_run):
                        cand_rid = t.active_run
                    elif t.runs and isinstance(t.runs[-1], str) and _RUN_ID_RE.fullmatch(t.runs[-1]):
                        last_rid = t.runs[-1]
                        already_archived = any(
                            isinstance(raw, str)
                            and Path(raw).name == f"{last_rid}.ts"
                            and Path(raw).parent.name == "verified"
                            for raw in t.files
                        )
                        if not already_archived:
                            cand_rid = last_rid
                    t.active_run = ""
                    t.pending_check_run = cand_rid
                    t.pending_check_mode = prev_mode if cand_rid else ""
                    t.phase = "wait" if prev_mode == "live" else "backup"
                t.broken = True
                t.detail = (
                    "上次运行中断，等待核对账本与开播状态"
                    if t.pending_check_run
                    else "上次运行中断，等待重新确认开播状态"
                )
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
                "download_threads": self.download_threads,
                "max_concurrent": self.max_concurrent,
                "quality": self.quality,
                "max_runtime_s": self.max_runtime_s,
                "ui_theme": self.ui_theme,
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
            "download_threads": self.download_threads,
            "max_concurrent": self.max_concurrent,
            "quality": self.quality,
            "max_runtime_s": self.max_runtime_s,
            "ui_theme": self.ui_theme,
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
        self.download_threads = state["download_threads"]
        self.max_concurrent = state["max_concurrent"]
        self.quality = state["quality"]
        self.max_runtime_s = state["max_runtime_s"]
        self.ui_theme = state["ui_theme"]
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
    def update_settings(
        self,
        stay: bool,
        follows: list[str],
        *,
        download_threads: int | None = None,
        max_concurrent: int | None = None,
        quality: object = _UNSET,
        max_runtime_s: object = _UNSET,
        ui_theme: object = _UNSET,
    ) -> None:
        if type(stay) is not bool:
            raise ValueError("stay 必须是布尔值")
        if not isinstance(follows, (list, tuple)) or not all(
            isinstance(x, str) for x in follows
        ):
            raise ValueError("follows 必须是字符串列表")
        follows_copy = list(follows)
        if download_threads is not None:
            if type(download_threads) is not int or not (1 <= download_threads <= 10):
                raise ValueError("并发下载线程数必须在 1 到 10 之间")
        if max_concurrent is not None:
            if type(max_concurrent) is not int or not (1 <= max_concurrent <= 8):
                raise ValueError("最大同时录制路数必须在 1 到 8 之间")
        if quality is _UNSET:
            new_quality = self.quality
        elif quality is None:
            new_quality = None
        else:
            new_quality = validate_quality(quality)
        if max_runtime_s is _UNSET:
            new_max_runtime_s = self.max_runtime_s
        elif max_runtime_s is None:
            new_max_runtime_s = None
        else:
            new_max_runtime_s = validate_max_runtime_s(max_runtime_s)
        if ui_theme is _UNSET:
            new_ui_theme = self.ui_theme
        else:
            if not isinstance(ui_theme, str) or ui_theme not in UI_THEME_CHOICES:
                raise ValueError(f"主题模式无效: {ui_theme!r}")
            new_ui_theme = ui_theme
        if download_threads is not None:
            self.download_threads = download_threads
        if max_concurrent is not None:
            self.max_concurrent = max_concurrent
        self.quality = new_quality
        self.max_runtime_s = new_max_runtime_s
        self.ui_theme = new_ui_theme
        self.stay = stay
        self.follows = follows_copy
        self.save()

    def effective_quality(self, task: Task | None = None) -> str:
        if task is not None and task.quality is not None:
            return task.quality
        if self.quality is not None:
            return self.quality
        return "best"

    def effective_max_runtime_s(self, task: Task | None = None) -> int | None:
        if task is not None and task.max_runtime_s is not None:
            return task.max_runtime_s
        return self.max_runtime_s

    def episode_tasks(self, eid: str) -> list[tuple[str, Task]]:
        items = [
            (k, t)
            for k, t in self.tasks.items()
            if task_episode_id(k) == eid
        ]
        items.sort(key=lambda pair: (0 if task_camera(pair[0], pair[1]) == "main" else 1, pair[0]))
        return items

    def episode_camera_mode(self, eid: str) -> str:
        tasks = self.episode_tasks(eid)
        if not tasks:
            return "main"
        active = [(k, t) for k, t in tasks if t.phase != "cancelled"]
        pool = active or tasks
        cams = {task_camera(k, t) for k, t in pool}
        has_main = "main" in cams
        has_other = any(c != "main" for c in cams)
        if has_main and has_other:
            return "both"
        if has_other:
            return "secondary"
        return "main"

    @_atomic
    def note_camera(self, k: str, resolved: str) -> None:
        cam = normalize_camera(resolved)
        t = self.tasks.get(k)
        if t is None:
            return
        if t.camera == SECONDARY_CAMERA and cam == "main":
            raise ValueError("副机位不能解析为主机位")
        if t.camera != SECONDARY_CAMERA and cam != t.camera:
            raise ValueError("机位名与任务机位不一致")
        dirty = False
        if t.resolved_camera != cam:
            t.resolved_camera = cam
            dirty = True
        if t.detail == "副机位 · 最高画质":
            t.detail = f"副机位（{cam}） · 最高画质"
            dirty = True
        if dirty:
            self.save()

    @_atomic
    def note_run(self, k: str, name: str) -> None:
        t = self.tasks[k]
        dirty = False
        if name not in t.runs:
            t.runs.append(name)
            dirty = True
        if _RUN_ID_RE.fullmatch(name) and t.active_run != name:
            t.active_run = name
            dirty = True
        if dirty:
            self.save()

    @staticmethod
    def _verify_archive_file(media_root: Path, arch_rid: str, report: dict) -> Path | None:
        if not _RUN_ID_RE.fullmatch(arch_rid) or not isinstance(report, dict):
            return None
        exp_sha = report.get("product_sha256")
        if not isinstance(exp_sha, str) or not _SHA256_RE.fullmatch(exp_sha):
            return None
        exp_bytes = report.get("product_bytes")
        verified_dir = media_root / "verified"
        vfile = verified_dir / f"{arch_rid}.ts"
        try:
            if verified_dir.is_symlink() or vfile.is_symlink() or not vfile.is_file():
                return None
            is_junc = getattr(os.path, "isjunction", None)
            if callable(is_junc) and (is_junc(verified_dir) or is_junc(vfile)):
                return None
            if not vfile.resolve().is_relative_to(media_root.resolve() / "verified"):
                return None
            st = vfile.stat()
            if st.st_size <= 0:
                return None
            if type(exp_bytes) is int and exp_bytes > 0 and st.st_size != exp_bytes:
                return None
            if sha256_file(vfile).lower() != exp_sha.lower():
                return None
        except OSError:
            return None
        return vfile

    @_atomic
    def reconcile_recovered(
        self, media_root: str | Path, *, include_review: bool = False
    ) -> list[str]:
        """Before dispatching recovered tasks, verify interrupted run_id against authoritative ledger (R10)."""
        cleaned_terminal = False
        pending: list[tuple[str, Task]] = []
        for k, t in self.tasks.items():
            if not t.pending_check_run:
                continue
            if t.phase in ("cancelled", "done"):
                t.pending_check_run = ""
                t.pending_check_mode = ""
                cleaned_terminal = True
                continue
            if t.phase == "review" and not include_review:
                continue
            pending.append((k, t))
        if not pending:
            if cleaned_terminal:
                self.save()
            return []
        root = Path(media_root)
        rids = [t.pending_check_run for _, t in pending]
        snap = read_ledger(root, run_ids=rids)
        status = snap.get("status", "unavailable")
        resolved: list[str] = []

        if status != "ok":
            msg = (
                "上次运行中断且权威账本不可读，已暂停自动派单，请核对账本与素材"
                if status == "unreadable"
                else "上次运行中断且权威账本不可用，已暂停自动派单，请核对媒体目录与账本"
            )
            for k, t in pending:
                t.phase = "review"
                t.pending_check_run = ""
                t.pending_check_mode = ""
                t.detail = msg
                self.recovering.discard(k)
                resolved.append(k)
            self.save()
            return resolved

        def _row_matches_task(
            candidate: object,
            valid_eps: set[str],
            cam: str,
            resolved_camera: str,
            expected_mode: str,
        ) -> tuple[bool, str]:
            if not isinstance(candidate, dict) or candidate.get("mode") != expected_mode:
                return False, ""
            req = candidate.get("request")
            if not isinstance(req, dict):
                return False, ""
            raw_ep = req.get("episode")
            if not isinstance(raw_ep, (str, int)) or isinstance(raw_ep, bool):
                return False, ""
            if str(raw_ep) not in valid_eps:
                return False, ""
            req_cam = _strict_camera_str(req.get("camera"))
            if not req_cam:
                return False, ""
            if cam == "main":
                return req_cam == "main", req_cam
            if cam == SECONDARY_CAMERA:
                if resolved_camera:
                    if resolved_camera in ("main", "unknown"):
                        return False, ""
                    return req_cam == resolved_camera, req_cam
                return req_cam != "main", req_cam
            return req_cam == cam, req_cam

        runs_map = snap.get("runs") or {}
        for k, t in pending:
            rid = t.pending_check_run
            expected_mode = t.pending_check_mode
            row = runs_map.get(rid)
            eid = task_episode_id(k)
            cam = task_camera(k, t)
            ep = self.episodes.get(eid)
            valid_eps = {eid} | ({ep.gid} if ep and ep.gid else set())
            matches, req_cam = _row_matches_task(
                row, valid_eps, cam, t.resolved_camera, expected_mode
            )
            if not matches:
                t.phase = "review"
                t.pending_check_run = ""
                t.pending_check_mode = ""
                t.detail = "上次运行中断且账本中未找到匹配的运行记录，已暂停自动派单，请核对账本与素材"
                self.recovering.discard(k)
                resolved.append(k)
                continue

            row_state = str(row.get("state") or "")
            if row_state in ("VERIFIED", "ALREADY_COMPLETE"):
                report = row.get("report") if isinstance(row.get("report"), dict) else {}
                arch_rid = str(row.get("reused_run") or rid) if row_state == "ALREADY_COMPLETE" else rid
                origin_ok = True
                check_report = report
                if row_state == "ALREADY_COMPLETE":
                    if not _RUN_ID_RE.fullmatch(arch_rid):
                        origin_ok = False
                    else:
                        orig_snap = read_ledger(root, run_ids=[arch_rid])
                        orig_row = (orig_snap.get("runs") or {}).get(arch_rid) if orig_snap.get("status") == "ok" else None
                        orig_rep = orig_row.get("report") if isinstance(orig_row, dict) and isinstance(orig_row.get("report"), dict) else {}
                        rec_sha = str(report.get("product_sha256") or "").lower()
                        orig_sha = str(orig_rep.get("product_sha256") or "").lower()
                        rec_bytes = report.get("product_bytes")
                        orig_bytes = orig_rep.get("product_bytes")
                        bytes_ok = (rec_bytes is None) or (type(rec_bytes) is int and rec_bytes == orig_bytes)
                        orig_match, orig_cam = _row_matches_task(
                            orig_row, valid_eps, cam, t.resolved_camera, expected_mode
                        )
                        origin_ok = (
                            orig_match
                            and orig_cam == req_cam
                            and isinstance(orig_row, dict)
                            and orig_row.get("state") == "VERIFIED"
                            and orig_row.get("mode") == row.get("mode")
                            and bool(row.get("target"))
                            and orig_row.get("target") == row.get("target")
                            and bool(rec_sha)
                            and rec_sha == orig_sha
                            and type(orig_bytes) is int
                            and orig_bytes > 0
                            and bytes_ok
                        )
                        check_report = orig_rep
                vfile = self._verify_archive_file(root, arch_rid, check_report) if origin_ok else None
                if vfile is not None:
                    vstr = str(vfile)
                    if vstr not in t.files:
                        t.files.append(vstr)
                    if rid not in t.runs:
                        t.runs.append(rid)
                    if cam == SECONDARY_CAMERA and not t.resolved_camera and req_cam and req_cam != "main":
                        t.resolved_camera = req_cam
                    t.phase = "done"
                    t.broken = False
                    t.retries = 0
                    t.camera_retries = 0
                    t.manual_replay = False
                    t.pending_check_run = ""
                    t.pending_check_mode = ""
                    t.detail = ("直播" if expected_mode == "live" else "回放") + "已通过完整性核验（重启后已从账本恢复归档）"
                    self.recovering.discard(k)
                    resolved.append(k)
                else:
                    t.phase = "review"
                    t.pending_check_run = ""
                    t.pending_check_mode = ""
                    t.detail = "上次运行已提交归档但成片文件或溯源校验失败，已暂停自动派单，请核对原片与账本"
                    self.recovering.discard(k)
                    resolved.append(k)
            elif row_state == "LOST":
                t.phase = "review"
                t.pending_check_run = ""
                t.pending_check_mode = ""
                t.detail = "上次运行归档已失效（LOST），已暂停自动派单，请确认是否重新获取"
                self.recovering.discard(k)
                resolved.append(k)
            elif row_state == "PUBLISHING":
                t.phase = "review"
                t.detail = "上次运行中断于归档发布阶段，已暂停自动派单，请先执行对账核对"
                self.recovering.discard(k)
                resolved.append(k)
            else:
                t.pending_check_run = ""
                t.pending_check_mode = ""
        self.save()
        return resolved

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
        active_eids = {task_episode_id(tk) for tk in self.tasks}
        for k, old in list(self.episodes.items()):
            if old.live and k not in self.air:
                self.episodes[k] = replace(old, live=False, cameras=())
            if k not in active_eids and old.end < now - 86400 and k not in self.air:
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
                    not e.live
                    and old.start != e.start
                    and any(t.phase == "wait" for _, t in self.episode_tasks(e.eid))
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
    def book(
        self,
        k: str,
        important: bool = False,
        replay: str = "unknown",
        *,
        cameras: str | list[str] | tuple[str, ...] | None = None,
        quality: object = _UNSET,
        max_runtime_s: object = _UNSET,
    ) -> None:
        if type(important) is not bool:
            raise ValueError("重要标记必须是布尔值")
        eid = task_episode_id(k)
        if eid not in self.episodes or replay not in ("yes", "no", "unknown"):
            raise ValueError("预约信息无效")
        if quality is not _UNSET and quality is not None:
            validate_quality(quality)
        if max_runtime_s is not _UNSET and max_runtime_s is not None:
            validate_max_runtime_s(max_runtime_s)

        def apply_overrides(task: Task) -> None:
            if quality is not _UNSET:
                task.quality = quality if isinstance(quality, str) else None
            if max_runtime_s is not _UNSET:
                task.max_runtime_s = max_runtime_s if type(max_runtime_s) is int else None

        if cameras is None:
            cam = task_camera(k)
            tk = task_key(eid, cam)
            t = self.tasks.get(tk)
            if is_protected_task(t):
                return
            created = t is None
            if t is None:
                t = Task(camera=cam)
                self.tasks[tk] = t
            if t.phase == "cancelled":
                self.recovering.discard(tk)
                t.manual_replay = False
                t.broken = False
                t.phase = "wait"
                t.detail = ""
                t.after = 0
                t.retries = 0
                t.camera_retries = 0
                t.active_run = ""
                t.pending_check_run = ""
                t.pending_check_mode = ""
                if cam == SECONDARY_CAMERA:
                    t.resolved_camera = ""
                apply_overrides(t)
            elif t.phase == "wait" or created:
                apply_overrides(t)
            t.important = important
            t.replay = replay
            t.version += 1
            self.save()
            return

        if isinstance(cameras, str):
            mode = cameras.strip().casefold()
            if mode == "main":
                desired = ["main"]
            elif mode == "both":
                desired = ["main", SECONDARY_CAMERA]
            elif mode == "secondary":
                desired = [SECONDARY_CAMERA]
            else:
                raise ValueError("机位选择无效")
        elif isinstance(cameras, (list, tuple)):
            desired = []
            for raw in cameras:
                if not isinstance(raw, str):
                    raise ValueError("机位选择无效")
                cam = normalize_camera(raw)
                if cam not in desired:
                    desired.append(cam)
            if not desired:
                raise ValueError("机位选择无效")
        else:
            raise ValueError("机位选择无效")

        for cam in desired:
            tk = task_key(eid, cam)
            existing = self.tasks.get(tk)
            if is_protected_task(existing):
                continue
            if existing is None:
                created_task = Task(
                    important=important,
                    replay=replay,
                    camera=cam,
                    version=1,
                )
                apply_overrides(created_task)
                self.tasks[tk] = created_task
            elif existing.phase == "cancelled":
                self.recovering.discard(tk)
                existing.manual_replay = False
                existing.broken = False
                existing.phase = "wait"
                existing.detail = ""
                existing.after = 0
                existing.retries = 0
                existing.camera_retries = 0
                existing.active_run = ""
                existing.pending_check_run = ""
                existing.pending_check_mode = ""
                if cam == SECONDARY_CAMERA:
                    existing.resolved_camera = ""
                existing.important = important
                existing.replay = replay
                existing.version += 1
                apply_overrides(existing)
            elif existing.phase == "wait":
                existing.important = important
                existing.replay = replay
                existing.version += 1
                apply_overrides(existing)

        for tk, t in list(self.episode_tasks(eid)):
            if task_camera(tk, t) in desired:
                continue
            if is_protected_task(t):
                continue
            if t.phase == "wait":
                if not t.runs and not t.files and not t.pending_check_run:
                    self.recovering.discard(tk)
                    self.tasks.pop(tk, None)
                else:
                    t.phase = "cancelled"
                    t.active_run = ""
                    t.pending_check_run = ""
                    t.pending_check_mode = ""
                    t.detail = "已取消，不再自动补录"
                    t.version += 1
        self.save()

    @_atomic
    def add_manual_episode(
        self,
        ep: Episode,
        *,
        mode: str = "auto",
        important: bool = False,
        replay: str = "yes",
        cameras: str = "main",
        now: int | None = None,
        quality: str | None = _UNSET,
        max_runtime_s: int | None = _UNSET,
    ) -> list[str]:
        if (
            not isinstance(ep, Episode)
            or not isinstance(ep.eid, str)
            or not re.fullmatch(r"[1-9][0-9]{0,14}", ep.eid)
            or not isinstance(ep.title, str)
            or not isinstance(ep.series, str)
            or not isinstance(ep.cast, str)
            or not isinstance(ep.description, str)
            or not isinstance(ep.gid, str)
            or not _valid_epoch(ep.start)
            or not _valid_epoch(ep.end)
            or type(ep.live) is not bool
            or not isinstance(ep.cameras, tuple)
            or not all(
                isinstance(cam, str)
                and _CAMERA_RE.fullmatch(cam)
                and cam != "unknown"
                for cam in ep.cameras
            )
        ):
            raise ValueError("场次信息无效")
        if mode not in ("auto", "live", "vod"):
            raise ValueError("录制模式无效")
        if type(important) is not bool:
            raise ValueError("重要标记必须是布尔值")
        if replay not in ("yes", "no", "unknown"):
            raise ValueError("回放标记无效")
        if quality is not _UNSET:
            validate_quality(quality, allow_none=True)
        if max_runtime_s is not _UNSET:
            validate_max_runtime_s(max_runtime_s, allow_none=True)
        quality_override = None if quality is _UNSET else quality
        max_runtime_override = None if max_runtime_s is _UNSET else max_runtime_s
        if cameras == "main":
            target_cameras = ["main"]
        elif cameras == "both":
            target_cameras = ["main", SECONDARY_CAMERA]
        elif cameras == "secondary":
            target_cameras = [SECONDARY_CAMERA]
        else:
            raise ValueError("机位选择无效")
        if now is None:
            now_ts = int(time.time())
        elif type(now) is int:
            now_ts = now
        else:
            raise ValueError("当前时间无效")

        eid = ep.eid
        eligible_cameras: list[str] = []
        for cam in target_cameras:
            tk = task_key(eid, cam)
            existing = self.tasks.get(tk)
            if is_protected_task(existing):
                continue
            eligible_cameras.append(cam)
        if not eligible_cameras:
            return []

        has_active_live = any(t.phase == "live" for _, t in self.episode_tasks(eid))
        old = self.episodes.get(eid)
        if old is not None:
            ep = replace(
                ep,
                series=ep.series or old.series,
                cast=ep.cast or old.cast,
                description=ep.description or old.description,
                gid=ep.gid or old.gid,
                live=old.live if has_active_live else ep.live,
                cameras=ep.cameras or (old.cameras if has_active_live else ()),
            )
        self.episodes[eid] = ep
        self._notice(ep)

        if mode == "auto":
            effective_mode = (
                "live" if (ep.live or (ep.start > now_ts and ep.end > now_ts)) else "vod"
            )
        else:
            effective_mode = mode
        touched: list[str] = []
        if effective_mode == "live":
            if not has_active_live:
                if ep.live:
                    self.upcoming.discard(eid)
                    self.air.add(eid)
                else:
                    self.air.discard(eid)
                    self.upcoming.add(eid)
            for cam in eligible_cameras:
                tk = task_key(eid, cam)
                existing = self.tasks.get(tk)
                if existing is None:
                    self.tasks[tk] = Task(
                        important=important,
                        replay=replay,
                        phase="wait",
                        camera=cam,
                        version=1,
                        quality=quality_override,
                        max_runtime_s=max_runtime_override,
                    )
                    touched.append(tk)
                    continue
                if existing.phase == "wait":
                    existing.important = important
                    existing.replay = replay
                    existing.camera = cam
                    if quality is not _UNSET:
                        existing.quality = quality_override
                    if max_runtime_s is not _UNSET:
                        existing.max_runtime_s = max_runtime_override
                    existing.version += 1
                    touched.append(tk)
                    continue
                self.recovering.discard(tk)
                existing.phase = "wait"
                existing.important = important
                existing.replay = replay
                existing.camera = cam
                existing.detail = ""
                existing.after = 0
                existing.retries = 0
                existing.camera_retries = 0
                existing.manual_replay = False
                existing.broken = False
                existing.stopping = ""
                existing.active_run = ""
                existing.pending_check_run = ""
                existing.pending_check_mode = ""
                if quality is not _UNSET:
                    existing.quality = quality_override
                if max_runtime_s is not _UNSET:
                    existing.max_runtime_s = max_runtime_override
                if cam == SECONDARY_CAMERA:
                    existing.resolved_camera = ""
                existing.version += 1
                touched.append(tk)
        else:
            if not ep.live and not has_active_live:
                self.air.discard(eid)
                self.upcoming.discard(eid)
            for cam in eligible_cameras:
                tk = task_key(eid, cam)
                existing = self.tasks.get(tk)
                if existing is None:
                    self.tasks[tk] = Task(
                        important=important,
                        replay="yes",
                        phase="backup",
                        detail="已手动添加历史回放补录",
                        manual_replay=True,
                        camera=cam,
                        version=1,
                        quality=quality_override,
                        max_runtime_s=max_runtime_override,
                    )
                    touched.append(tk)
                    continue
                self.recovering.discard(tk)
                existing.phase = "backup"
                existing.after = 0
                existing.retries = 0
                existing.camera_retries = 0
                existing.manual_replay = True
                existing.replay = "yes"
                existing.important = important
                existing.camera = cam
                existing.detail = "已手动添加历史回放补录"
                existing.broken = False
                existing.stopping = ""
                existing.active_run = ""
                existing.pending_check_run = ""
                existing.pending_check_mode = ""
                if quality is not _UNSET:
                    existing.quality = quality_override
                if max_runtime_s is not _UNSET:
                    existing.max_runtime_s = max_runtime_override
                if cam == SECONDARY_CAMERA:
                    existing.resolved_camera = ""
                existing.version += 1
                touched.append(tk)
        self.save()
        return touched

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
            t.active_run = ""
            t.pending_check_run = ""
            t.pending_check_mode = ""
            t.detail = "已取消，不再自动补录"
        t.version += 1
        self.save()
        return True

    @_atomic
    def cancel_many(
        self,
        targets: list[tuple[str, int | None, str | None]],
    ) -> bool:
        if not targets:
            return False
        for k, expected_version, expected_phase in targets:
            t = self.tasks.get(k)
            if t is None or t.phase in ("done", "cancelled"):
                return False
            if expected_version is not None and t.version != expected_version:
                return False
            if expected_phase is not None and t.phase != expected_phase:
                return False
        for k, _v, _p in targets:
            t = self.tasks[k]
            t.manual_replay = False
            if t.phase in ACTIVE:
                t.stopping = "cancel"
            else:
                t.phase = "cancelled"
                t.active_run = ""
                t.pending_check_run = ""
                t.pending_check_mode = ""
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
        t.camera_retries = 0
        t.manual_replay = True
        t.active_run = ""
        t.pending_check_run = ""
        t.pending_check_mode = ""
        t.detail = "已手动请求补录"
        t.version += 1
        self.save()

    @_atomic
    def retry_many(self, keys: list[str]) -> bool:
        if not keys:
            return False
        for k in keys:
            t = self.tasks.get(k)
            if t is None or t.phase not in ("failed", "review"):
                return False
        for k in keys:
            t = self.tasks[k]
            t.phase = "backup"
            t.after = 0
            t.retries = 0
            t.camera_retries = 0
            t.manual_replay = True
            t.active_run = ""
            t.pending_check_run = ""
            t.pending_check_mode = ""
            t.detail = "已手动请求补录"
            t.version += 1
        self.save()
        return True

    @_atomic
    def reacquire(self, k: str) -> bool:
        t = self.tasks.get(k)
        if t is None or t.phase != "done":
            return False
        t.phase = "backup"
        t.active_run = ""
        t.pending_check_run = ""
        t.pending_check_mode = ""
        t.after = 0
        t.retries = 0
        t.camera_retries = 0
        t.manual_replay = True
        t.stopping = ""
        t.broken = False
        t.detail = "已请求重新获取失效归档"
        t.version += 1
        self.save()
        return True

    @_atomic
    def reacquire_many(self, keys: list[str]) -> bool:
        if not keys:
            return False
        for k in keys:
            t = self.tasks.get(k)
            if t is None or t.phase != "done":
                return False
        for k in keys:
            t = self.tasks[k]
            t.phase = "backup"
            t.active_run = ""
            t.pending_check_run = ""
            t.pending_check_mode = ""
            t.after = 0
            t.retries = 0
            t.camera_retries = 0
            t.manual_replay = True
            t.stopping = ""
            t.broken = False
            t.detail = "已请求重新获取失效归档"
            t.version += 1
        self.save()
        return True

    def _backup(self, k: str, now: int, *, ended: bool = False) -> None:
        t = self.tasks[k]
        eid = task_episode_id(k)
        if t.replay == "no" and not t.manual_replay:
            t.phase = "failed"
            t.detail += " · 已标记无回放"
        elif t.replay != "yes" and not t.manual_replay:
            t.phase = "review"
            t.detail += " · 回放情况未知，请确认后手动补录"
        else:
            t.phase = "backup"
            t.after = now if ended else max(now, self.episodes[eid].end + 60)
            t.detail += " · 等待回放"
        prefix = f"[{camera_label(k, t)}] " if task_camera(k, t) != "main" else ""
        self.notify(eid, STATUS[t.phase], prefix + self.episodes[eid].title + " · " + t.detail)

    def _schedule_fresh(self, now: int) -> bool:
        return bool(self.fresh and 0 <= now - self.fresh < 90)

    def _live_state(self, k: str, now: int) -> str:
        """Classify the episode from fresh schedule facts, never its estimated end."""
        if not self._schedule_fresh(now):
            return "unknown"
        eid = task_episode_id(k)
        if eid in self.air:
            return "live"
        if eid in self.upcoming:
            return "upcoming"
        return "ended"

    @_atomic
    def finish(self, k: str, r: Result, now: int, folder: str = "") -> None:
        t = self.tasks[k]
        eid = task_episode_id(k)
        live = t.phase == "live"
        stopping = t.stopping
        t.stopping = ""
        t.active_run = ""
        t.pending_check_run = ""
        t.pending_check_mode = ""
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
            t.camera_retries = 0
            t.detail = "已停止，保留已有素材"
        elif r.state in ("VERIFIED", "ALREADY_COMPLETE"):
            t.phase = "done"
            t.camera_retries = 0
            t.detail = ("直播" if live else "回放") + "已通过完整性核验"
        elif r.state == "NO_CAMERA":
            if live and t.camera_retries < 2 and schedule_state != "ended":
                t.phase = "wait"
                t.camera_retries += 1
                t.after = now + 30
                t.detail = f"暂未发现副机位，30 秒后复查（{t.camera_retries}/2）"
            else:
                t.phase = "failed"
                t.detail = r.detail or "本场未提供副机位"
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
        elif (
            (t.replay == "yes" or (t.manual_replay and r.state == "ARCHIVE_NOT_READY"))
            and t.retries < 5
            and r.state not in ("UNKNOWN", "PARTIAL")
        ):
            t.phase = "backup"
            t.after = now + (300, 900, 3600, 10800, 21600)[t.retries]
            t.retries += 1
            t.detail += f" · 将重试回放（{t.retries}/5）"
        else:
            t.phase = "failed"
        if t.phase not in PENDING:
            t.manual_replay = False
            prefix = f"[{camera_label(k, t)}] " if task_camera(k, t) != "main" else ""
            self.notify(eid, STATUS[t.phase], prefix + self.episodes[eid].title + " · " + t.detail)
        self.save()

    @_atomic
    def tick(self, now: int, slots: int) -> list[tuple[str, str]]:
        actions = []
        touched: set[str] = set()
        consumed_not_live: set[str] = set()
        active = [k for k, t in self.tasks.items() if t.phase in ACTIVE]
        fresh = self._schedule_fresh(now)
        for k in active:
            t = self.tasks[k]
            if t.stopping == "cancel":
                t.stopping = "cancel_sent"
                touched.add(k)
                actions.append(("stop", k))

        def rank(k: str) -> tuple[bool, bool, bool, bool]:
            t = self.tasks[k]
            return (
                t.phase in ("live", "wait"),
                task_camera(k, t) == "main",
                t.replay == "no",
                t.important,
            )

        ready = []
        for k, t in self.tasks.items():
            if t.pending_check_run:
                continue
            eid = task_episode_id(k)
            e = self.episodes[eid]
            missed_allowed = (
                (eid in self._confirmed_not_live and now > e.end + 60)
                if self.schedule_truncated
                else (t.broken or now > e.end + 60)
            )
            if (
                t.phase == "wait"
                and fresh
                and eid not in self.air
                and eid not in self.upcoming
                and missed_allowed
            ):
                t.detail = "已错过直播窗口"
                t.retries = 0
                consumed_not_live.add(eid)
                self._backup(k, now, ended=True)
                touched.add(k)
            if t.phase == "backup":
                if not fresh:
                    continue
                if k in self.recovering and (eid in self.air or eid in self.upcoming):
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
                (t.phase == "wait" and eid in self.air)
                or (t.phase == "backup" and eid not in self.air and eid not in self.upcoming)
            ):
                ready.append(k)
        for eid in consumed_not_live:
            self._confirmed_not_live.pop(eid, None)
        for k in sorted(ready, key=rank, reverse=True):
            t = self.tasks[k]
            if len(active) < slots:
                t.phase = "live" if t.phase == "wait" else "vod"
                t.started = now
                t.active_run = ""
                eff_q = self.effective_quality(t)
                t.detail = (
                    f"{camera_label(k, t)} · 最高画质"
                    if eff_q == "best"
                    else f"{camera_label(k, t)} · {eff_q}"
                )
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
                    if task_episode_id(v) != task_episode_id(k)
                    and rank(v) < rank(k)
                    and (
                        self.tasks[v].phase == "vod"
                        or task_camera(v, self.tasks[v]) != "main"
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
                        task_episode_id(v),
                        "资源冲突 · 将保留已录素材",
                        f"{self.episodes[task_episode_id(v)].title} 让位给 {self.episodes[task_episode_id(k)].title}",
                    )
                    break
        for k in touched:
            self.tasks[k].version += 1
        self.save()
        return actions
