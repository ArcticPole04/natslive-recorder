"""V2 thin Fluent 3 main window backed solely by DesktopBackend."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import shutil
import threading
import time
from pathlib import Path

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from . import chrome, dialogs, icons, services, theme, watch_bridge, widgets
from .windows import Power

LOG = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))

_QUALITY_OPTIONS: tuple[tuple[str, str | None], ...] = (
    ("跟随全局", None),
    ("最高画质（best）", "best"),
    ("1080p", "1080p"),
    ("720p", "720p"),
    ("480p", "480p"),
    ("360p", "360p"),
)


def _format_local_and_jst(
    ts: object,
    *,
    now_year: int | None = None,
    always_show_year: bool = False,
) -> tuple[str, str]:
    try:
        epoch = int(ts or 0)
    except (TypeError, ValueError):
        return "—", ""
    if epoch <= 0:
        return "—", ""
    local_dt = datetime.fromtimestamp(epoch).astimezone()
    jst_dt = datetime.fromtimestamp(epoch, tz=JST)
    cur_local_year = (
        int(now_year) if now_year is not None else datetime.now().astimezone().year
    )
    cur_jst_year = int(now_year) if now_year is not None else datetime.now(tz=JST).year
    local_fmt = (
        "%Y-%m-%d %H:%M"
        if (always_show_year or local_dt.year != cur_local_year)
        else "%m-%d %H:%M"
    )
    jst_fmt = (
        "%Y-%m-%d %H:%M"
        if (always_show_year or jst_dt.year != cur_jst_year)
        else "%m-%d %H:%M"
    )
    return local_dt.strftime(local_fmt), f"JST {jst_dt.strftime(jst_fmt)}"


def _format_short_countdown(seconds: int | None) -> str:
    if seconds is None:
        return "等待重试"
    sec = max(0, int(seconds))
    if sec <= 5:
        return "即将重试"
    if sec < 60:
        return f"{sec}秒后重试"
    if sec < 3600:
        return f"{sec // 60}分后重试"
    return f"{sec // 3600}小时后重试"


def _format_runtime_label(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600} 小时"
    if seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


def _episode_cast_name(ep: dict) -> str:
    return str(ep.get("cast_name") or ep.get("cast") or "").strip()


def _primary_cast_name(ep: dict) -> str:
    cast = _episode_cast_name(ep)
    if not cast:
        return ""
    return cast.split("・")[0].split("/")[0].strip()


def _is_past_episode(ep: dict, now_ts: int) -> bool:
    return services.is_episode_ended(ep, now_ts)


def _notice_stable_key(payload: dict | None) -> str:
    if not isinstance(payload, dict):
        return ""
    nid = payload.get("notice_id")
    if nid:
        return f"nid:{nid}"
    row_id = payload.get("id")
    if row_id is not None:
        return f"id:{row_id}"
    return ""


def _format_notice_local_time(
    value: object,
    *,
    short: bool = False,
    now_year: int | None = None,
) -> str:
    if value is None or value == "":
        return ""
    dt_local: datetime | None = None
    if isinstance(value, (int, float)):
        if value <= 0:
            return ""
        try:
            dt_local = datetime.fromtimestamp(float(value)).astimezone()
        except (OSError, OverflowError, ValueError):
            return ""
    else:
        raw = str(value).strip()
        if not raw:
            return ""
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return raw
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_local = dt.astimezone()
    if short:
        cur_year = int(now_year) if now_year is not None else datetime.now().astimezone().year
        fmt = "%Y-%m-%d %H:%M" if dt_local.year != cur_year else "%m-%d %H:%M"
    else:
        fmt = "%Y-%m-%d %H:%M"
    return dt_local.strftime(fmt)


def _episode_status_text(ep: dict, jobs: list[dict], artifacts: list[dict]) -> str:
    states = {str(j.get("state") or "") for j in jobs}
    if "RUNNING" in states:
        running_modes = {str(j.get("mode") or "") for j in jobs if j.get("state") == "RUNNING"}
        return "补录中" if running_modes == {"vod"} else "录制中"
    if ep.get("is_live") and "BOOKED" in states:
        return "直播中 · 等待启动"
    if ep.get("is_live"):
        return "直播中"
    if "HEALING_WAIT" in states:
        return "等待回放补全"
    if "BOOKED" in states:
        booked_modes = {str(j.get("mode") or "") for j in jobs if j.get("state") == "BOOKED"}
        return "等待补录" if booked_modes == {"vod"} else "已预约"
    if "INTERRUPTED" in states:
        return "待确认"
    if artifacts:
        grades = {str(a.get("grade") or "").upper() for a in artifacts}
        if "COMPLETE" in grades:
            return "已完成"
        if "USABLE" in grades:
            return "可用·含瑕疵"
        return "失败"
    if "FAILED" in states:
        return "失败"
    if "CANCELLED" in states:
        return "已取消"
    arch_state = services.episode_archive_state(ep, int(time.time()))
    if arch_state == "cancelled":
        return "场次已取消"
    if arch_state == "planning":
        return "待定档"
    if arch_state == "available":
        return "可补录回放"
    if arch_state == "converting":
        return "回放转码中"
    if arch_state == "gold_required":
        return "需 Gold 会员"
    if arch_state == "unavailable":
        return "无可用回放"
    return "待开播"


_STATUS_TOOLTIPS: dict[str, str] = {
    "无可用回放": "直播已结束，官方未提供回放或回放已过观看期限",
    "回放转码中": "直播刚结束，官方回放正在转码上架中，可加入等待补录队列",
    "需 Gold 会员": "该回放仅限 NATSLIVE Gold 会员观看",
    "场次已取消": "该场次已被官方取消播出",
    "待定档": "该场次尚处于企划待定档阶段，尚未公布开播时间",
}


def _status_tooltip(status_text: str) -> str:
    return _STATUS_TOOLTIPS.get(str(status_text or ""), "")


class _TitleScrollArea(W.QScrollArea):
    """Height-capped borderless scroll wrapper keeping long inspector titles 100% reachable."""

    def __init__(self, title_lbl: W.QLabel, *, max_height: int = 92) -> None:
        super().__init__()
        self._title_lbl = title_lbl
        self._max_height = max_height
        self.setObjectName("title_scroll")
        self.setWidgetResizable(True)
        self.setFrameShape(W.QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(C.Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(C.Qt.ScrollBarAsNeeded)
        self.setSizePolicy(W.QSizePolicy.Expanding, W.QSizePolicy.Fixed)
        container = W.QWidget()
        container.setObjectName("title_scroll_content")
        c_lay = W.QVBoxLayout(container)
        c_lay.setContentsMargins(0, 0, 0, 0)
        c_lay.setSpacing(0)
        c_lay.addWidget(title_lbl)
        self.setWidget(container)
        self.sync_height()

    def sync_height(self) -> None:
        vw = max(180, self.viewport().width())
        h = (
            self._title_lbl.heightForWidth(vw)
            if self._title_lbl.hasHeightForWidth()
            else self._title_lbl.sizeHint().height()
        )
        if h <= 0:
            h = max(24, self._title_lbl.fontMetrics().lineSpacing() + 4)
        target_h = max(24, min(self._max_height, h + 2))
        if self.height() != target_h or self.maximumHeight() != target_h:
            self.setFixedHeight(target_h)

    def resizeEvent(self, event: G.QResizeEvent) -> None:
        super().resizeEvent(event)
        self.sync_height()


class _ArchiveProbeEmitter(C.QObject):
    finished = C.Signal(str, object, object)


class Window(chrome.FramelessMainWindow):
    """Thin frameless Fluent 3 main window subscribing exclusively to DesktopBackend."""

    _DESIGN_MIN_WIDTH = 940
    _DESIGN_MIN_HEIGHT = 620

    def __init__(
        self,
        backend: services.DesktopBackend,
        *,
        offline: bool = False,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.offline = bool(offline or backend.offline)
        self.tab = "schedule"
        self.key: str = ""
        self._task_subtab: str = "active"
        self._task_subtab_pinned: bool = False
        self._selected_task_job_id: str = ""
        self._selected_task_item: dict | None = None
        self._library_grade_filter: str = "all"
        self._selected_library_item: dict | None = None
        self._selected_notice: dict | None = None
        self._expanded_continuity_art_id: str = ""
        self._expanded_task_tech_key: str = ""
        self._inspector_bound_eid: str = ""
        self._inspector_bound_had_jobs: bool = False
        self._rows: list[tuple[str, dict]] = []
        self._last_table_view_key: tuple | None = None
        self._last_table_fingerprint: tuple | None = None
        self._last_disk_probe_ts: float = 0.0
        self._last_disk_probe_dir: str = ""
        self._last_disk_text: str = "—"
        self._notice_loc_cache: tuple[tuple, float, dict | None] | None = None
        self._archive_probe_eid: str = ""
        self._archive_probe_emitter = _ArchiveProbeEmitter(self)
        self._archive_probe_emitter.finished.connect(
            self._on_archive_probe_finished,
            C.Qt.ConnectionType.QueuedConnection,
        )
        self._quitting = False
        self._shutdown_done = False
        self._deferred_init_done = False
        self._tray_hint_shown = False
        self._banner_sync_error: str = ""
        self._dismissed_sync_error: str = ""
        self._last_sync_at: float | None = None
        self._is_syncing: bool = False
        self._empty_action_kind: str = ""
        self._sort_desc: dict[str, bool] = {"schedule": False, "past": True, "booked": False}
        self._status_timer = C.QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(self._restore_baseline_status)

        # Live watch server state (used by watch_bridge)
        self._watch_lock = threading.Lock()
        self._watch_snapshot: list = []
        self._recent_watch_streams: dict = {}
        self._watch_server = None
        self._watch_recent_ttl_s = 120.0
        self._watch_recent_cap = 8

        # Optional Windows power holder (initialized after first paint in _finish_deferred_init)
        self.power: Power | None = None

        self.setWindowTitle("NATSLIVE Recorder" + ("（离线预览）" if self.offline else ""))
        self.resize(1240, 780)
        self.setMinimumSize(self._DESIGN_MIN_WIDTH, self._DESIGN_MIN_HEIGHT)

        # System theme listener
        self._theme_cb = lambda _mode: self._on_system_theme_changed()
        theme.on_system_change(self._theme_cb)

        self._build_ui()
        self._restore_window_state()
        self._build_tray()
        self._bind_shortcuts()

        self.timer = C.QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.pulse)
        self.timer.start()

        self.render()
        if not self.offline:
            if not self._rows:
                self._empty_action_kind = ""
                self.empty_state.configure(
                    "arrow_clockwise",
                    "正在获取最新节目表…",
                    "正在同步近期直播与回放排期，请稍候片刻。",
                )
            C.QTimer.singleShot(0, self._finish_deferred_init)

    def _finish_deferred_init(self) -> None:
        """Complete non-first-paint startup work (power helper + async schedule sync)."""
        if self._shutdown_done or self._quitting or self._deferred_init_done:
            return
        self._deferred_init_done = True
        if self.offline:
            return
        if self.power is None:
            try:
                self.power = Power()
            except Exception as exc:
                LOG.warning("Power helper unavailable: %s", exc)
        try:
            snap = self.backend.snapshot()
        except Exception:
            snap = {}
        already_synced = bool(
            snap.get("syncing")
            or snap.get("last_sync_at") is not None
            or str(snap.get("sync_error") or "").strip()
        )
        if already_synced:
            return
        try:
            started = bool(self.backend.refresh_schedule_async(enrich_public=True))
        except Exception as exc:
            LOG.warning("deferred refresh_schedule_async failed: %s", exc)
            started = False
        if not started and not self._rows:
            self.render()

    # ── UI Construction ───────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = W.QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = W.QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Integrated frameless AppBar (spans full width at top, acts as draggable caption bar)
        appbar = W.QFrame()
        appbar.setObjectName("appbar")
        ab_lay = W.QHBoxLayout(appbar)
        ab_lay.setContentsMargins(10, 5, 4, 5)
        ab_lay.setSpacing(4)
        self.appbar = appbar

        logo = widgets.label("NATSLIVE", "logo")
        ab_lay.addWidget(logo)
        if self.offline:
            badge = W.QLabel("离线预览")
            badge.setObjectName("tz_tag")
            ab_lay.addWidget(badge)

        capsule = W.QFrame()
        capsule.setObjectName("nav_capsule")
        cap_lay = W.QHBoxLayout(capsule)
        cap_lay.setContentsMargins(3, 2, 3, 2)
        cap_lay.setSpacing(1)
        self.tab_buttons: dict[str, W.QPushButton] = {}
        for idx, (tab_key, label_text) in enumerate(
            (
                ("schedule", "节目表"),
                ("past", "过往回放"),
                ("booked", "任务中心"),
                ("library", "成片库"),
                ("notices", "通知"),
            ),
            start=1,
        ):
            btn = W.QPushButton(label_text)
            btn.setObjectName("tab")
            btn.setCheckable(True)
            btn.setAutoExclusive(False)
            btn.setFocusPolicy(C.Qt.StrongFocus)
            btn.setToolTip(f"{label_text}（Ctrl+{idx}）")
            btn.setCursor(C.Qt.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, k=tab_key: self.set_tab(k))
            cap_lay.addWidget(btn)
            self.tab_buttons[tab_key] = btn
        self.tab_buttons["schedule"].setChecked(True)
        ab_lay.addWidget(capsule)
        ab_lay.addStretch()

        self.auth_btn = widgets.button("待接入账号", self._open_auth_dialog, "auth_pill")
        if self.offline:
            self.auth_btn.setVisible(False)
        ab_lay.addWidget(self.auth_btn)

        self.diag_btn = W.QPushButton()
        self.diag_btn.setObjectName("icon_btn")
        self.diag_btn.setFixedSize(32, 32)
        self.diag_btn.setToolTip(
            "环境自检（离线预览模式下不可用）" if self.offline else "环境自检"
        )
        self.diag_btn.setAccessibleName("环境自检")
        self.diag_btn.setCursor(C.Qt.PointingHandCursor)
        self.diag_btn.setEnabled(not self.offline)
        self.diag_btn.clicked.connect(self._open_diagnostics_dialog)
        ab_lay.addWidget(self.diag_btn)

        self.library_btn = W.QPushButton()
        self.library_btn.setObjectName("icon_btn")
        self.library_btn.setFixedSize(32, 32)
        self.library_btn.setToolTip(
            "成片与存储（离线预览模式下不可用）" if self.offline else "成片与存储"
        )
        self.library_btn.setAccessibleName("成片与存储")
        self.library_btn.setCursor(C.Qt.PointingHandCursor)
        self.library_btn.setEnabled(not self.offline)
        self.library_btn.clicked.connect(self._open_library_dialog)
        ab_lay.addWidget(self.library_btn)

        self.settings_btn = W.QPushButton()
        self.settings_btn.setObjectName("icon_btn")
        self.settings_btn.setFixedSize(32, 32)
        self.settings_btn.setToolTip("设置")
        self.settings_btn.setAccessibleName("设置")
        self.settings_btn.setCursor(C.Qt.PointingHandCursor)
        self.settings_btn.clicked.connect(self._open_settings_dialog)
        ab_lay.addWidget(self.settings_btn)

        self.theme_btn = W.QPushButton()
        self.theme_btn.setObjectName("icon_btn")
        self.theme_btn.setFixedSize(32, 32)
        self.theme_btn.setToolTip("切换亮色 / 深色主题")
        self.theme_btn.setAccessibleName("切换主题")
        self.theme_btn.setCursor(C.Qt.PointingHandCursor)
        self.theme_btn.clicked.connect(self._toggle_theme)
        ab_lay.addWidget(self.theme_btn)

        ctrl_sep = W.QFrame()
        ctrl_sep.setObjectName("window_ctrl_sep")
        ctrl_sep.setFixedSize(1, 18)
        ab_lay.addWidget(ctrl_sep)

        self.window_controls = chrome.WindowControlsBar(self)
        ab_lay.addWidget(self.window_controls)
        self.set_frameless_titlebar(appbar, controls=self.window_controls)
        outer.addWidget(appbar)

        body_wrap = W.QWidget()
        body_lay = W.QVBoxLayout(body_wrap)
        body_lay.setContentsMargins(16, 4, 16, 10)
        body_lay.setSpacing(8)
        outer.addWidget(body_wrap, 1)

        # MonitorBar
        self.monitor_bar = widgets.MonitorBar()
        self.monitor_bar.card_clicked.connect(self._on_monitor_card_clicked)
        body_lay.addWidget(self.monitor_bar)

        # Persistent actionable error/alert banner (P0-2)
        self.alert_banner = widgets.InlineBanner()
        self.alert_banner.dismissed.connect(self._on_alert_banner_dismissed)
        body_lay.addWidget(self.alert_banner)

        # Toolbar (context-driven per tab, P1-5)
        toolbar = W.QFrame()
        toolbar.setObjectName("toolbar")
        tb_lay = W.QHBoxLayout(toolbar)
        tb_lay.setContentsMargins(0, 0, 0, 0)
        tb_lay.setSpacing(8)

        self.search_edit = W.QLineEdit()
        self.search_edit.setObjectName("search_edit")
        self.search_edit.setAccessibleName("搜索节目或记录")
        self.search_edit.setPlaceholderText("搜索标题 / 系列 / 出演者（Ctrl+F）")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMaximumWidth(520)
        self.search_edit.textChanged.connect(lambda _t: self.render())
        tb_lay.addWidget(self.search_edit, 1)

        self.only_follows_chk = W.QCheckBox("只看关注")
        self.only_follows_chk.setObjectName("filter_chip")
        self.only_follows_chk.setCursor(C.Qt.PointingHandCursor)
        self.only_follows_chk.toggled.connect(lambda _c: self.render())
        tb_lay.addWidget(self.only_follows_chk)

        tb_lay.addStretch(1)

        self.mark_read_btn = widgets.button("全部已读", self._mark_all_read)
        tb_lay.addWidget(self.mark_read_btn)

        self.open_library_root_btn = widgets.button("成片与存储", self._open_library_dialog)
        self.open_library_root_btn.setEnabled(not self.offline)
        self.open_library_root_btn.setToolTip(
            "成片与存储（离线预览模式下不可用）" if self.offline else "打开成片与存储管理"
        )
        self.open_library_root_btn.setVisible(False)
        tb_lay.addWidget(self.open_library_root_btn)

        self.refresh_btn = W.QPushButton()
        self.refresh_btn.setObjectName("icon_btn")
        self.refresh_btn.setFixedSize(32, 32)
        self.refresh_btn.setToolTip(
            "刷新节目表（离线预览模式下不可用）" if self.offline else "刷新节目表（F5）"
        )
        self.refresh_btn.setAccessibleName("刷新节目表")
        self.refresh_btn.setCursor(C.Qt.PointingHandCursor)
        self.refresh_btn.setEnabled(not self.offline)
        self.refresh_btn.clicked.connect(self._refresh_schedule)
        tb_lay.addWidget(self.refresh_btn)

        # Secondary button so only the Inspector's contextual action holds the single solid green Primary CTA.
        self.add_btn = widgets.button("添加", self._open_add_episode_dialog)
        self.add_btn.setToolTip(
            "按场次号添加（离线预览模式下不可用）"
            if self.offline
            else "按节目链接或场次号添加"
        )
        self.add_btn.setEnabled(not self.offline)
        tb_lay.addWidget(self.add_btn)
        body_lay.addWidget(toolbar)

        # Main Splitter: Left Table + Right Inspector
        splitter = W.QSplitter(C.Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(10)
        self.main_splitter = splitter

        left_sheet = W.QFrame()
        left_sheet.setObjectName("sheet")
        left_sheet.setMinimumWidth(480)
        left_lay = W.QVBoxLayout(left_sheet)
        left_lay.setContentsMargins(1, 1, 1, 1)
        left_lay.setSpacing(0)

        # Context sub-tab strip for Task Hub (4 buckets) & Library (grade filter)
        self.subtab_bar = W.QFrame()
        self.subtab_bar.setObjectName("subtab_bar")
        stb_lay = W.QHBoxLayout(self.subtab_bar)
        stb_lay.setContentsMargins(10, 6, 10, 6)
        stb_lay.setSpacing(6)

        self.task_subtab_wrap = W.QWidget()
        ts_lay = W.QHBoxLayout(self.task_subtab_wrap)
        ts_lay.setContentsMargins(0, 0, 0, 0)
        ts_lay.setSpacing(4)
        self.task_subtab_buttons: dict[str, W.QPushButton] = {}
        for sub_key, sub_label in (
            ("active", "进行中"),
            ("scheduled", "预约守候"),
            ("queued", "排队下载"),
            ("attention", "异常"),
        ):
            sbtn = W.QPushButton(sub_label)
            sbtn.setObjectName("subtab")
            sbtn.setCheckable(True)
            sbtn.setAutoExclusive(False)
            sbtn.setFocusPolicy(C.Qt.StrongFocus)
            sbtn.setCursor(C.Qt.PointingHandCursor)
            sbtn.clicked.connect(lambda _c=False, k=sub_key: self._set_task_subtab(k, pinned=True))
            ts_lay.addWidget(sbtn)
            self.task_subtab_buttons[sub_key] = sbtn
        self.task_subtab_buttons["active"].setChecked(True)
        ts_lay.addStretch(1)
        stb_lay.addWidget(self.task_subtab_wrap, 1)

        self.library_filter_wrap = W.QWidget()
        lf_lay = W.QHBoxLayout(self.library_filter_wrap)
        lf_lay.setContentsMargins(0, 0, 0, 0)
        lf_lay.setSpacing(4)
        self.library_filter_buttons: dict[str, W.QPushButton] = {}
        for f_key, f_label in (("all", "全部"), ("COMPLETE", "完整"), ("USABLE", "含瑕疵")):
            fbtn = W.QPushButton(f_label)
            fbtn.setObjectName("subtab")
            fbtn.setCheckable(True)
            fbtn.setAutoExclusive(False)
            fbtn.setFocusPolicy(C.Qt.StrongFocus)
            fbtn.setCursor(C.Qt.PointingHandCursor)
            fbtn.clicked.connect(lambda _c=False, k=f_key: self._set_library_filter(k))
            lf_lay.addWidget(fbtn)
            self.library_filter_buttons[f_key] = fbtn
        self.library_filter_buttons["all"].setChecked(True)
        lf_lay.addStretch(1)
        stb_lay.addWidget(self.library_filter_wrap, 1)

        self.subtab_bar.setVisible(False)
        left_lay.addWidget(self.subtab_bar)

        self.left_stack = W.QStackedWidget()
        self.table = W.QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["时间 ↑", "节目", "状态"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(52)
        self.table.setSelectionBehavior(W.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(W.QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setFocusPolicy(C.Qt.StrongFocus)
        self.table.setAccessibleName("列表")
        self.table.setMouseTracking(True)
        self.table.viewport().setMouseTracking(True)
        self.table.setProperty("_hovered_row", -1)
        self.table.setContextMenuPolicy(C.Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_table_context_menu)
        hdr = self.table.horizontalHeader()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, W.QHeaderView.Fixed)
        hdr.setSectionResizeMode(1, W.QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, W.QHeaderView.Fixed)
        hdr.setSectionsClickable(True)
        hdr.sectionClicked.connect(self._on_header_clicked)
        self.table.setColumnWidth(0, 118)
        self.table.setColumnWidth(2, 160)
        self.table.setItemDelegateForColumn(0, widgets.TimeOrReadDelegate(self.table))
        self.table.setItemDelegateForColumn(1, widgets.EpisodeDelegate(self.table))
        self.table.setItemDelegateForColumn(2, widgets.StatusBadgeDelegate(self.table))
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.cellClicked.connect(self._on_table_cell_clicked)
        self.table.installEventFilter(self)
        self.table.viewport().installEventFilter(self)

        self.empty_state = widgets.EmptyStateWidget()
        self.empty_state.action_triggered.connect(self._on_empty_state_action)
        self.left_stack.addWidget(self.table)
        self.left_stack.addWidget(self.empty_state)
        left_lay.addWidget(self.left_stack, 1)
        splitter.addWidget(left_sheet)

        # Right Inspector (stacked empty state vs detail content — zero fake skeleton, P2-9)
        right_sheet = W.QFrame()
        right_sheet.setObjectName("sheet")
        right_sheet.setMinimumWidth(340)
        right_sheet.setMaximumWidth(680)
        right_outer = W.QVBoxLayout(right_sheet)
        right_outer.setContentsMargins(1, 1, 1, 1)
        right_outer.setSpacing(0)

        self.inspector_stack = W.QStackedWidget()
        self.inspector_empty = widgets.EmptyStateWidget()
        self.inspector_empty.configure(
            "calendar_search",
            "选择一个节目",
            "点击左侧任意条目查看简介、状态与录制配置",
        )
        self.inspector_stack.addWidget(self.inspector_empty)

        self.inspector_content = W.QWidget()
        ic_lay = W.QVBoxLayout(self.inspector_content)
        ic_lay.setContentsMargins(0, 0, 0, 0)
        ic_lay.setSpacing(0)

        # Sticky inspector header (UX-10 + follow/unfollow moved here per UX-13)
        self.inspector_header = W.QFrame()
        self.inspector_header.setObjectName("inspector_header")
        ih_lay = W.QVBoxLayout(self.inspector_header)
        ih_lay.setContentsMargins(20, 14, 20, 12)
        ih_lay.setSpacing(6)

        head_top = W.QHBoxLayout()
        head_top.setContentsMargins(0, 0, 0, 0)
        head_top.setSpacing(8)
        self.status_pill = widgets.StatusPill("")
        head_top.addWidget(self.status_pill)
        head_top.addStretch(1)
        self.follow_btn = widgets.button("关注", self._toggle_follow_current, "follow_toggle")
        self.follow_btn.setProperty("followed", "false")
        self.follow_btn.setToolTip("关注当前节目出演者")
        head_top.addWidget(self.follow_btn)
        ih_lay.addLayout(head_top)

        series_row = W.QHBoxLayout()
        series_row.setSpacing(6)
        self.series_lbl = widgets.label("", "section_title", wrap=True)
        series_row.addWidget(self.series_lbl, 1)
        self.custom_folder_btn = W.QPushButton()
        self.custom_folder_btn.setObjectName("icon_btn")
        self.custom_folder_btn.setFixedSize(28, 28)
        self.custom_folder_btn.setToolTip("自定义系列目录名")
        self.custom_folder_btn.setAccessibleName("自定义系列目录名")
        self.custom_folder_btn.setCursor(C.Qt.PointingHandCursor)
        self.custom_folder_btn.clicked.connect(self._edit_custom_program_folder)
        series_row.addWidget(self.custom_folder_btn)
        ih_lay.addLayout(series_row)

        self.title_lbl = widgets.label("请选择左侧节目", "headline", wrap=True)
        self.title_lbl.setTextInteractionFlags(C.Qt.TextSelectableByMouse)
        self.title_scroll = _TitleScrollArea(self.title_lbl, max_height=92)
        ih_lay.addWidget(self.title_scroll)

        self.cast_lbl = widgets.label("", "muted", wrap=True)
        ih_lay.addWidget(self.cast_lbl)

        self.time_lbl = widgets.label("", "mono", wrap=True)
        ih_lay.addWidget(self.time_lbl)
        ic_lay.addWidget(self.inspector_header)

        scroll = W.QScrollArea()
        scroll.setWidgetResizable(True)
        self.inspector_scroll = scroll
        side = W.QWidget()
        side.setObjectName("side")
        s_lay = W.QVBoxLayout(side)
        s_lay.setContentsMargins(20, 12, 20, 16)
        s_lay.setSpacing(10)

        # Info-styled hint (de-overloads brand green, P2-10)
        self.multi_cam_lbl = widgets.label("", "info_hint", wrap=True)
        self.multi_cam_lbl.setVisible(False)
        s_lay.addWidget(self.multi_cam_lbl)

        self.desc_edit = W.QTextEdit()
        self.desc_edit.setReadOnly(True)
        self.desc_edit.setMaximumHeight(110)
        s_lay.addWidget(self.desc_edit)

        self.desc_empty_lbl = widgets.label("暂无官方简介", "tertiary")
        self.desc_empty_lbl.setVisible(False)
        s_lay.addWidget(self.desc_empty_lbl)

        # Task Hub live telemetry & error details card
        self.task_detail_card = W.QFrame()
        self.task_detail_card.setObjectName("card")
        td_lay = W.QVBoxLayout(self.task_detail_card)
        td_lay.setContentsMargins(12, 10, 12, 10)
        td_lay.setSpacing(8)
        self.task_detail_title = widgets.label("任务状态", "section_title")
        td_lay.addWidget(self.task_detail_title)
        self.task_progress_bar = W.QProgressBar()
        self.task_progress_bar.setObjectName("task_progress")
        self.task_progress_bar.setTextVisible(False)
        self.task_progress_bar.setFixedHeight(6)
        self.task_progress_bar.setVisible(False)
        td_lay.addWidget(self.task_progress_bar)
        self.task_metrics_lbl = widgets.label("", "mono", wrap=True)
        td_lay.addWidget(self.task_metrics_lbl)
        self.task_error_lbl = widgets.label("", "alert", wrap=True)
        self.task_error_lbl.setVisible(False)
        td_lay.addWidget(self.task_error_lbl)
        self.task_suggestion_lbl = widgets.label("", "muted", wrap=True)
        self.task_suggestion_lbl.setVisible(False)
        td_lay.addWidget(self.task_suggestion_lbl)
        self.task_tech_toggle = W.QPushButton("展开技术详情 ▸")
        self.task_tech_toggle.setObjectName("advanced_toggle")
        self.task_tech_toggle.setCursor(C.Qt.PointingHandCursor)
        self.task_tech_toggle.clicked.connect(self._toggle_task_tech_panel)
        self.task_tech_toggle.setVisible(False)
        td_lay.addWidget(self.task_tech_toggle)
        self.task_tech_box = W.QPlainTextEdit()
        self.task_tech_box.setReadOnly(True)
        self.task_tech_box.setMaximumHeight(96)
        self.task_tech_box.setVisible(False)
        td_lay.addWidget(self.task_tech_box)
        self.task_detail_card.setVisible(False)
        s_lay.addWidget(self.task_detail_card)

        # Library continuity & TS manifest gap correspondence drawer (FB-BUG-03)
        self.continuity_panel_wrap = W.QWidget()
        cp_lay = W.QVBoxLayout(self.continuity_panel_wrap)
        cp_lay.setContentsMargins(0, 0, 0, 0)
        cp_lay.setSpacing(6)
        self.continuity_toggle = W.QPushButton("展开原 TS 分片对照明细 ▸")
        self.continuity_toggle.setObjectName("advanced_toggle")
        self.continuity_toggle.setCursor(C.Qt.PointingHandCursor)
        self.continuity_toggle.clicked.connect(self._toggle_continuity_panel)
        cp_lay.addWidget(self.continuity_toggle)
        self.continuity_tech_frame = W.QFrame()
        self.continuity_tech_frame.setObjectName("advanced_panel")
        ct_lay = W.QVBoxLayout(self.continuity_tech_frame)
        ct_lay.setContentsMargins(10, 8, 10, 8)
        ct_lay.setSpacing(6)
        self.continuity_tech_edit = W.QPlainTextEdit()
        self.continuity_tech_edit.setObjectName("continuity_tech_edit")
        self.continuity_tech_edit.setReadOnly(True)
        self.continuity_tech_edit.setLineWrapMode(W.QPlainTextEdit.NoWrap)
        self.continuity_tech_edit.setMaximumHeight(130)
        ct_lay.addWidget(self.continuity_tech_edit)
        ct_btn_row = W.QHBoxLayout()
        ct_btn_row.setContentsMargins(0, 0, 0, 0)
        ct_btn_row.addStretch(1)
        self.copy_continuity_btn = widgets.button("复制对照明细", self._copy_continuity_technical)
        ct_btn_row.addWidget(self.copy_continuity_btn)
        ct_lay.addLayout(ct_btn_row)
        self.continuity_tech_frame.setVisible(False)
        cp_lay.addWidget(self.continuity_tech_frame)
        self.continuity_panel_wrap.setVisible(False)
        s_lay.addWidget(self.continuity_panel_wrap)

        # Booking configuration block
        self.booking_group = W.QWidget()
        bg_lay = W.QVBoxLayout(self.booking_group)
        bg_lay.setContentsMargins(0, 0, 0, 0)
        bg_lay.setSpacing(8)
        bg_lay.addWidget(widgets.Divider())
        self.booking_title_lbl = widgets.label("录制配置", "section_title")
        bg_lay.addWidget(self.booking_title_lbl)

        mode_row = W.QHBoxLayout()
        mode_lbl = widgets.label("录制模式", "muted")
        mode_row.addWidget(mode_lbl)
        mode_row.addStretch()
        self.mode_box = W.QComboBox()
        self.mode_box.setObjectName("inspector_mode_combo")
        self.mode_box.setAccessibleName("录制模式")
        mode_lbl.setBuddy(self.mode_box)
        for text, val in widgets.BOOKING_MODE_OPTIONS:
            self.mode_box.addItem(text, val)
        self.mode_box.setMinimumWidth(160)
        self.mode_box.currentIndexChanged.connect(lambda _idx: self._sync_booking_action_labels())
        mode_row.addWidget(self.mode_box)
        bg_lay.addLayout(mode_row)

        cam_row = W.QHBoxLayout()
        cam_lbl = widgets.label("录制机位", "muted")
        cam_row.addWidget(cam_lbl)
        cam_row.addStretch()
        self.cam_combo = W.QComboBox()
        self.cam_combo.setObjectName("inspector_cam_combo")
        self.cam_combo.setAccessibleName("录制机位")
        cam_lbl.setBuddy(self.cam_combo)
        for text, val in widgets.BOOKING_CAMERA_OPTIONS:
            self.cam_combo.addItem(text, val)
        self.cam_combo.setMinimumWidth(160)
        cam_row.addWidget(self.cam_combo)
        bg_lay.addLayout(cam_row)

        self.auto_replay_chk = widgets.SwitchCheckBox("直播瑕疵或失败时自动回放补全")
        self.auto_replay_chk.setChecked(True)
        bg_lay.addWidget(self.auto_replay_chk)

        # Default-collapsed advanced single-episode overrides
        self.adv_toggle = W.QPushButton("单场高级覆盖 ▸")
        self.adv_toggle.setObjectName("advanced_toggle")
        self.adv_toggle.setCursor(C.Qt.PointingHandCursor)
        self.adv_toggle.clicked.connect(self._toggle_advanced_panel)
        bg_lay.addWidget(self.adv_toggle)

        self.adv_panel = W.QFrame()
        self.adv_panel.setObjectName("advanced_panel")
        self.adv_panel.setVisible(False)
        ap_lay = W.QFormLayout(self.adv_panel)
        ap_lay.setContentsMargins(12, 10, 12, 10)
        ap_lay.setSpacing(8)

        self.quality_override_combo = W.QComboBox()
        self.quality_override_combo.setObjectName("quality_override_combo")
        for label_text, val in _QUALITY_OPTIONS:
            self.quality_override_combo.addItem(label_text, val)
        ap_lay.addRow("单场画质覆盖", self.quality_override_combo)

        self.runtime_override_combo = W.QComboBox()
        self.runtime_override_combo.setObjectName("runtime_override_combo")
        self.runtime_override_combo.addItem("跟随全局", None)
        for sec in services.RUNTIME_PRESETS_S:
            self.runtime_override_combo.addItem(_format_runtime_label(sec), sec)
        ap_lay.addRow("单场最长时长", self.runtime_override_combo)
        bg_lay.addWidget(self.adv_panel)
        s_lay.addWidget(self.booking_group)

        # Artifact summary block
        self.artifact_box = W.QFrame()
        self.artifact_box.setObjectName("card")
        ab_inner = W.QVBoxLayout(self.artifact_box)
        ab_inner.setContentsMargins(12, 10, 12, 10)
        ab_inner.setSpacing(4)
        ab_inner.addWidget(widgets.label("已生成成片", "section_title"))
        self.artifact_summary_lbl = widgets.label("", "muted", wrap=True)
        ab_inner.addWidget(self.artifact_summary_lbl)
        self.artifact_box.setVisible(False)
        s_lay.addWidget(self.artifact_box)

        s_lay.addStretch()
        scroll.setWidget(side)
        ic_lay.addWidget(scroll, 1)

        # Sticky inspector footer actions
        actions = W.QFrame()
        actions.setObjectName("inspector_actions")
        self.inspector_actions = actions
        act_lay = W.QVBoxLayout(actions)
        act_lay.setContentsMargins(16, 12, 16, 12)
        act_lay.setSpacing(8)

        self.view_episode_btn = widgets.button("查看对应节目", self._open_notice_episode, "primary")
        self.view_episode_btn.setVisible(False)
        act_lay.addWidget(self.view_episode_btn)

        notice_fix_row = W.QHBoxLayout()
        self.notice_retry_btn = widgets.button("重试刷新", self._refresh_schedule, "primary")
        self.notice_retry_btn.setVisible(False)
        self.notice_diag_btn = widgets.button("打开环境自检", self._open_diagnostics_dialog)
        self.notice_diag_btn.setVisible(False)
        notice_fix_row.addWidget(self.notice_retry_btn)
        notice_fix_row.addWidget(self.notice_diag_btn)
        act_lay.addLayout(notice_fix_row)

        self.watch_btn = widgets.button(
            "边录边看 ▾", lambda _checked=False: watch_bridge.open_watch_live_menu(self), "primary"
        )
        self.watch_btn.setObjectName("watch_btn")
        self.watch_btn.setVisible(False)
        act_lay.addWidget(self.watch_btn)

        file_row = W.QHBoxLayout()
        self.open_video_btn = widgets.button("打开视频", self._open_selected_video, "primary")
        self.open_video_btn.setVisible(False)
        self.open_folder_btn = widgets.button("打开所在文件夹", self._open_selected_folder)
        self.open_folder_btn.setVisible(False)
        file_row.addWidget(self.open_video_btn, 2)
        file_row.addWidget(self.open_folder_btn, 1)
        act_lay.addLayout(file_row)

        lib_extra_row = W.QHBoxLayout()
        self.rebook_vod_btn = widgets.button("重新补录", self._rebook_selected_library_vod)
        self.rebook_vod_btn.setVisible(False)
        self.recycle_library_btn = widgets.button(
            "移入回收站", self._recycle_selected_library_item, "subtle_danger"
        )
        self.recycle_library_btn.setVisible(False)
        lib_extra_row.addWidget(self.rebook_vod_btn, 1)
        lib_extra_row.addWidget(self.recycle_library_btn, 1)
        act_lay.addLayout(lib_extra_row)

        task_act_row = W.QHBoxLayout()
        self.task_retry_btn = widgets.button("立即重试", self._retry_selected_task, "primary")
        self.task_retry_btn.setVisible(False)
        self.task_cancel_btn = widgets.button("停止录制", self._cancel_selected_task, "danger")
        self.task_cancel_btn.setVisible(False)
        self.task_dismiss_btn = widgets.button(
            "移除异常", self._dismiss_selected_task, "subtle_danger"
        )
        self.task_dismiss_btn.setVisible(False)
        task_act_row.addWidget(self.task_retry_btn, 2)
        task_act_row.addWidget(self.task_cancel_btn, 1)
        task_act_row.addWidget(self.task_dismiss_btn, 1)
        act_lay.addLayout(task_act_row)

        self.task_open_episode_btn = widgets.button(
            "查看原节目", self._open_selected_task_episode
        )
        self.task_open_episode_btn.setVisible(False)
        act_lay.addWidget(self.task_open_episode_btn)

        book_row = W.QHBoxLayout()
        self.book_btn = widgets.button("预约录制", self._book_selected, "primary")
        self.cancel_btn = widgets.button("取消预约", self._cancel_selected, "subtle_danger")
        book_row.addWidget(self.book_btn, 2)
        book_row.addWidget(self.cancel_btn, 1)
        act_lay.addLayout(book_row)

        self.check_archive_btn = widgets.button(
            "重新检查回放状态", self._check_selected_archive_status
        )
        self.check_archive_btn.setObjectName("check_archive_btn")
        self.check_archive_btn.setVisible(False)
        act_lay.addWidget(self.check_archive_btn)

        ic_lay.addWidget(actions)
        self.inspector_stack.addWidget(self.inspector_content)
        right_outer.addWidget(self.inspector_stack, 1)

        splitter.addWidget(right_sheet)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([720, 380])
        body_lay.addWidget(splitter, 1)

        # StatusBar
        status_bar = W.QFrame()
        status_bar.setObjectName("statusbar")
        st_lay = W.QHBoxLayout(status_bar)
        st_lay.setContentsMargins(2, 2, 2, 0)
        self.status = widgets.label(self._baseline_status_text(), "muted")
        st_lay.addWidget(self.status, 1)
        body_lay.addWidget(status_bar)

        self.refresh_theme()

    def _build_tray(self) -> None:
        self.tray: W.QSystemTrayIcon | None = None
        if self.offline or not W.QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = W.QSystemTrayIcon(icons.icon("record", 16, color="brand"), self)
        tray.setToolTip("NATSLIVE Recorder")
        menu = W.QMenu(self)
        menu.addAction("显示主窗口", lambda _checked=False: self.restore())
        menu.addSeparator()
        menu.addAction("退出", lambda _checked=False: self.quit_app())
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self.tray = tray

    def _bind_shortcuts(self) -> None:
        find_sc = G.QShortcut(G.QKeySequence("Ctrl+F"), self)
        find_sc.activated.connect(self.search_edit.setFocus)
        refresh_sc = G.QShortcut(G.QKeySequence("F5"), self)
        refresh_sc.activated.connect(self._refresh_schedule)
        self._tab_shortcuts: list[G.QShortcut] = []
        for idx, tab_key in enumerate(
            ("schedule", "past", "booked", "library", "notices"), start=1
        ):
            sc = G.QShortcut(G.QKeySequence(f"Ctrl+{idx}"), self)
            sc.activated.connect(lambda k=tab_key: self.set_tab(k))
            self._tab_shortcuts.append(sc)

    def _baseline_status_text(self) -> str:
        if self.offline:
            return "离线预览模式"
        if self._is_syncing:
            return "正在后台刷新节目表…"
        if self._last_sync_at is not None:
            t_str = datetime.fromtimestamp(self._last_sync_at).astimezone().strftime("%H:%M")
            return f"就绪 · 上次刷新 {t_str}"
        return "就绪"

    def _restore_baseline_status(self) -> None:
        self._status_timer.stop()
        self.status.setText(self._baseline_status_text())
        self.status.setObjectName("muted")
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)

    def set_status(self, text: str, *, level: str = "info", ttl_ms: int = 4000) -> None:
        """Display a transient status bar feedback message that auto-clears to baseline."""
        self.status.setText(text)
        role_map = {"error": "alert", "success": "teal", "warning": "muted", "info": "muted"}
        self.status.setObjectName(role_map.get(level, "muted"))
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)
        if ttl_ms > 0:
            self._status_timer.start(ttl_ms)
        else:
            self._status_timer.stop()

    def _on_alert_banner_dismissed(self) -> None:
        # Record the exact error currently shown on the banner so a newer error is never swallowed.
        if self._banner_sync_error:
            self._dismissed_sync_error = self._banner_sync_error
        self._banner_sync_error = ""

    def _on_header_clicked(self, logical_index: int) -> None:
        if logical_index == 0 and self.tab in ("schedule", "past"):
            self._sort_desc[self.tab] = not self._sort_desc.get(self.tab, False)
            self.render()

    # ── Theme & Icons ─────────────────────────────────────────────────────

    def _on_system_theme_changed(self) -> None:
        pref = str(self.backend.get_setting("ui_theme") or "system")
        if pref == "system":
            theme.apply_theme(W.QApplication.instance(), "system")
            self.refresh_theme()

    def refresh_theme(self) -> None:
        mode = theme.current_mode()
        pref = theme.normalize_theme_pref(self.backend.get_setting("ui_theme"))
        pref_label = {"system": "跟随系统", "dark": "深色", "light": "浅色"}[pref]
        theme_icon_name = {"system": "dark_theme", "light": "sun", "dark": "moon"}[pref]
        self.theme_btn.setToolTip(f"切换主题（当前：{pref_label}）")
        self.theme_btn.setIcon(
            icons.icon(theme_icon_name, 16, color="text-secondary", mode=mode)
        )
        self.monitor_bar.refresh_icons()
        self.alert_banner.refresh_icons()
        self.empty_state.refresh_icons()
        self.inspector_empty.refresh_icons()
        self.refresh_btn.setIcon(
            icons.icon("arrow_clockwise", 16, color="text-secondary", mode=mode)
        )
        self.add_btn.setIcon(
            icons.icon("add", 14, color="text-primary", mode=mode)
        )
        self.settings_btn.setIcon(
            icons.icon("settings", 16, color="text-secondary", mode=mode)
        )
        self.diag_btn.setIcon(icons.icon("wrench", 16, color="text-secondary", mode=mode))
        self.library_btn.setIcon(
            icons.icon("film", 16, color="text-secondary", mode=mode)
        )
        self.custom_folder_btn.setIcon(
            icons.icon("edit", 15, color="text-secondary", mode=mode)
        )
        self.window_controls.refresh_icons(mode)
        cur_ep = (
            self.backend.get_episode(self.key)
            if self.tab in ("schedule", "past") and self.key
            else None
        )
        self._sync_follow_buttons(cur_ep)

    def _toggle_theme(self, _checked: bool = False) -> None:
        cur_pref = theme.normalize_theme_pref(self.backend.get_setting("ui_theme"))
        cycle = {"system": "dark", "dark": "light", "light": "system"}
        next_pref = cycle[cur_pref]
        try:
            self.backend.update_settings({"ui_theme": next_pref})
        except Exception as exc:
            uerr = services.humanize_error(exc)
            self.set_status(f"切换主题失败：{uerr.summary}", level="error")
            return
        theme.apply_theme(W.QApplication.instance(), next_pref)
        self.refresh_theme()
        pref_label = {"system": "跟随系统", "dark": "深色", "light": "浅色"}[next_pref]
        self.set_status(f"已切换为{pref_label}主题", level="info")

    # ── Navigation & Filtering ────────────────────────────────────────────

    def set_tab(self, tab_key: str) -> None:
        if tab_key not in self.tab_buttons:
            return
        if tab_key != self.tab:
            self.key = ""
            self._selected_task_job_id = ""
            self._selected_task_item = None
            self._selected_library_item = None
            self._selected_notice = None
            self._inspector_bound_eid = ""
            self._inspector_bound_had_jobs = False
            if tab_key == "booked":
                self._task_subtab_pinned = False
            self.table.blockSignals(True)
            self.table.clearSelection()
            sm = self.table.selectionModel()
            if sm is not None:
                sm.clearCurrentIndex()
            self.table.blockSignals(False)
        self.tab = tab_key
        for k, btn in self.tab_buttons.items():
            btn.setChecked(k == tab_key)
        self.render()

    def set_task_view(self, subtab: str) -> None:
        if subtab in self.task_subtab_buttons:
            self._task_subtab = subtab
            self._task_subtab_pinned = True
            for k, b in self.task_subtab_buttons.items():
                b.setChecked(k == subtab)
        if self.tab != "booked":
            self.key = ""
            self._selected_task_job_id = ""
            self._selected_task_item = None
            self._selected_library_item = None
            self._selected_notice = None
            self._inspector_bound_eid = ""
            self._inspector_bound_had_jobs = False
            self.tab = "booked"
            for k, btn in self.tab_buttons.items():
                btn.setChecked(k == "booked")
        self.render()

    def _set_task_subtab(self, subtab: str, *, pinned: bool = True) -> None:
        if subtab not in self.task_subtab_buttons:
            return
        if subtab != self._task_subtab:
            self._selected_task_job_id = ""
            self._selected_task_item = None
        self._task_subtab = subtab
        if pinned:
            self._task_subtab_pinned = True
        for k, btn in self.task_subtab_buttons.items():
            btn.setChecked(k == subtab)
        self.render()

    def _set_library_filter(self, grade_key: str) -> None:
        if grade_key not in self.library_filter_buttons:
            return
        self._library_grade_filter = grade_key
        for k, btn in self.library_filter_buttons.items():
            btn.setChecked(k == grade_key)
        self.render()

    def select_episode(self, eid: str) -> None:
        target = str(eid or "").strip()
        self.key = target
        if not target:
            self._render_inspector()
            return
        if self.tab in ("schedule", "past"):
            for idx, (kind, payload) in enumerate(self._rows):
                if kind == "episode" and str(payload.get("eid") or "") == target:
                    self.table.selectRow(idx)
                    return
        ep = self.backend.get_episode(target)
        if ep is not None:
            target_tab = "past" if _is_past_episode(ep, int(time.time())) else "schedule"
            self.tab = target_tab
            for k, btn in self.tab_buttons.items():
                btn.setChecked(k == target_tab)
            self.search_edit.blockSignals(True)
            self.search_edit.clear()
            self.search_edit.blockSignals(False)
            self.only_follows_chk.blockSignals(True)
            self.only_follows_chk.setChecked(False)
            self.only_follows_chk.blockSignals(False)
            self.render()
            for idx, (kind, payload) in enumerate(self._rows):
                if kind == "episode" and str(payload.get("eid") or "") == target:
                    self.table.selectRow(idx)
                    return
        self._render_inspector()

    def _on_monitor_card_clicked(self, card_key: str) -> None:
        if card_key == "active":
            self.set_task_view("active")
        elif card_key == "pending":
            tasks = self.backend.list_task_items()
            has_sched = any(t.get("bucket") == "scheduled" for t in tasks)
            has_queued = any(t.get("bucket") == "queued" for t in tasks)
            if not has_sched and has_queued:
                self.set_task_view("queued")
            else:
                self.set_task_view("scheduled")
        elif card_key == "error":
            tasks = self.backend.list_task_items()
            if any(t.get("bucket") == "attention" for t in tasks):
                self.set_task_view("attention")
            else:
                self.set_tab("notices")
        elif card_key == "disk":
            self._open_library_dialog()

    def _toggle_advanced_panel(self, _checked: bool = False) -> None:
        show = not self.adv_panel.isVisible()
        self.adv_panel.setVisible(show)
        self.adv_toggle.setText("单场高级覆盖 ▾" if show else "单场高级覆盖 ▸")
        if show:
            C.QTimer.singleShot(
                0,
                lambda: self.inspector_scroll.ensureWidgetVisible(self.adv_panel, 0, 16),
            )

    def _current_task_tech_key(self) -> str:
        if self.tab == "booked" and self._selected_task_item is not None:
            jid = str(self._selected_task_item.get("job_id") or "")
            return f"task:{jid}" if jid else ""
        if self.tab == "notices" and self._selected_notice is not None:
            nk = _notice_stable_key(self._selected_notice)
            return f"notice:{nk}" if nk else ""
        return ""

    def _toggle_task_tech_panel(self, _checked: bool = False) -> None:
        show = not self.task_tech_box.isVisible()
        self._expanded_task_tech_key = self._current_task_tech_key() if show else ""
        self.task_tech_box.setVisible(show)
        self.task_tech_toggle.setText("收起技术详情 ▾" if show else "展开技术详情 ▸")
        if show:
            C.QTimer.singleShot(
                0,
                lambda: self.inspector_scroll.ensureWidgetVisible(self.task_tech_box, 0, 16),
            )

    def _toggle_continuity_panel(self, _checked: bool = False) -> None:
        show = not self.continuity_tech_frame.isVisible()
        art_id = (
            str(self._selected_library_item.get("artifact_id") or "")
            if self._selected_library_item is not None
            else ""
        )
        self._expanded_continuity_art_id = art_id if show else ""
        self.continuity_tech_frame.setVisible(show)
        self.continuity_toggle.setText(
            "收起原 TS 分片对照明细 ▾" if show else "展开原 TS 分片对照明细 ▸"
        )
        if show:
            C.QTimer.singleShot(
                0,
                lambda: self.inspector_scroll.ensureWidgetVisible(
                    self.continuity_tech_frame, 0, 16
                ),
            )

    def _copy_continuity_technical(self, _checked: bool = False) -> None:
        text = self.continuity_tech_edit.toPlainText().strip()
        if not text:
            return
        cb = W.QApplication.clipboard()
        if cb is not None:
            cb.setText(text)
            self.set_status("已复制原 TS 分片对照明细", level="success")
        else:
            self.set_status("剪贴板不可用", level="warning")

    # ── Rendering ─────────────────────────────────────────────────────────

    def render(self, *, active_streams: list[object] | None = None) -> None:
        if active_streams is not None:
            snap = self.backend.snapshot(active_streams=active_streams)
        else:
            snap = self.backend.snapshot()
        settings = snap["settings"]
        episodes = list(snap["episodes"])
        jobs = list(snap["jobs"])
        artifacts = list(snap["artifacts"])
        notices = list(snap["notices"])
        unread = int(snap["unread_notices"])
        follows = {
            str(f).strip().casefold()
            for f in (settings.get("follows") or [])
            if str(f).strip()
        }

        # Tab badge for unread notices
        self.tab_buttons["notices"].setText(f"通知 ({unread})" if unread > 0 else "通知")

        # Auth pill (hidden in offline preview to avoid duplicating left badge, P2-11)
        if self.offline:
            self.auth_btn.setVisible(False)
        elif snap["auth_exists"]:
            self.auth_btn.setVisible(True)
            if snap["auth_acl_warn"]:
                self.auth_btn.setText("账号 · 权限提醒")
                self.auth_btn.setToolTip("账号已接入，但凭据文件权限过宽，建议点击查看修复建议")
            else:
                self.auth_btn.setText("账号已接入")
                self.auth_btn.setToolTip("查看或更换已接入的 NATSLIVE 账号凭据")
            self.auth_btn.setEnabled(True)
        else:
            self.auth_btn.setVisible(True)
            self.auth_btn.setText("待接入账号")
            self.auth_btn.setToolTip("点击接入 NATSLIVE 账号凭据")
            self.auth_btn.setEnabled(True)

        # In-flight sync state & top-level actionable alert banner (P0-2)
        self._is_syncing = bool(snap.get("syncing"))
        self._last_sync_at = snap.get("last_sync_at")
        sync_err_raw = str(snap.get("sync_error") or "").strip()
        if not self.offline:
            self.refresh_btn.setEnabled(not self._is_syncing)
            if self._is_syncing:
                self.refresh_btn.setToolTip("正在刷新节目表…")
            elif self._last_sync_at is not None:
                t_str = datetime.fromtimestamp(self._last_sync_at).astimezone().strftime("%H:%M")
                self.refresh_btn.setToolTip(f"刷新节目表（上次刷新 {t_str}，F5）")
            else:
                self.refresh_btn.setToolTip("刷新节目表（F5）")
        if sync_err_raw:
            if sync_err_raw != self._dismissed_sync_error:
                if sync_err_raw != self._banner_sync_error or self.alert_banner.isHidden():
                    uerr = services.humanize_error(sync_err_raw)
                    self._banner_sync_error = sync_err_raw
                    self.alert_banner.set_content(
                        "error",
                        f"刷新节目表失败：{uerr.summary}",
                        suggestion=uerr.suggestion,
                        tooltip=uerr.detail,
                        actions=(
                            ("重试", self._refresh_schedule),
                            ("环境自检", self._open_diagnostics_dialog),
                        ),
                        dismissible=True,
                    )
            else:
                self._banner_sync_error = ""
                if not self.alert_banner.isHidden():
                    self.alert_banner.clear_banner()
        else:
            self._dismissed_sync_error = ""
            self._banner_sync_error = ""
            if not self.alert_banner.isHidden():
                self.alert_banner.clear_banner()
        if not self._status_timer.isActive():
            self._restore_baseline_status()

        # Single source of truth for Task Hub & MonitorBar (FB-BUG-04 + FB-FEAT-05)
        active_streams = list(snap.get("active_streams") or ())
        all_tasks = self.backend.list_task_items(
            jobs=jobs, episodes=episodes, active_streams=active_streams
        )
        task_counts = {"active": 0, "scheduled": 0, "queued": 0, "attention": 0}
        for t in all_tasks:
            b = str(t.get("bucket") or "")
            if b in task_counts:
                task_counts[b] += 1
        active_count = task_counts["active"]
        scheduled_count = task_counts["scheduled"]
        queued_count = task_counts["queued"]
        # Strict 1:1 with _on_monitor_card_clicked("pending"): show the exact row count
        # of the landing sub-tab (scheduled when non-empty, else queued), with the
        # secondary bucket surfaced in sub_text when both are non-empty.
        if scheduled_count > 0:
            pending_primary = scheduled_count
            pending_sub = f"另排队 {queued_count}" if queued_count > 0 else ""
        elif queued_count > 0:
            pending_primary = queued_count
            pending_sub = "排队"
        else:
            pending_primary = 0
            pending_sub = ""
        error_count = task_counts["attention"]
        total_tasks = len(all_tasks)

        self.tab_buttons["booked"].setText(
            f"任务中心 ({total_tasks})" if total_tasks > 0 else "任务中心"
        )
        sub_labels = (
            ("active", "进行中"),
            ("scheduled", "预约守候"),
            ("queued", "排队下载"),
            ("attention", "异常"),
        )
        for sub_key, base_lbl in sub_labels:
            cnt = task_counts[sub_key]
            btn = self.task_subtab_buttons[sub_key]
            btn.setText(f"{base_lbl} ({cnt})" if cnt > 0 else base_lbl)
            if sub_key == "attention":
                btn.setProperty("danger", "true" if cnt > 0 else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)

        if self.tab == "booked" and not self._task_subtab_pinned:
            if task_counts.get(self._task_subtab, 0) == 0:
                for pref in ("active", "attention", "queued", "scheduled"):
                    if task_counts[pref] > 0:
                        self._task_subtab = pref
                        break
            for k, btn in self.task_subtab_buttons.items():
                btn.setChecked(k == self._task_subtab)

        out_dir_str = str(snap["output_dir"])
        now_mono = time.monotonic()
        if (
            out_dir_str != self._last_disk_probe_dir
            or (now_mono - self._last_disk_probe_ts) >= 5.0
        ):
            disk_text = "—"
            try:
                out_dir = Path(out_dir_str)
                probe = out_dir if out_dir.exists() else out_dir.parent
                if probe.exists():
                    disk_text = services.format_bytes(shutil.disk_usage(probe).free)
            except OSError:
                disk_text = "—"
            self._last_disk_probe_dir = out_dir_str
            self._last_disk_probe_ts = now_mono
            self._last_disk_text = disk_text
        else:
            disk_text = self._last_disk_text
        self.monitor_bar.update_metrics(
            active=active_count,
            pending=pending_primary,
            pending_sub=pending_sub,
            errors=error_count,
            disk_text=disk_text,
        )
        # Diagnostics alert indicator when runtime errors or sync errors exist (P0-4)
        if not self.offline:
            has_alert = error_count > 0 or bool(sync_err_raw)
            self.diag_btn.setProperty("alert", "true" if has_alert else "false")
            self.diag_btn.style().unpolish(self.diag_btn)
            self.diag_btn.style().polish(self.diag_btn)
            self.diag_btn.setToolTip(
                "环境自检（发现异常，点击排查）" if has_alert else "环境自检"
            )

        # Index jobs & artifacts by eid
        jobs_by_eid: dict[str, list[dict]] = {}
        for j in jobs:
            jobs_by_eid.setdefault(str(j.get("eid") or ""), []).append(j)
        arts_by_eid: dict[str, list[dict]] = {}
        for a in artifacts:
            arts_by_eid.setdefault(str(a.get("eid") or ""), []).append(a)

        # Context-driven toolbar & sub-tab bar convergence
        is_ep_tab = self.tab in ("schedule", "past")
        is_task_tab = self.tab == "booked"
        self.subtab_bar.setVisible(is_task_tab or self.tab == "library")
        self.task_subtab_wrap.setVisible(is_task_tab)
        self.library_filter_wrap.setVisible(self.tab == "library")

        self.only_follows_chk.setVisible(is_ep_tab)
        self.refresh_btn.setVisible(is_ep_tab)
        self.add_btn.setVisible(is_ep_tab or is_task_tab)
        self.mark_read_btn.setVisible(self.tab == "notices")
        self.open_library_root_btn.setVisible(self.tab == "library")
        if is_task_tab:
            self.search_edit.setPlaceholderText("搜索任务标题 / 系列 / 机位 / 原因（Ctrl+F）")
        elif self.tab == "library":
            self.search_edit.setPlaceholderText("搜索成片标题 / 系列 / 评级（Ctrl+F）")
        elif self.tab == "notices":
            self.search_edit.setPlaceholderText("搜索通知标题 / 内容（Ctrl+F）")
        else:
            self.search_edit.setPlaceholderText("搜索标题 / 系列 / 出演者（Ctrl+F）")

        query = self.search_edit.text().strip().casefold()
        only_follows = self.only_follows_chk.isChecked()
        now_ts = int(time.time())
        starred_eids = {
            str(e).strip()
            for e in (settings.get("starred_eids") or [])
            if str(e).strip()
        }
        episodes_by_eid = {str(ep.get("eid") or ""): ep for ep in episodes}

        self._rows = []
        headers: list[str] = ["时间", "节目", "状态"]
        if is_ep_tab:
            desc = self._sort_desc.get(self.tab, self.tab == "past")
            time_hdr = "时间 ↓" if desc else "时间 ↑"
            headers = [time_hdr, "节目", "状态"]
            ep_candidates: list[dict] = []
            for ep in episodes:
                is_past = _is_past_episode(ep, now_ts)
                if self.tab == "schedule" and is_past:
                    continue
                if self.tab == "past" and not is_past:
                    continue
                cast = _episode_cast_name(ep)
                if only_follows:
                    if not follows:
                        continue
                    cast_cf = cast.casefold()
                    if not any(f in cast_cf for f in follows):
                        continue
                hay = " ".join(
                    (
                        str(ep.get("title") or ""),
                        str(ep.get("series") or ""),
                        cast,
                        str(ep.get("description") or ""),
                    )
                ).casefold()
                if query and query not in hay:
                    continue
                ep_candidates.append(ep)
            if self.tab == "past":
                ep_candidates.sort(
                    key=lambda e: int(e.get("end_ts") or e.get("start_ts") or 0),
                    reverse=desc,
                )
            else:
                ep_candidates.sort(
                    key=lambda e: int(e.get("start_ts") or 0),
                    reverse=desc,
                )
            self._rows = [("episode", ep) for ep in ep_candidates]
        elif is_task_tab:
            if self._task_subtab == "active":
                headers = ["进度", "任务", "实时状态"]
            elif self._task_subtab == "scheduled":
                headers = ["时间 / 重试", "任务", "状态"]
            elif self._task_subtab == "queued":
                headers = ["顺位", "任务", "状态"]
            else:
                headers = ["时间", "任务", "状态"]
            for task in all_tasks:
                if task.get("bucket") != self._task_subtab:
                    continue
                hay = " ".join(
                    (
                        str(task.get("title") or ""),
                        str(task.get("series") or ""),
                        str(task.get("camera_label") or ""),
                        str(task.get("status_label") or ""),
                        str(task.get("error_summary") or ""),
                    )
                ).casefold()
                if query and query not in hay:
                    continue
                self._rows.append(("task", task))
        elif self.tab == "library":
            headers = ["时间", "成片", "评级"]
            all_lib_items = self.backend.list_library_items(
                artifacts=artifacts, episodes=episodes, jobs=jobs
            )
            lib_counts = {"all": len(all_lib_items), "COMPLETE": 0, "USABLE": 0}
            for it in all_lib_items:
                g = str(it.get("grade") or "").upper()
                if g == "COMPLETE":
                    lib_counts["COMPLETE"] += 1
                elif g == "USABLE":
                    lib_counts["USABLE"] += 1
            for fk, flbl in (("all", "全部"), ("COMPLETE", "完整"), ("USABLE", "含瑕疵")):
                cnt = lib_counts[fk]
                self.library_filter_buttons[fk].setText(f"{flbl} ({cnt})" if cnt > 0 else flbl)
                self.library_filter_buttons[fk].setChecked(fk == self._library_grade_filter)
            for item in all_lib_items:
                if (
                    self._library_grade_filter != "all"
                    and str(item.get("grade") or "").upper() != self._library_grade_filter
                ):
                    continue
                hay = " ".join(
                    (
                        str(item.get("series") or ""),
                        str(item.get("title") or ""),
                        str(item.get("camera_label") or ""),
                        str(item.get("grade_label") or ""),
                    )
                ).casefold()
                if query and query not in hay:
                    continue
                self._rows.append(("library", item))
        elif self.tab == "notices":
            headers = ["状态", "内容", "时间 / 操作"]
            notice_items = list(notices)
            if sync_err_raw:
                uerr = services.humanize_error(sync_err_raw)
                human_body = f"{uerr.summary}。{uerr.suggestion}"
                if not any(
                    not n.get("read")
                    and (
                        uerr.summary in str(n.get("body") or "")
                        or sync_err_raw in str(n.get("body") or "")
                    )
                    for n in notice_items
                ):
                    notice_items.insert(
                        0,
                        {
                            "notice_id": "__sync_error__",
                            "level": "error",
                            "title": "刷新节目表失败",
                            "body": human_body,
                            "suggestion": uerr.suggestion,
                            "detail": f"{uerr.code}: {uerr.detail}" if uerr.detail else uerr.code,
                            "read": False,
                            "eid": "",
                        },
                    )
            for n in notice_items:
                hay = f"{n.get('title', '')} {n.get('body', '')}".casefold()
                if query and query not in hay:
                    continue
                self._rows.append(("notice", n))

        # Build lightweight row specs first to detect no-op repaints & preserve scroll cleanly.
        selected_row = -1
        target_notice_key = _notice_stable_key(self._selected_notice)
        matched_task_item: dict | None = None
        matched_lib_item: dict | None = None
        matched_notice_item: dict | None = None
        needs_wide_col0 = False
        row_specs: list[tuple[str, str, str, str, bool | None, bool | None, str, str]] = []
        for row_idx, (kind, payload) in enumerate(self._rows):
            if kind == "episode":
                eid = str(payload.get("eid") or "")
                ep_jobs = jobs_by_eid.get(eid, [])
                ep_arts = arts_by_eid.get(eid, [])
                local_t, jst_t = _format_local_and_jst(payload.get("start_ts"))
                full_local, full_jst = _format_local_and_jst(
                    payload.get("start_ts"), always_show_year=True
                )
                if len(local_t) > 11:
                    needs_wide_col0 = True
                c0_tip = f"本地 {full_local} · {full_jst}" if full_jst else ""
                cast = _episode_cast_name(payload)
                series = str(payload.get("series") or "")
                title = str(payload.get("title") or "")
                important = (eid in starred_eids) or any(bool(j.get("important")) for j in ep_jobs)
                line2 = f"{series} · {title}" if series else title
                c1_txt = f"{cast or series or title}\n{line2}"
                c2_txt = _episode_status_text(payload, ep_jobs, ep_arts)
                row_specs.append((local_t, jst_t, c0_tip, c1_txt, important, None, c2_txt, ""))
                if eid == self.key:
                    selected_row = row_idx
            elif kind == "task":
                bucket = str(payload.get("bucket") or "")
                jid = str(payload.get("job_id") or "")
                cam_lbl = str(payload.get("camera_label") or "")
                mode_lbl = str(payload.get("mode_label") or "")
                series = str(payload.get("series") or "")
                title = str(payload.get("title") or "")
                if bucket == "active":
                    pct = payload.get("progress_pct")
                    if pct is not None:
                        c0_txt = f"{pct:.0f}%"
                    else:
                        dur_s = float(payload.get("duration_s") or 0.0)
                        c0_txt = (
                            services.format_media_timestamp(dur_s) if dur_s > 0 else "录制中"
                        )
                    telem_parts: list[str] = []
                    sz_lbl = str(payload.get("size_label") or "")
                    if sz_lbl and sz_lbl != "0 B":
                        telem_parts.append(sz_lbl)
                    spd = str(payload.get("speed_label") or "")
                    if spd:
                        telem_parts.append(spd)
                    else:
                        sw = int(payload.get("segments_written") or 0)
                        st = payload.get("segments_total")
                        if st:
                            telem_parts.append(f"{sw}/{st} 段")
                        elif sw > 0:
                            telem_parts.append(f"{sw} 段")
                    c2_txt = " · ".join(telem_parts) if telem_parts else str(payload.get("status_label") or "录制中")
                    c2_kind = "telemetry" if telem_parts else ""
                    line2 = f"{series} · {cam_lbl} · {mode_lbl}"
                elif bucket == "scheduled":
                    if payload.get("state") == "HEALING_WAIT":
                        c0_txt = _format_short_countdown(payload.get("retry_in_s"))
                    else:
                        c0_txt, _ = _format_local_and_jst(payload.get("start_ts"))
                    c2_txt = str(payload.get("status_label") or "已预约")
                    c2_kind = ""
                    line2 = f"{series} · {cam_lbl} · {mode_lbl}"
                elif bucket == "queued":
                    qpos = payload.get("queue_position")
                    c0_txt = f"#{qpos}" if qpos else "排队"
                    c2_txt = "排队等待下载"
                    c2_kind = ""
                    line2 = f"{series} · {cam_lbl} · {mode_lbl}"
                else:
                    c0_txt = _format_notice_local_time(payload.get("updated_at"), short=True) or "—"
                    c2_txt = str(payload.get("status_label") or "失败")
                    c2_kind = ""
                    err_s = str(payload.get("error_summary") or "").strip()
                    line2 = f"{series} · {cam_lbl}" + (f" · {err_s}" if err_s else "")
                if len(c0_txt) > 11:
                    needs_wide_col0 = True
                row_specs.append((c0_txt, "", "", f"{title}\n{line2}", None, False, c2_txt, c2_kind))
                if jid and jid == self._selected_task_job_id:
                    selected_row = row_idx
                    matched_task_item = payload
            elif kind == "library":
                short_dt = _format_notice_local_time(payload.get("created_at"), short=True)
                if len(short_dt) > 11:
                    needs_wide_col0 = True
                c0_txt = short_dt or str(payload.get("size_label") or "—")
                c0_tip = _format_notice_local_time(payload.get("created_at"), short=False)
                c1_txt = (
                    f"[{payload['series']}] {payload['title']}\n"
                    f"{payload['camera_label']} · {payload['quality_label']} · {payload['size_label']}"
                )
                c2_txt = str(payload.get("grade_label") or "")
                row_specs.append((c0_txt, "", c0_tip, c1_txt, None, False, c2_txt, ""))
                if (
                    self._selected_library_item is not None
                    and payload.get("artifact_id") == self._selected_library_item.get("artifact_id")
                ):
                    selected_row = row_idx
                    matched_lib_item = payload
            else:
                is_read = bool(payload.get("read"))
                c0_txt = "已读" if is_read else "未读"
                c1_txt = f"{payload.get('title', '')}\n{payload.get('body', '')}"
                if payload.get("eid"):
                    c2_txt = "查看详情"
                    c2_kind = ""
                else:
                    short_time = _format_notice_local_time(payload.get("created_at"), short=True)
                    lvl_map = {"error": "错误", "warn": "提醒", "warning": "提醒", "info": "通知"}
                    c2_txt = short_time or lvl_map.get(str(payload.get("level") or "").lower(), "")
                    c2_kind = "timestamp" if short_time else ""
                row_specs.append((c0_txt, "", "", c1_txt, None, False, c2_txt, c2_kind))
                if target_notice_key and _notice_stable_key(payload) == target_notice_key:
                    selected_row = row_idx
                    matched_notice_item = payload

        if is_ep_tab and selected_row < 0:
            self.key = ""
        elif is_task_tab:
            self._selected_task_item = matched_task_item
            if matched_task_item is None:
                self._selected_task_job_id = ""
        elif self.tab == "library":
            self._selected_library_item = matched_lib_item
        elif self.tab == "notices":
            self._selected_notice = matched_notice_item

        view_key = (
            self.tab,
            self._task_subtab if is_task_tab else "",
            self._library_grade_filter if self.tab == "library" else "",
            query,
            only_follows,
            self._sort_desc.get(self.tab, False) if is_ep_tab else False,
        )
        same_view = view_key == self._last_table_view_key
        vbar = self.table.verticalScrollBar()
        prev_scroll = vbar.value() if same_view else 0
        table_fp = (view_key, needs_wide_col0, tuple(headers), tuple(row_specs))

        self.table.blockSignals(True)
        if self._rows:
            self._empty_action_kind = ""
            if (
                table_fp != self._last_table_fingerprint
                or self.table.rowCount() != len(self._rows)
                or self.left_stack.currentWidget() is not self.table
            ):
                self.table.setHorizontalHeaderLabels(headers)
                self.table.clearSelection()
                sm = self.table.selectionModel()
                if sm is not None:
                    sm.clearCurrentIndex()
                self.table.setRowCount(len(row_specs))
                for row_idx, (c0_txt, c0_u2, c0_tip, c1_txt, c1_u1, c1_u3, c2_txt, c2_kind) in enumerate(row_specs):
                    c0 = W.QTableWidgetItem(c0_txt)
                    if c0_u2:
                        c0.setData(C.Qt.UserRole + 2, c0_u2)
                    if c0_tip:
                        c0.setToolTip(c0_tip)
                    c1 = W.QTableWidgetItem(c1_txt)
                    if c1_u1 is not None:
                        c1.setData(C.Qt.UserRole + 1, c1_u1)
                    if c1_u3 is not None:
                        c1.setData(C.Qt.UserRole + 3, c1_u3)
                    c2 = W.QTableWidgetItem(c2_txt)
                    if c2_kind:
                        c2.setData(C.Qt.UserRole + 4, c2_kind)
                    c2_tip = _status_tooltip(c2_txt)
                    if c2_tip:
                        c2.setToolTip(c2_tip)
                    self.table.setItem(row_idx, 0, c0)
                    self.table.setItem(row_idx, 1, c1)
                    self.table.setItem(row_idx, 2, c2)

                # Adaptive Column 0 width so 4-digit cross-year timestamps (YYYY-MM-DD HH:MM) never clip
                if needs_wide_col0:
                    self.table.setColumnWidth(0, 156)
                elif self.tab == "notices":
                    self.table.setColumnWidth(0, 100)
                else:
                    self.table.setColumnWidth(0, 118)
                self.table.setColumnWidth(
                    2, 168 if is_task_tab and self._task_subtab == "active" else 160
                )
                self.left_stack.setCurrentWidget(self.table)
                self._last_table_fingerprint = table_fp

            # Sync selection without jumping the user's scroll position when staying on the same view.
            sm = self.table.selectionModel()
            if selected_row >= 0:
                if same_view and sm is not None:
                    idx0 = self.table.model().index(selected_row, 0)
                    if self.table.currentRow() != selected_row or not sm.isRowSelected(selected_row):
                        sm.select(
                            idx0,
                            C.QItemSelectionModel.SelectionFlag.ClearAndSelect
                            | C.QItemSelectionModel.SelectionFlag.Rows,
                        )
                        sm.setCurrentIndex(idx0, C.QItemSelectionModel.SelectionFlag.NoUpdate)
                else:
                    self.table.selectRow(selected_row)
            elif sm is not None and not same_view:
                self.table.clearSelection()
                sm.clearCurrentIndex()

            if same_view:
                vbar.setValue(min(prev_scroll, vbar.maximum()))
            else:
                vbar.setValue(0)
        else:
            self.table.setHorizontalHeaderLabels(headers)
            self.table.clearSelection()
            sm = self.table.selectionModel()
            if sm is not None:
                sm.clearCurrentIndex()
            self.table.setRowCount(0)
            self._last_table_fingerprint = None
            self.left_stack.setCurrentWidget(self.empty_state)
            self._configure_empty_state(
                is_ep_tab=is_ep_tab,
                episodes_total=len(episodes),
                query=query,
                only_follows=only_follows,
                follows=follows,
                auth_exists=bool(snap.get("auth_exists")),
            )
        self._last_table_view_key = view_key
        self.table.blockSignals(False)

        jobs_by_id = {
            str(j.get("job_id") or ""): j
            for j in jobs
            if j.get("job_id")
        }
        self._render_inspector(
            _ctx={
                "settings": settings,
                "output_dir": out_dir_str,
                "episodes_by_eid": episodes_by_eid,
                "jobs_by_eid": jobs_by_eid,
                "jobs_by_id": jobs_by_id,
                "artifacts": artifacts,
                "arts_by_eid": arts_by_eid,
                "follows": follows,
                "active_streams": active_streams,
            }
        )

    def _configure_empty_state(
        self,
        *,
        is_ep_tab: bool,
        episodes_total: int,
        query: str,
        only_follows: bool,
        follows: list[str],
        auth_exists: bool = False,
    ) -> None:
        self._empty_action_kind = ""
        icon_name = "calendar_search"
        action_text = ""
        action_role = "primary"
        if is_ep_tab and only_follows and not follows:
            icon_name = "star"
            et = "尚未关注任何出演者"
            ed = "先查看全部节目，或在右侧详情中添加关注。"
            action_text = "查看全部节目"
            self._empty_action_kind = "clear_follows_filter"
            self.set_status("尚未关注任何出演者，可先查看全部节目", level="info")
        elif query or (is_ep_tab and only_follows):
            icon_name = "search"
            et = "暂无匹配结果"
            ed = "当前搜索或筛选条件下没有找到对应条目。"
            action_text = "清空筛选"
            self._empty_action_kind = "clear_filters"
        elif is_ep_tab and self.tab in ("schedule", "past") and episodes_total == 0:
            if self._is_syncing:
                icon_name = "arrow_clockwise"
                et = "正在获取最新节目表…"
                ed = "正在同步近期直播与回放排期，请稍候片刻。"
            elif not self.offline and not auth_exists:
                icon_name = "person_key"
                et = "尚未接入账号"
                ed = "接入 NATSLIVE 账号后即可自动同步节目表、追播与补录。"
                action_text = "接入账号"
                self._empty_action_kind = "auth"
            else:
                icon_name = "calendar"
                et = "暂未获取到节目表" if self.tab == "schedule" else "暂无过往节目"
                ed = (
                    "点击下方按钮立即刷新节目表，或通过「添加」手动补录。"
                    if not self.offline
                    else "当前为离线预览模式，未连接线上节目表。"
                )
                if not self.offline:
                    action_text = "立即刷新"
                    self._empty_action_kind = "refresh"
        elif self.tab == "booked":
            sub_empty_map = {
                "active": (
                    "record",
                    "当前无进行中任务",
                    "开播自动录制或开始补录回放后，实时进度与速率将显示在此。",
                    "前往节目表",
                    "goto_schedule",
                ),
                "scheduled": (
                    "clock",
                    "暂无预约守候任务",
                    "在「节目表」中预约未开播节目，开播前将自动守候并开始录制。",
                    "前往节目表",
                    "goto_schedule",
                ),
                "queued": (
                    "clock",
                    "暂无排队下载任务",
                    "在「过往回放」中批量发起补录时，等待并发空位的任务会排在此处。",
                    "前往过往回放",
                    "goto_past",
                ),
                "attention": (
                    "checkmark_circle",
                    "暂无异常任务",
                    "所有录制与补录任务运行正常。",
                    "",
                    "",
                ),
            }
            icon_name, et, ed, action_text, self._empty_action_kind = sub_empty_map.get(
                self._task_subtab, sub_empty_map["active"]
            )
            action_role = ""
        elif self.tab == "library":
            if self._library_grade_filter != "all":
                icon_name = "film"
                et = "该评级下暂无成片"
                ed = "可切换回「全部」查看已保存的所有成片。"
                action_text = "查看全部成片"
                action_role = ""
                self._empty_action_kind = "clear_library_filter"
            else:
                icon_name = "film"
                et = "暂无成片记录"
                ed = "完成录制后，成片将按系列和标题自动整理在此。"
        elif self.tab == "notices":
            icon_name = "bell"
            et = "暂无通知"
            ed = "录制完成、回放补全及异常提醒会显示在这里。"
        else:
            et = "暂无近期场次" if self.tab == "schedule" else "暂无过往节目"
            ed = (
                "可点击下方按钮刷新最新排期，或切换标签查看其他场次。"
                if not self.offline
                else "当前分类下暂无演示节目。"
            )
            if not self.offline:
                action_text = "立即刷新"
                self._empty_action_kind = "refresh"
        self.empty_state.configure(
            icon_name,
            et,
            ed,
            action_text=action_text,
            action_enabled=bool(action_text),
            action_role=action_role,
        )

    def _on_empty_state_action(self) -> None:
        kind = self._empty_action_kind
        if kind == "auth":
            self._open_auth_dialog()
        elif kind == "refresh":
            self._refresh_schedule()
        elif kind in ("clear_filters", "clear_follows_filter"):
            self.search_edit.blockSignals(True)
            self.only_follows_chk.blockSignals(True)
            self.search_edit.clear()
            self.only_follows_chk.setChecked(False)
            self.search_edit.blockSignals(False)
            self.only_follows_chk.blockSignals(False)
            self.render()
        elif kind == "clear_library_filter":
            self._set_library_filter("all")
        elif kind == "goto_schedule":
            self.set_tab("schedule")
        elif kind == "goto_past":
            self.set_tab("past")

    def _sync_follow_buttons(
        self, ep: dict | None, *, follows: set[str] | None = None
    ) -> None:
        mode = theme.current_mode()
        if ep is None:
            self.follow_btn.setVisible(False)
            self.follow_btn.setEnabled(False)
            self.follow_btn.setProperty("followed", "false")
            self.follow_btn.setToolTip("请先选中一个节目")
            self.follow_btn.style().unpolish(self.follow_btn)
            self.follow_btn.style().polish(self.follow_btn)
            return
        self.follow_btn.setVisible(True)
        name = _primary_cast_name(ep)
        if not name:
            self.follow_btn.setEnabled(False)
            self.follow_btn.setText("关注")
            self.follow_btn.setIcon(icons.icon("star", 14, color="text-disabled", mode=mode))
            self.follow_btn.setProperty("followed", "false")
            self.follow_btn.setToolTip("当前节目无出演者信息")
            self.follow_btn.style().unpolish(self.follow_btn)
            self.follow_btn.style().polish(self.follow_btn)
            return
        if follows is None:
            follows_cf = {
                str(f).strip().casefold()
                for f in self.backend.get_follows()
                if str(f).strip()
            }
        else:
            follows_cf = follows
        is_followed = name.casefold() in follows_cf
        self.follow_btn.setEnabled(True)
        if is_followed:
            self.follow_btn.setText("已关注")
            self.follow_btn.setIcon(icons.icon("checkmark_circle", 14, color="brand", mode=mode))
            self.follow_btn.setProperty("followed", "true")
            self.follow_btn.setToolTip(f"已关注：{name}（点击取消关注）")
        else:
            self.follow_btn.setText("关注")
            self.follow_btn.setIcon(icons.icon("star", 14, color="text-secondary", mode=mode))
            self.follow_btn.setProperty("followed", "false")
            self.follow_btn.setToolTip(f"关注出演者：{name}")
        self.follow_btn.style().unpolish(self.follow_btn)
        self.follow_btn.style().polish(self.follow_btn)

    def _set_hovered_row(self, row: int) -> None:
        prev = self.table.property("_hovered_row")
        prev_row = prev if isinstance(prev, int) else -1
        if prev_row == row:
            return
        self.table.setProperty("_hovered_row", row)
        vp = self.table.viewport()
        for r in (prev_row, row):
            if 0 <= r < self.table.rowCount():
                rect = self.table.visualRect(self.table.model().index(r, 0))
                if rect.isValid():
                    vp.update(0, rect.top(), vp.width(), rect.height())

    def _on_table_context_menu(self, pos: C.QPoint) -> None:
        idx = self.table.indexAt(pos)
        if not idx.isValid() or idx.row() < 0 or idx.row() >= len(self._rows):
            return
        kind, payload = self._rows[idx.row()]
        if kind != "episode":
            return
        eid = str(payload.get("eid") or "").strip()
        if not eid:
            return
        self.table.selectRow(idx.row())
        starred = eid in set(self.backend.get_starred_eids())
        menu = W.QMenu(self.table)
        label_text = "取消重要标记（Space / S）" if starred else "标记为重要（Space / S）"
        menu.addAction(label_text, lambda _checked=False, target=eid: self._toggle_star_episode(target))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def eventFilter(self, obj: C.QObject, event: C.QEvent) -> bool:
        if obj is self.table and event.type() == C.QEvent.KeyPress and isinstance(event, G.QKeyEvent):
            mods = event.modifiers() & (
                C.Qt.ControlModifier | C.Qt.AltModifier | C.Qt.MetaModifier
            )
            if mods == C.Qt.NoModifier and event.key() in (C.Qt.Key_Space, C.Qt.Key_S):
                row = self.table.currentRow()
                if 0 <= row < len(self._rows):
                    kind, payload = self._rows[row]
                    if kind == "episode":
                        eid = str(payload.get("eid") or "").strip()
                        if eid:
                            self._toggle_star_episode(eid)
                            return True
        if obj is self.table.viewport():
            etype = event.type()
            if etype == C.QEvent.MouseMove and isinstance(event, G.QMouseEvent):
                pos = event.position().toPoint()
                self._set_hovered_row(self.table.rowAt(pos.y()))
            elif etype == C.QEvent.Leave:
                self._set_hovered_row(-1)
            elif (
                etype == C.QEvent.MouseButtonPress
                and isinstance(event, G.QMouseEvent)
                and event.button() == C.Qt.LeftButton
            ):
                pos = event.position().toPoint()
                idx = self.table.indexAt(pos)
                if idx.isValid() and idx.column() == 1 and 0 <= idx.row() < len(self._rows):
                    kind, payload = self._rows[idx.row()]
                    if kind == "episode":
                        vis_rect = self.table.visualRect(idx)
                        if widgets.EpisodeDelegate.star_rect(vis_rect).contains(pos):
                            self._toggle_star_episode(str(payload.get("eid") or ""))
                            return True
        return super().eventFilter(obj, event)

    def _toggle_star_episode(self, eid: str) -> None:
        target = str(eid or "").strip()
        if not target:
            return
        try:
            starred = bool(self.backend.toggle_star_episode(target))
        except Exception as exc:
            uerr = services.humanize_error(exc)
            self.set_status(f"切换重要标记失败：{uerr.summary}", level="error")
            return
        self.set_status("已标记为重要" if starred else "已取消重要标记", level="success")
        self.render()

    def _on_table_cell_clicked(self, row: int, column: int) -> None:
        if column != 2 or row < 0 or row >= len(self._rows):
            return
        kind, payload = self._rows[row]
        if kind == "notice":
            eid = str(payload.get("eid") or "").strip()
            if eid:
                self.select_episode(eid)

    def _open_notice_episode(self, _checked: bool = False) -> None:
        if self._selected_notice is None:
            return
        eid = str(self._selected_notice.get("eid") or "").strip()
        if eid:
            self.select_episode(eid)

    def _mark_selected_notice_read(self, row: int, payload: dict) -> None:
        if payload.get("notice_id") == "__sync_error__" or payload.get("read"):
            return
        nid = payload.get("id")
        if nid is None:
            return
        try:
            changed = bool(self.backend.mark_notice_read(int(nid)))
        except Exception as exc:
            LOG.warning("mark_notice_read failed: %s", exc)
            return
        if not changed:
            return
        payload["read"] = True
        self.table.blockSignals(True)
        item = self.table.item(row, 0)
        if item is not None:
            item.setText("已读")
        self.table.blockSignals(False)
        try:
            unread = int(self.backend.snapshot().get("unread_notices") or 0)
        except Exception:
            unread = 0
        self.tab_buttons["notices"].setText(f"通知 ({unread})" if unread > 0 else "通知")

    def _on_selection_changed(self) -> None:
        row = self.table.currentRow()
        if row < 0 or row >= len(self._rows):
            return
        kind, payload = self._rows[row]
        if kind == "episode":
            self.key = str(payload.get("eid") or "")
            self._selected_task_job_id = ""
            self._selected_task_item = None
            self._selected_library_item = None
            self._selected_notice = None
        elif kind == "task":
            self._selected_task_item = payload
            self._selected_task_job_id = str(payload.get("job_id") or "")
            self.key = str(payload.get("eid") or "")
            self._selected_library_item = None
            self._selected_notice = None
        elif kind == "library":
            self._selected_library_item = payload
            self.key = str(payload.get("eid") or "")
            self._selected_task_job_id = ""
            self._selected_task_item = None
            self._selected_notice = None
        else:
            self._selected_notice = payload
            self._selected_task_job_id = ""
            self._selected_task_item = None
            self._selected_library_item = None
            self.key = ""
            self._mark_selected_notice_read(row, payload)
        self._render_inspector()

    def _hide_extra_inspector_blocks(self) -> None:
        self.task_detail_card.setVisible(False)
        self.task_progress_bar.setVisible(False)
        self.task_error_lbl.setVisible(False)
        self.task_suggestion_lbl.setVisible(False)
        self.task_tech_toggle.setVisible(False)
        self.task_tech_box.setVisible(False)
        self.continuity_panel_wrap.setVisible(False)
        self.continuity_tech_frame.setVisible(False)
        self.continuity_toggle.setText("展开原 TS 分片对照明细 ▸")
        self.rebook_vod_btn.setVisible(False)
        self.recycle_library_btn.setVisible(False)
        self.task_retry_btn.setVisible(False)
        self.task_cancel_btn.setVisible(False)
        self.task_dismiss_btn.setVisible(False)
        self.task_open_episode_btn.setVisible(False)
        self.check_archive_btn.setVisible(False)

    def _set_inspector_title(self, text: str) -> None:
        clean = str(text or "")
        self.title_lbl.setText(clean)
        self.title_lbl.setToolTip(clean if len(clean) > 40 else "")
        self.title_scroll.sync_height()

    def _show_inspector_empty(self, title: str, description: str) -> None:
        self.status_pill.setText("")
        self.series_lbl.setText("")
        self.custom_folder_btn.setVisible(False)
        self._set_inspector_title(title)
        self.cast_lbl.setText("")
        self.time_lbl.setText("")
        self.multi_cam_lbl.setVisible(False)
        self.desc_edit.clear()
        self.desc_edit.setVisible(False)
        self.desc_empty_lbl.setVisible(False)
        self._hide_extra_inspector_blocks()
        self.booking_group.setVisible(False)
        self.artifact_box.setVisible(False)
        self.view_episode_btn.setVisible(False)
        self.watch_btn.setVisible(False)
        self.open_video_btn.setVisible(False)
        self.open_folder_btn.setVisible(False)
        self.book_btn.setVisible(False)
        self.cancel_btn.setVisible(False)
        self.inspector_actions.setVisible(False)
        self.inspector_empty.configure("calendar_search", title, description)
        self.inspector_stack.setCurrentWidget(self.inspector_empty)
        self._sync_follow_buttons(None)

    def _render_inspector(self, *, _ctx: dict | None = None) -> None:
        self.notice_retry_btn.setVisible(False)
        self.notice_diag_btn.setVisible(False)
        self._hide_extra_inspector_blocks()
        # Dispatch strictly by active tab (never fall through across tabs)
        if not self._rows:
            self._show_inspector_empty(
                "暂无可展示详情",
                "左侧出现节目或记录后，将在此显示详情与操作。",
            )
            return

        if self.tab == "booked":
            if self._selected_task_item is None:
                self._show_inspector_empty(
                    "选择一个任务", "点击左侧任意任务查看实时进度、状态与操作"
                )
                return
            self.inspector_stack.setCurrentWidget(self.inspector_content)
            task = self._selected_task_item
            bucket = str(task.get("bucket") or "")
            self.status_pill.setText(str(task.get("status_label") or ""))
            self.series_lbl.setText(str(task.get("series") or "单期节目"))
            self.custom_folder_btn.setVisible(False)
            self._set_inspector_title(str(task.get("title") or ""))
            self.cast_lbl.setText(
                f"{task.get('camera_label', '')} · {task.get('mode_label', '')}"
                + (f" · 出演：{task.get('cast_name')}" if task.get("cast_name") else "")
            )
            local_t, jst_t = _format_local_and_jst(task.get("start_ts"), always_show_year=True)
            self.time_lbl.setText(f"开播 本地 {local_t} · {jst_t}" if jst_t else "")
            self.multi_cam_lbl.setVisible(False)
            self.desc_edit.setVisible(False)
            self.desc_empty_lbl.setVisible(False)
            self.booking_group.setVisible(False)
            self.artifact_box.setVisible(False)
            self.view_episode_btn.setVisible(False)
            self.open_video_btn.setVisible(False)
            self.open_folder_btn.setVisible(False)
            self.book_btn.setVisible(False)
            self.cancel_btn.setVisible(False)
            self._sync_follow_buttons(None)

            self.task_detail_card.setVisible(True)
            metrics_lines: list[str] = []
            if bucket == "active":
                self.task_detail_title.setText("实时录制遥测")
                pct = task.get("progress_pct")
                self.task_progress_bar.setVisible(True)
                if pct is not None:
                    self.task_progress_bar.setRange(0, 100)
                    self.task_progress_bar.setValue(int(round(float(pct))))
                else:
                    self.task_progress_bar.setRange(0, 0)
                metrics_lines.append(f"已写体积：{task.get('size_label') or '0 B'}")
                dur_s = float(task.get("duration_s") or 0.0)
                exp_s = float(task.get("expected_duration_s") or 0.0)
                if dur_s > 0:
                    dur_txt = services.format_media_timestamp(dur_s)
                    if task.get("mode") == "vod" and exp_s > 0:
                        dur_txt += f" / {services.format_media_timestamp(exp_s)}"
                    metrics_lines.append(f"已录时长：{dur_txt}")
                sw = int(task.get("segments_written") or 0)
                st = task.get("segments_total")
                if st:
                    seg_line = f"{sw} / {st} 段"
                    if pct is not None:
                        seg_line += f"（{pct:.1f}%）"
                    metrics_lines.append(f"分片进度：{seg_line}")
                elif sw > 0:
                    metrics_lines.append(f"已写分片：{sw} 段")
                spd = str(task.get("speed_label") or "")
                metrics_lines.append(f"当前速率：{spd or '等待分片…'}")
                eta_s = task.get("eta_s")
                if eta_s is not None:
                    metrics_lines.append(f"预计剩余：{services.format_media_timestamp(float(eta_s))}")
                reconn = int(task.get("reconnects") or 0)
                if reconn > 0:
                    metrics_lines.append(f"自动重连：{reconn} 次")
            elif bucket == "scheduled":
                self.task_detail_title.setText("预约守候详情")
                if task.get("state") == "HEALING_WAIT":
                    metrics_lines.append(f"当前状态：等待回放上架补全（已重试 {int(task.get('retries') or 0)} 次）")
                    metrics_lines.append(f"下次检查：{_format_short_countdown(task.get('retry_in_s'))}")
                else:
                    metrics_lines.append("当前状态：已预约，开播前 30 秒自动启动录制")
                    if local_t and local_t != "—":
                        metrics_lines.append(f"预计开播：{local_t}")
                metrics_lines.append(
                    f"自动回放补全：{'开启' if task.get('auto_replay') else '关闭'}"
                )
                if task.get("quality_override"):
                    metrics_lines.append(f"单场画质覆盖：{task.get('quality_override')}")
            elif bucket == "queued":
                self.task_detail_title.setText("回放排队详情")
                qpos = task.get("queue_position")
                max_c = int(
                    (_ctx["settings"].get("max_concurrent") if _ctx is not None else self.backend.get_setting("max_concurrent"))
                    or 2
                )
                metrics_lines.append(f"队列顺位：第 #{qpos or 1} 位")
                metrics_lines.append(f"等待原因：受最大同时录制路数（{max_c} 路）限制，空出名额后自动开始")
                if task.get("important"):
                    metrics_lines.append("优先级：已标星优先调度")
            else:
                self.task_detail_title.setText("异常诊断")
                err_sum = str(task.get("error_summary") or "任务未能正常完成")
                err_sug = str(task.get("error_suggestion") or "")
                err_det = str(task.get("error_detail") or "")
                self.task_error_lbl.setText(err_sum)
                self.task_error_lbl.setVisible(True)
                if err_sug:
                    self.task_suggestion_lbl.setText(f"建议：{err_sug}")
                    self.task_suggestion_lbl.setVisible(True)
                if err_det:
                    tech_key = f"task:{task.get('job_id') or ''}"
                    expanded = bool(tech_key and self._expanded_task_tech_key == tech_key)
                    self.task_tech_box.setPlainText(err_det)
                    self.task_tech_toggle.setText(
                        "收起技术详情 ▾" if expanded else "展开技术详情 ▸"
                    )
                    self.task_tech_toggle.setVisible(True)
                    self.task_tech_box.setVisible(expanded)
                metrics_lines.append(
                    f"发生时间：{_format_notice_local_time(task.get('updated_at'), short=False) or '—'}"
                )
            self.task_metrics_lbl.setText("\n".join(metrics_lines))

            # Task footer buttons
            eid = str(task.get("eid") or "")
            live_streams = (
                watch_bridge.episode_live_watch_streams(
                    self, eid, views=_ctx["active_streams"] if _ctx is not None else None
                )
                if bucket == "active" and eid
                else []
            )
            self.watch_btn.setVisible(bool(live_streams))
            self.task_retry_btn.setVisible(bool(task.get("can_retry")))
            self.task_dismiss_btn.setVisible(bool(task.get("can_dismiss")))
            can_cancel = bool(task.get("can_cancel"))
            self.task_cancel_btn.setVisible(can_cancel)
            if can_cancel:
                if bucket == "active":
                    self.task_cancel_btn.setText("停止录制")
                    self.task_cancel_btn.setObjectName("danger")
                elif bucket == "queued":
                    self.task_cancel_btn.setText("取消下载")
                    self.task_cancel_btn.setObjectName("subtle_danger")
                else:
                    self.task_cancel_btn.setText("取消预约")
                    self.task_cancel_btn.setObjectName("subtle_danger")
                self.task_cancel_btn.style().unpolish(self.task_cancel_btn)
                self.task_cancel_btn.style().polish(self.task_cancel_btn)
            self.task_open_episode_btn.setVisible(bool(eid))
            self.inspector_actions.setVisible(
                bool(live_streams)
                or bool(task.get("can_retry"))
                or bool(task.get("can_dismiss"))
                or can_cancel
                or bool(eid)
            )
            return

        if self.tab == "library":
            if self._selected_library_item is None:
                self._show_inspector_empty(
                    "选择一个成片", "点击左侧任意成片查看信息或打开文件"
                )
                return
            self.inspector_stack.setCurrentWidget(self.inspector_content)
            item = self._selected_library_item
            self.status_pill.setText(str(item.get("grade_label") or ""))
            self.series_lbl.setText(str(item.get("series") or ""))
            self.custom_folder_btn.setVisible(False)
            self._set_inspector_title(str(item.get("title") or ""))
            self.cast_lbl.setText(
                f"{item.get('camera_label', '')} · {item.get('quality_label', '')} · {item.get('size_label', '')}"
            )
            rec_time = _format_notice_local_time(item.get("created_at"), short=False)
            ep_ts = item.get("episode_start_ts")
            if ep_ts:
                ep_local, _ = _format_local_and_jst(ep_ts, always_show_year=True)
                self.time_lbl.setText(f"播出 {ep_local}  ·  录于 {rec_time}" if rec_time else f"播出 {ep_local}")
            else:
                self.time_lbl.setText(rec_time)
            self.multi_cam_lbl.setVisible(False)

            summary_text = str(item.get("continuity_summary") or item.get("note") or "").strip()
            if summary_text:
                self.desc_edit.setPlainText(summary_text)
                self.desc_edit.setVisible(True)
                self.desc_empty_lbl.setVisible(False)
            else:
                self.desc_edit.clear()
                self.desc_edit.setVisible(False)
                self.desc_empty_lbl.setText("成片已就绪，可直接点击下方按钮播放或打开所在文件夹。")
                self.desc_empty_lbl.setVisible(True)

            tech_text = str(item.get("continuity_technical") or "").strip()
            if bool(item.get("has_continuity_technical")) and tech_text:
                art_id = str(item.get("artifact_id") or "")
                expanded = bool(art_id and self._expanded_continuity_art_id == art_id)
                self.continuity_tech_edit.setPlainText(tech_text)
                self.continuity_panel_wrap.setVisible(True)
                self.continuity_tech_frame.setVisible(expanded)
                self.continuity_toggle.setText(
                    "收起原 TS 分片对照明细 ▾" if expanded else "展开原 TS 分片对照明细 ▸"
                )

            self.booking_group.setVisible(False)
            self.artifact_box.setVisible(False)
            self.view_episode_btn.setVisible(False)
            self.watch_btn.setVisible(False)
            fp = str(item.get("file_path") or "")
            self.open_video_btn.setVisible(bool(fp))
            self.open_folder_btn.setText("打开所在文件夹")
            self.open_folder_btn.setVisible(bool(fp))
            item_eid = str(item.get("eid") or "")
            item_cam = str(item.get("camera") or "main")
            if _ctx is not None:
                has_live_job = bool(item.get("is_active_job")) or any(
                    str(j.get("camera") or "main") == item_cam
                    and str(j.get("state") or "") in ("BOOKED", "RUNNING", "HEALING_WAIT")
                    for j in _ctx["jobs_by_eid"].get(item_eid, ())
                )
            else:
                has_live_job = bool(item.get("is_active_job")) or self._has_active_job_for_target(
                    item_eid, item_cam
                )
            can_rebook = (
                not self.offline
                and str(item.get("grade") or "").upper() != "COMPLETE"
                and bool(item.get("has_archive"))
                and bool(item_eid)
                and not has_live_job
            )
            self.rebook_vod_btn.setVisible(can_rebook)
            can_recycle = not self.offline and bool(item.get("artifact_id")) and not bool(item.get("is_active_job"))
            self.recycle_library_btn.setVisible(can_recycle)
            self.book_btn.setVisible(False)
            self.cancel_btn.setVisible(False)
            self.inspector_actions.setVisible(bool(fp) or can_rebook or can_recycle)
            self._sync_follow_buttons(None)
            return

        # Notices tab: strictly dispatch to notice view or empty state (never fall through to episode)
        if self.tab == "notices":
            if self._selected_notice is None:
                self._show_inspector_empty(
                    "选择一条通知", "点击左侧通知查看详情与处理建议"
                )
                return
            self.inspector_stack.setCurrentWidget(self.inspector_content)
            n = self._selected_notice
            eid = str(n.get("eid") or "").strip()
            level = str(n.get("level") or "info").lower()
            is_err_notice = level == "error" or n.get("notice_id") == "__sync_error__"
            self.status_pill.setText("已读" if n.get("read") else "未读")
            self.series_lbl.setText("异常提醒" if is_err_notice else "系统通知")
            self.custom_folder_btn.setVisible(False)
            self._set_inspector_title(str(n.get("title") or ""))
            self.cast_lbl.setText("")
            self.time_lbl.setText(_format_notice_local_time(n.get("created_at")))
            body_text = str(n.get("body") or "").strip()
            detail_text = str(n.get("detail") or "").strip()
            if is_err_notice and not self.offline:
                self.multi_cam_lbl.setText("建议：可点击下方「重试刷新」或「打开环境自检」快速定位问题。")
                self.multi_cam_lbl.setVisible(True)
            else:
                self.multi_cam_lbl.setVisible(False)
            if len(body_text) > 42 or "\n" in body_text:
                self.desc_edit.setPlainText(body_text)
                self.desc_edit.setVisible(True)
                self.desc_empty_lbl.setVisible(False)
            else:
                self.desc_edit.setPlainText(body_text)
                self.desc_edit.setVisible(False)
                self.desc_empty_lbl.setText(body_text)
                self.desc_empty_lbl.setVisible(bool(body_text))
            if detail_text and detail_text not in body_text:
                nk = _notice_stable_key(n)
                tech_key = f"notice:{nk}" if nk else ""
                expanded = bool(tech_key and self._expanded_task_tech_key == tech_key)
                self.task_detail_card.setVisible(True)
                self.task_detail_title.setText("排障参考")
                self.task_metrics_lbl.setText("")
                self.task_tech_box.setPlainText(detail_text)
                self.task_tech_toggle.setText(
                    "收起技术详情 ▾" if expanded else "展开技术详情 ▸"
                )
                self.task_tech_toggle.setVisible(True)
                self.task_tech_box.setVisible(expanded)
            self.booking_group.setVisible(False)
            self.artifact_box.setVisible(False)
            self.view_episode_btn.setVisible(bool(eid))
            show_retry = bool(is_err_notice and not self.offline and not eid)
            self.notice_retry_btn.setVisible(show_retry)
            self.notice_diag_btn.setVisible(show_retry)
            self.watch_btn.setVisible(False)
            self.open_video_btn.setVisible(False)
            if _ctx is not None:
                n_jid = str(n.get("job_id") or "").strip()
                n_job = _ctx["jobs_by_id"].get(n_jid) if n_jid else None
                n_job_state = str(n_job.get("state") or "") if n_job else ""
                n_eid = eid or (str(n_job.get("eid") or "").strip() if n_job else "")
                rel_arts = tuple(
                    (str(a.get("artifact_id") or ""), str(a.get("file_path") or ""))
                    for a in _ctx["artifacts"]
                    if (n_jid and str(a.get("job_id") or "") == n_jid)
                    or (n_eid and str(a.get("eid") or "") == n_eid)
                )
                loc_cache_key = (
                    _notice_stable_key(n),
                    n_jid,
                    n_eid,
                    n_job_state,
                    rel_arts,
                    _ctx["output_dir"],
                )
                now_loc_m = time.monotonic()
                if (
                    self._notice_loc_cache is not None
                    and self._notice_loc_cache[0] == loc_cache_key
                    and (now_loc_m - self._notice_loc_cache[1]) < 3.0
                ):
                    notice_loc = self._notice_loc_cache[2]
                else:
                    notice_loc = self.backend.resolve_notice_location(
                        n,
                        jobs_by_id=_ctx["jobs_by_id"],
                        artifacts=_ctx["artifacts"],
                        episodes_by_eid=_ctx["episodes_by_eid"],
                    )
                    self._notice_loc_cache = (loc_cache_key, now_loc_m, notice_loc)
            else:
                notice_loc = self.backend.resolve_notice_location(n)
            if notice_loc is not None:
                self.open_folder_btn.setText(str(notice_loc.get("label") or "打开下载目录"))
                self.open_folder_btn.setVisible(True)
            else:
                self.open_folder_btn.setText("打开所在文件夹")
                self.open_folder_btn.setVisible(False)
            self.book_btn.setVisible(False)
            self.cancel_btn.setVisible(False)
            self.inspector_actions.setVisible(bool(eid) or show_retry or (notice_loc is not None))
            self._sync_follow_buttons(None)
            return

        if _ctx is not None:
            ep = _ctx["episodes_by_eid"].get(self.key) if self.key else None
        else:
            ep = self.backend.get_episode(self.key) if self.key else None
        if ep is None:
            self._show_inspector_empty(
                "选择一个节目", "点击左侧任意条目查看简介、状态与录制配置"
            )
            return

        self.inspector_stack.setCurrentWidget(self.inspector_content)
        self.view_episode_btn.setVisible(False)
        self.inspector_actions.setVisible(True)
        self._sync_follow_buttons(ep, follows=_ctx["follows"] if _ctx is not None else None)

        if _ctx is not None:
            ep_jobs = list(_ctx["jobs_by_eid"].get(self.key, ()))
            ep_arts = list(_ctx["arts_by_eid"].get(self.key, ()))
            def_cam = str(_ctx["settings"].get("default_camera") or "both").strip().lower()
            ctx_streams = _ctx["active_streams"]
        else:
            ep_jobs = self.backend.jobs_for_episode(self.key)
            ep_arts = [
                a for a in self.backend.list_library_items() if str(a.get("eid") or "") == self.key
            ]
            def_cam = str(self.backend.get_setting("default_camera") or "both").strip().lower()
            ctx_streams = None
        ep_status_txt = _episode_status_text(ep, ep_jobs, ep_arts)
        self.status_pill.setText(ep_status_txt)
        self.status_pill.setToolTip(_status_tooltip(ep_status_txt))
        self.series_lbl.setText(str(ep.get("series") or "单期节目"))
        self.custom_folder_btn.setVisible(bool(ep.get("program_id")))
        self._set_inspector_title(str(ep.get("title") or ""))
        self.cast_lbl.setText(f"出演：{_episode_cast_name(ep) or '未知'}")
        local_t, jst_t = _format_local_and_jst(ep.get("start_ts"), always_show_year=True)
        self.time_lbl.setText(f"本地 {local_t}  ·  {jst_t}" if jst_t else local_t)

        cameras = list(ep.get("cameras") or ())
        known_single_cam = services.is_known_single_camera(ep)
        arch_state = services.episode_archive_state(ep, int(time.time()))

        desc_text = str(ep.get("description") or "").strip()
        if desc_text:
            self.desc_edit.setPlainText(desc_text)
            self.desc_edit.setVisible(True)
            self.desc_empty_lbl.setVisible(False)
        else:
            self.desc_edit.setPlainText("")
            self.desc_edit.setVisible(False)
            self.desc_empty_lbl.setText("暂无官方简介")
            self.desc_empty_lbl.setVisible(True)

        # Populate booking controls from existing active jobs if any
        active_jobs = [
            j for j in ep_jobs if j.get("state") in ("BOOKED", "RUNNING", "HEALING_WAIT", "INTERRUPTED")
        ]
        booked_jobs = [j for j in active_jobs if j.get("state") == "BOOKED"]
        locked_jobs = [j for j in active_jobs if j.get("state") in ("RUNNING", "HEALING_WAIT")]
        fully_locked = bool(locked_jobs) and not booked_jobs
        non_recordable = (not active_jobs) and arch_state in (
            "unavailable",
            "cancelled",
            "gold_required",
            "planning",
        )

        if non_recordable:
            state_hints = {
                "unavailable": "该场直播已结束，当前无可用回放（官方未开放回放或回放已过观看期限）。",
                "gold_required": "该场回放仅限 NATSLIVE Gold 会员观看；当前账号暂未检测到对应会员权限。",
                "cancelled": "该场次已被官方取消播出，无需录制。",
                "planning": "该场次尚处于企划待定档阶段，待官方公布开播时间后即可预约。",
            }
            self.multi_cam_lbl.setText(state_hints[arch_state])
            self.multi_cam_lbl.setVisible(True)
        elif arch_state == "converting" and not active_jobs:
            self.multi_cam_lbl.setText(
                "直播刚结束，官方回放正在转码中；加入等待补录队列后将在上架时自动开始。"
            )
            self.multi_cam_lbl.setVisible(True)
        elif len(cameras) > 1:
            cam_label_map = {val: lbl for lbl, val in widgets.BOOKING_CAMERA_OPTIONS}
            def_label = cam_label_map.get(def_cam, "双机位（主+副）")
            self.multi_cam_lbl.setText(f"该场次提供多机位，默认已选择「{def_label}」，可在下方调整。")
            self.multi_cam_lbl.setVisible(True)
        elif known_single_cam:
            self.multi_cam_lbl.setText("该场次仅提供主机位，已默认按主机位录制。")
            self.multi_cam_lbl.setVisible(True)
        else:
            self.multi_cam_lbl.setVisible(False)

        if non_recordable:
            self.booking_group.setVisible(False)
            self.book_btn.setVisible(False)
            self.cancel_btn.setVisible(False)
            can_recheck = (not self.offline) and arch_state in (
                "unavailable",
                "gold_required",
                "planning",
            )
            probing_any = bool(self._archive_probe_eid)
            probing_this = bool(probing_any and self._archive_probe_eid == self.key)
            self.check_archive_btn.setVisible(can_recheck)
            self.check_archive_btn.setEnabled(can_recheck and not probing_any)
            if probing_this:
                self.check_archive_btn.setText("正在核查回放状态…")
            elif probing_any:
                self.check_archive_btn.setText("正在核查其他场次…")
            else:
                self.check_archive_btn.setText("重新检查回放状态")
        else:
            self.check_archive_btn.setVisible(False)
            self.booking_group.setVisible(True)
            if active_jobs:
                cams_set = {str(j.get("camera") or "main") for j in active_jobs}
                cam_val = "both" if len(cams_set) > 1 else next(iter(cams_set))
                c_idx = self.cam_combo.findData(cam_val)
                self.cam_combo.setCurrentIndex(c_idx if c_idx >= 0 else 0)
                ref_job = booked_jobs[0] if booked_jobs else active_jobs[0]
                job_mode = str(ref_job.get("mode") or "auto")
                m_idx = self.mode_box.findData(job_mode if job_mode in ("live", "vod") else "auto")
                self.mode_box.setCurrentIndex(m_idx if m_idx >= 0 else 0)
                self.auto_replay_chk.setChecked(any(bool(j.get("auto_replay", True)) for j in active_jobs))
                q_ov = ref_job.get("quality_override")
                qi = self.quality_override_combo.findData(q_ov)
                self.quality_override_combo.setCurrentIndex(qi if qi >= 0 else 0)
                r_ov = ref_job.get("max_runtime_override")
                ri = self.runtime_override_combo.findData(r_ov)
                self.runtime_override_combo.setCurrentIndex(ri if ri >= 0 else 0)
                is_running = any(j.get("state") == "RUNNING" for j in active_jobs)
                all_vod = all(str(j.get("mode") or "") == "vod" for j in active_jobs)
                if is_running:
                    self.cancel_btn.setText("停止录制")
                    self.cancel_btn.setObjectName("danger")
                elif all_vod:
                    self.cancel_btn.setText("取消补录")
                    self.cancel_btn.setObjectName("subtle_danger")
                else:
                    self.cancel_btn.setText("取消预约")
                    self.cancel_btn.setObjectName("subtle_danger")
                self.cancel_btn.style().unpolish(self.cancel_btn)
                self.cancel_btn.style().polish(self.cancel_btn)
                self.cancel_btn.setVisible(True)
                self._inspector_bound_eid = self.key
                self._inspector_bound_had_jobs = True
            else:
                needs_reset = (
                    self._inspector_bound_eid != self.key or self._inspector_bound_had_jobs
                )
                if needs_reset:
                    self.mode_box.blockSignals(True)
                    self.mode_box.setCurrentIndex(0)
                    self.mode_box.blockSignals(False)
                    default_cam = "main" if known_single_cam else def_cam
                    dc_idx = self.cam_combo.findData(default_cam)
                    self.cam_combo.setCurrentIndex(dc_idx if dc_idx >= 0 else 0)
                    auto_heal = (
                        _ctx["settings"].get("auto_vod_heal")
                        if _ctx is not None
                        else self.backend.get_setting("auto_vod_heal")
                    )
                    self.auto_replay_chk.setChecked(bool(auto_heal))
                    self.quality_override_combo.setCurrentIndex(0)
                    self.runtime_override_combo.setCurrentIndex(0)
                    self._inspector_bound_eid = self.key
                    self._inspector_bound_had_jobs = False
                self.cancel_btn.setVisible(False)

            controls_enabled = not fully_locked
            self.mode_box.setEnabled(controls_enabled)
            self.cam_combo.setEnabled(controls_enabled)
            self.auto_replay_chk.setEnabled(controls_enabled)
            self.quality_override_combo.setEnabled(controls_enabled)
            self.runtime_override_combo.setEnabled(controls_enabled)
            self.book_btn.setEnabled(controls_enabled)
            self._sync_booking_action_labels(ep=ep, active_jobs=active_jobs, locked_jobs=locked_jobs, fully_locked=fully_locked)
            self.book_btn.setVisible(True)

        # Live watch button
        live_streams = watch_bridge.episode_live_watch_streams(self, self.key, views=ctx_streams)
        self.watch_btn.setVisible(bool(live_streams))

        # Direct open buttons for finished artifacts
        primary_art = self._best_artifact_for_episode(ep_arts)
        self.open_folder_btn.setText("打开所在文件夹")
        if primary_art is not None:
            cam_lbl = services.camera_display_label(str(primary_art.get("camera") or "main"))
            grade_lbl = services.grade_display_label(str(primary_art.get("grade") or ""))
            sz_lbl = services.format_bytes(int(primary_art.get("bytes") or 0))
            self.artifact_summary_lbl.setText(f"{cam_lbl} · {grade_lbl} · {sz_lbl}")
            self.artifact_box.setVisible(True)
            self.open_video_btn.setVisible(True)
            self.open_folder_btn.setVisible(True)
        else:
            self.artifact_box.setVisible(False)
            self.open_video_btn.setVisible(False)
            self.open_folder_btn.setVisible(False)

        self.inspector_actions.setVisible(
            self.book_btn.isVisible()
            or self.cancel_btn.isVisible()
            or self.check_archive_btn.isVisible()
            or self.watch_btn.isVisible()
            or self.open_video_btn.isVisible()
            or self.open_folder_btn.isVisible()
        )

    def _best_artifact_for_episode(self, arts: list[dict]) -> dict | None:
        if not arts:
            return None
        rank = {"COMPLETE": 0, "USABLE": 1, "FAILED": 2}
        return sorted(
            arts,
            key=lambda a: (
                rank.get(str(a.get("grade") or "").upper(), 9),
                0 if str(a.get("camera") or "main") == "main" else 1,
                -int(a.get("bytes") or 0),
            ),
        )[0]

    # ── Actions ───────────────────────────────────────────────────────────

    def _resolve_booking_mode(self, ep: dict) -> str:
        selected_mode = str(self.mode_box.currentData() or "auto")
        if selected_mode in ("live", "vod"):
            return selected_mode
        if ep.get("is_live"):
            return "live"
        if services.is_episode_ended(ep, int(time.time())) or ep.get("has_archive"):
            return "vod"
        return "live"

    def _check_selected_archive_status(self, _checked: bool = False) -> None:
        if self.offline or not self.key or self._archive_probe_eid:
            return
        target_eid = str(self.key).strip()
        self._archive_probe_eid = target_eid
        self.check_archive_btn.setEnabled(False)
        self.check_archive_btn.setText("正在核查回放状态…")
        self.set_status("正在向 NATSLIVE 核查该场次回放状态…", level="info", ttl_ms=0)
        refresh_fn = self.backend.refresh_episode_status

        def _worker() -> None:
            res: object = None
            err: BaseException | None = None
            try:
                res = refresh_fn(target_eid)
            except BaseException as exc:
                err = exc
            if self._shutdown_done:
                return
            try:
                self._archive_probe_emitter.finished.emit(target_eid, res, err)
            except RuntimeError:
                pass

        threading.Thread(target=_worker, daemon=True, name="natslive-archive-probe").start()

    def _on_archive_probe_finished(self, eid: str, res: object, exc: object) -> None:
        if self._shutdown_done:
            return
        self._archive_probe_eid = ""
        if isinstance(exc, BaseException):
            uerr = services.humanize_error(exc)
            self.set_status(f"核查回放状态失败：{uerr.summary}", level="error")
            self.render()
            return
        info = res if isinstance(res, dict) else {}
        ep = info.get("episode") if isinstance(info.get("episode"), dict) else None
        st = services.episode_archive_state(ep, int(time.time())) if ep is not None else "unavailable"
        if st == "available":
            self.set_status("已检测到可用回放，现在可以开始补录回放", level="success")
        elif st == "converting":
            self.set_status("官方回放正在转码中，可加入等待补录队列", level="info")
        elif st == "gold_required":
            self.set_status("经核查，该回放仅限 NATSLIVE Gold 会员观看", level="warning")
        elif st == "cancelled":
            self.set_status("经核查，该场次已被官方取消播出", level="warning")
        elif st == "upcoming" or st == "live":
            self.set_status("已更新该场次最新播出时间与状态", level="success")
        else:
            self.set_status("经实时核查，该场次当前无可用回放（未提供或已过保留期）", level="info")
        self.render()

    def _sync_booking_action_labels(
        self,
        *,
        ep: dict | None = None,
        active_jobs: list[dict] | None = None,
        locked_jobs: list[dict] | None = None,
        fully_locked: bool | None = None,
    ) -> None:
        if ep is None:
            ep = self.backend.get_episode(self.key) if self.key else None
        if ep is None:
            return
        if active_jobs is None:
            ep_jobs = self.backend.jobs_for_episode(self.key)
            active_jobs = [
                j for j in ep_jobs if j.get("state") in ("BOOKED", "RUNNING", "HEALING_WAIT", "INTERRUPTED")
            ]
        if locked_jobs is None:
            locked_jobs = [j for j in active_jobs if j.get("state") in ("RUNNING", "HEALING_WAIT")]
        if fully_locked is None:
            booked_jobs = [j for j in active_jobs if j.get("state") == "BOOKED"]
            fully_locked = bool(locked_jobs) and not booked_jobs

        eff_mode = self._resolve_booking_mode(ep)
        is_vod = eff_mode == "vod"
        arch_state = services.episode_archive_state(ep, int(time.time()))
        self.auto_replay_chk.setVisible(not is_vod and not _is_past_episode(ep, int(time.time())))
        if is_vod:
            self.booking_title_lbl.setText("回放补录配置")
        elif ep.get("is_live"):
            self.booking_title_lbl.setText("直播录制配置")
        else:
            self.booking_title_lbl.setText("预约录制配置")

        if fully_locked:
            has_running = any(j.get("state") == "RUNNING" for j in locked_jobs)
            self.book_btn.setText(
                "录制进行中（不可修改）" if has_running else "等待回放补全（不可修改）"
            )
        elif active_jobs:
            self.book_btn.setText("保存设置")
        elif is_vod and arch_state == "converting":
            self.book_btn.setText("加入等待补录")
        elif is_vod:
            self.book_btn.setText("开始补录回放")
        elif ep.get("is_live"):
            self.book_btn.setText("立即录制直播")
        else:
            self.book_btn.setText("预约录制")

    def _book_selected(self, _checked: bool = False) -> None:
        if not self.key:
            return
        ep = self.backend.get_episode(self.key)
        if ep is None:
            self.set_status("未找到当前节目信息", level="warning")
            return
        cam_val = str(self.cam_combo.currentData() or "main")
        cameras = ("main", "secondary") if cam_val == "both" else (cam_val,)
        mode = self._resolve_booking_mode(ep)
        is_starred = self.key in set(self.backend.get_starred_eids())
        try:
            res = self.backend.update_episode_booking(
                self.key,
                cameras=cameras,
                mode=mode,
                important=is_starred,
                auto_replay=self.auto_replay_chk.isChecked(),
                quality_override=self.quality_override_combo.currentData(),
                max_runtime_override=self.runtime_override_combo.currentData(),
            )
        except Exception as exc:
            uerr = services.humanize_error(exc)
            err_prefix = "发起补录失败" if mode == "vod" else "操作失败"
            self.set_status(f"{err_prefix}：{uerr.summary}", level="error")
            return
        if isinstance(res, dict) and res.get("updated") is False:
            self.set_status("任务已进入录制或补全阶段，无法修改录制设置", level="warning")
            self.render()
            return
        cancelled = list(res.get("cancelled") or []) if isinstance(res, dict) else []
        if cancelled:
            self.set_status(f"已更新录制设置，并取消 {len(cancelled)} 项旧机位任务", level="success")
        elif mode == "vod":
            self.set_status("已加入回放补录队列", level="success")
        elif ep.get("is_live"):
            self.set_status("已加入直播录制队列", level="success")
        elif _is_past_episode(ep, int(time.time())):
            self.set_status("已加入录制队列", level="success")
        else:
            self.set_status("已保存预约设置（直播录制）", level="success")
        self.render()

    def _cancel_selected(self, _checked: bool = False) -> None:
        if not self.key:
            return
        jobs = self.backend.jobs_for_episode(self.key)
        cancellable = [
            j for j in jobs if j.get("state") in ("BOOKED", "RUNNING", "HEALING_WAIT", "INTERRUPTED")
        ]
        if not cancellable:
            self.set_status("没有可取消的任务", level="info")
            return
        # 2A (P1-11): Require explicit Chinese confirmation before stopping active RUNNING recordings.
        if any(j.get("state") == "RUNNING" for j in cancellable):
            ok = dialogs.confirm_dialog(
                self,
                "停止录制",
                "当前场次正在录制中，停止后将立即结束本次录制任务。确定要停止吗？",
                confirm_text="停止录制",
                cancel_text="继续录制",
                danger=True,
            )
            if not ok:
                return
        cancelled = 0
        for j in cancellable:
            try:
                if self.backend.cancel_job(str(j["job_id"])):
                    cancelled += 1
            except Exception as exc:
                uerr = services.humanize_error(exc)
                self.set_status(f"取消失败：{uerr.summary}", level="error")
                return
        self.set_status(
            f"已取消 {cancelled} 项任务" if cancelled else "没有可取消的任务",
            level="info",
        )
        self.render()

    def _retry_selected_task(self, _checked: bool = False) -> None:
        task = self._selected_task_item
        if not task:
            return
        jid = str(task.get("job_id") or "")
        if not jid:
            return
        try:
            self.backend.retry_job(jid)
        except Exception as exc:
            uerr = services.humanize_error(exc)
            self.set_status(f"重试失败：{uerr.summary}", level="error")
            return
        self.set_status("已重新加入录制队列", level="success")
        self.render()

    def _dismiss_selected_task(self, _checked: bool = False) -> None:
        task = self._selected_task_item
        if not task:
            return
        jid = str(task.get("job_id") or "")
        if not jid:
            return
        try:
            ok = bool(self.backend.dismiss_job(jid))
        except Exception as exc:
            uerr = services.humanize_error(exc)
            self.set_status(f"移除异常失败：{uerr.summary}", level="error")
            return
        if ok:
            self._selected_task_job_id = ""
            self._selected_task_item = None
            self.set_status("已移除异常记录", level="info")
        self.render()

    def _cancel_selected_task(self, _checked: bool = False) -> None:
        task = self._selected_task_item
        if not task:
            return
        jid = str(task.get("job_id") or "")
        if not jid:
            return
        if str(task.get("state") or "") == "RUNNING":
            ok = dialogs.confirm_dialog(
                self,
                "停止录制",
                "当前任务正在录制中，停止后将立即结束本次录制任务。确定要停止吗？",
                confirm_text="停止录制",
                cancel_text="继续录制",
                danger=True,
            )
            if not ok:
                return
        try:
            ok = bool(self.backend.cancel_job(jid))
        except Exception as exc:
            uerr = services.humanize_error(exc)
            self.set_status(f"取消失败：{uerr.summary}", level="error")
            return
        if ok:
            self._selected_task_job_id = ""
            self._selected_task_item = None
            self.set_status("已取消该任务", level="info")
        self.render()

    def _open_selected_task_episode(self, _checked: bool = False) -> None:
        task = self._selected_task_item
        if not task:
            return
        eid = str(task.get("eid") or "").strip()
        if eid:
            self.select_episode(eid)

    def _has_active_job_for_target(self, eid: str, camera: str) -> bool:
        if not eid:
            return False
        cam_cf = str(camera or "main").strip().casefold() or "main"
        for job in self.backend.jobs_for_episode(eid):
            if (
                str(job.get("camera") or "main").strip().casefold() == cam_cf
                and str(job.get("state") or "") in ("BOOKED", "RUNNING", "HEALING_WAIT")
            ):
                return True
        return False

    def _rebook_selected_library_vod(self, _checked: bool = False) -> None:
        item = self._selected_library_item
        if not item:
            return
        eid = str(item.get("eid") or "").strip()
        cam = str(item.get("camera") or "main").strip() or "main"
        if not eid:
            return
        if bool(item.get("is_active_job")) or self._has_active_job_for_target(eid, cam):
            self.set_status("该机位已有进行中或排队中的录制任务", level="info")
            self.set_task_view("active")
            return
        try:
            self.backend.book_episode(eid, cameras=(cam,), mode="vod")
        except Exception as exc:
            uerr = services.humanize_error(exc)
            self.set_status(f"发起补录失败：{uerr.summary}", level="error")
            return
        self.set_status("已加入回放补录队列", level="success")
        self.set_task_view("queued")

    def _recycle_selected_library_item(self, _checked: bool = False) -> None:
        item = self._selected_library_item
        if not item:
            return
        art_id = str(item.get("artifact_id") or "").strip()
        title = str(item.get("title") or "")
        if not art_id:
            return
        if not dialogs.confirm_dialog(
            self,
            "移入回收站",
            f"确定将「{title}」移入系统回收站吗？",
            confirm_text="移入回收站",
            cancel_text="取消",
            danger=True,
        ):
            return
        try:
            self.backend.recycle_artifact(art_id)
        except Exception as exc:
            uerr = services.humanize_error(exc)
            self.set_status(f"移入回收站失败：{uerr.summary}", level="error")
            return
        self._selected_library_item = None
        self.set_status(f"已将「{title}」移入回收站", level="success")
        self.render()

    def _selected_artifact_path(self) -> Path | None:
        if self._selected_library_item is not None:
            fp = str(self._selected_library_item.get("file_path") or "")
            return Path(fp) if fp else None
        if self.key:
            arts = [
                a for a in self.backend.list_library_items() if str(a.get("eid") or "") == self.key
            ]
            best = self._best_artifact_for_episode(arts)
            if best is not None and best.get("file_path"):
                return Path(str(best["file_path"]))
        return None

    def _open_selected_video(self, _checked: bool = False) -> None:
        p = self._selected_artifact_path()
        if p is None:
            self.set_status("未找到对应的成片文件", level="warning")
            return
        if not p.exists():
            self.set_status("未找到视频文件，可能已被移动或清理", level="warning")
            return
        if G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(p))) is False:
            self.set_status("无法打开视频文件，请检查系统默认播放器", level="error")

    def _open_selected_folder(self, _checked: bool = False) -> None:
        if self.tab == "notices" and self._selected_notice is not None:
            loc = self.backend.resolve_notice_location(self._selected_notice)
            if loc is None:
                self.set_status("未找到对应的下载目录，文件可能已被移动或清理", level="warning")
                return
            folder = Path(loc["folder"])
            if not folder.exists():
                self.set_status("未找到对应的下载目录，文件可能已被移动或清理", level="warning")
                return
            if G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(folder))) is False:
                self.set_status("无法打开所在文件夹", level="error")
            return
        p = self._selected_artifact_path()
        if p is None:
            self.set_status("未找到对应的成片目录", level="warning")
            return
        folder = p.parent
        if not folder.exists():
            self.set_status("未找到成片所在文件夹", level="warning")
            return
        if G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(folder))) is False:
            self.set_status("无法打开所在文件夹", level="error")

    def _edit_custom_program_folder(self, _checked: bool = False) -> None:
        ep = self.backend.get_episode(self.key) if self.key else None
        if not ep or not ep.get("program_id"):
            return
        prog_id = str(ep["program_id"])
        text, ok = dialogs.prompt_text_dialog(
            self,
            "自定义系列目录名",
            "留空则恢复使用默认系列名：",
            initial_text=str(ep.get("series") or ""),
        )
        if not ok:
            return
        try:
            self.backend.set_custom_program_folder(prog_id, text.strip() or None)
            self.set_status("已更新系列目录名", level="success")
        except Exception as exc:
            uerr = services.humanize_error(exc)
            self.set_status(f"更新系列目录名失败：{uerr.summary}", level="error")
            return
        self.render()

    def _toggle_follow_current(self, _checked: bool = False) -> None:
        ep = self.backend.get_episode(self.key) if self.key else None
        if not ep:
            self.set_status("请先选中一个节目", level="warning")
            return
        name = _primary_cast_name(ep)
        if not name:
            self.set_status("当前节目无出演者信息", level="warning")
            return
        follows_cf = {str(f).strip().casefold() for f in self.backend.get_follows() if str(f).strip()}
        if name.casefold() in follows_cf:
            self.backend.unfollow(name)
            self.set_status(f"已取消关注：{name}", level="info")
        else:
            self.backend.follow(name)
            self.set_status(f"已关注：{name}", level="success")
        self.render()

    def _mark_all_read(self, _checked: bool = False) -> None:
        try:
            count = self.backend.mark_all_notices_read()
            self.set_status(f"已将 {count} 条通知标为已读", level="success")
        except Exception as exc:
            uerr = services.humanize_error(exc)
            self.set_status(f"操作失败：{uerr.summary}", level="error")
            return
        self.render()

    def _refresh_schedule(self, _checked: bool = False) -> None:
        if self.offline:
            self.set_status("离线预览模式不会联网刷新节目表", level="info")
            return
        started = self.backend.refresh_schedule_async(enrich_public=True)
        if started:
            self._dismissed_sync_error = ""
            self._is_syncing = True
            self.refresh_btn.setEnabled(False)
            self.refresh_btn.setToolTip("正在刷新节目表…")
            self.set_status("正在后台刷新节目表…", level="info", ttl_ms=0)
            if not self._rows:
                self.render()
        else:
            self.set_status("节目表正在刷新中", level="info")

    def _open_settings_dialog(self, _checked: bool = False) -> None:
        dialogs.settings_dialog(self, self)

    def _open_library_dialog(self, _checked: bool = False) -> None:
        dialogs.library_dialog(self, self)

    def _open_diagnostics_dialog(self, _checked: bool = False) -> None:
        dialogs.diagnostics_dialog(self, self)

    def _open_auth_dialog(self, _checked: bool = False) -> None:
        dialogs.auth_setup_dialog(self, self)

    def _open_add_episode_dialog(self, _checked: bool = False) -> None:
        dialogs.add_episode_dialog(self, self)

    # ── Heartbeat & Lifecycle ─────────────────────────────────────────────

    def pulse(self) -> None:
        events = self.backend.drain_events()
        try:
            self.backend.tick()
        except Exception as exc:
            LOG.warning("backend.tick() failed: %s", exc)
        active_views = self.backend.active_streams()
        watch_bridge.refresh_watch_snapshot(self, views=active_views)

        # Update Windows power hold state
        if self.power is not None:
            stay_awake = bool(self.backend.get_setting("stay_awake"))
            try:
                keep_awake, next_wake = self.backend.power_schedule_state()
                self.power.apply(stay_awake and keep_awake, next_wake if stay_awake else None)
            except Exception as exc:
                LOG.warning("power.apply failed: %s", exc)

        if events:
            for ev in events:
                if ev.get("event") == "sync_done":
                    self._dismissed_sync_error = ""
                    self.set_status("节目表已更新", level="success")
                elif ev.get("event") == "sync_error":
                    uerr = services.humanize_error(ev.get("error", ""))
                    self.set_status(f"刷新节目表失败：{uerr.summary}", level="error")
            self.render(active_streams=active_views)
        elif active_views or (
            self.tab == "booked" and self._task_subtab == "scheduled"
        ):
            self.render(active_streams=active_views)

    def _on_tray_activated(self, reason: W.QSystemTrayIcon.ActivationReason) -> None:
        if reason in (W.QSystemTrayIcon.Trigger, W.QSystemTrayIcon.DoubleClick):
            self.restore()

    def restore(self) -> None:
        if self._shutdown_done or self._quitting:
            return
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def quit_app(self) -> None:
        self._quitting = True
        self.close()
        app = W.QApplication.instance()
        if app is not None:
            app.quit()

    def shutdown_backend(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self.timer.stop()
        self._status_timer.stop()
        theme.off_system_change(self._theme_cb)
        watch_bridge.stop_watch_server(self)
        if self.power is not None:
            try:
                self.power.close()
            except Exception:
                pass
            self.power = None
        if self.tray is not None:
            self.tray.hide()
        try:
            self.backend.shutdown()
        except Exception as exc:
            LOG.warning("backend.shutdown() failed: %s", exc)

    def _restore_window_state(self) -> None:
        if self.offline:
            return
        raw = self.backend.get_setting("window_state")
        if not isinstance(raw, dict) or not raw:
            return
        w = raw.get("width")
        h = raw.get("height")
        x = raw.get("x")
        y = raw.get("y")
        eff_w = w if isinstance(w, int) else self.width()
        eff_h = h if isinstance(h, int) else self.height()

        target_screen = None
        if isinstance(x, int) and isinstance(y, int):
            saved_rect = C.QRect(x, y, max(1, eff_w), max(1, eff_h))
            target_screen = G.QGuiApplication.screenAt(saved_rect.center())
            if target_screen is None:
                best_area = 0
                for scr in G.QGuiApplication.screens():
                    inter = scr.availableGeometry().intersected(saved_rect)
                    area = inter.width() * inter.height() if inter.isValid() else 0
                    if area > best_area:
                        best_area = area
                        target_screen = scr
        if target_screen is None:
            target_screen = self.screen() or G.QGuiApplication.primaryScreen()
        avail = (
            target_screen.availableGeometry()
            if target_screen is not None
            else C.QRect(0, 0, 1920, 1080)
        )
        avail_w = max(1, avail.width())
        avail_h = max(1, avail.height())
        eff_min_w = min(self._DESIGN_MIN_WIDTH, avail_w)
        eff_min_h = min(self._DESIGN_MIN_HEIGHT, avail_h)
        self.setMinimumSize(eff_min_w, eff_min_h)
        if isinstance(w, int) and isinstance(h, int):
            clamped_w = max(eff_min_w, min(w, avail_w))
            clamped_h = max(eff_min_h, min(h, avail_h))
            self.resize(clamped_w, clamped_h)
        else:
            clamped_w = max(eff_min_w, min(self.width(), avail_w))
            clamped_h = max(eff_min_h, min(self.height(), avail_h))
            if clamped_w != self.width() or clamped_h != self.height():
                self.resize(clamped_w, clamped_h)
        if isinstance(x, int) and isinstance(y, int):
            max_x = avail.left() + max(0, avail_w - self.width())
            max_y = avail.top() + max(0, avail_h - self.height())
            cx = max(avail.left(), min(x, max_x))
            cy = max(avail.top(), min(y, max_y))
            self.move(cx, cy)
        self.set_saved_normal_geometry(self.geometry())
        sizes = raw.get("splitter_sizes")
        if (
            isinstance(sizes, list)
            and len(sizes) == 2
            and all(isinstance(v, int) and v >= 100 for v in sizes)
        ):
            self.main_splitter.setSizes(sizes)
        if raw.get("maximized") is True:
            self.setWindowState(self.windowState() | C.Qt.WindowMaximized)

    def _save_window_state(self) -> None:
        if self.offline:
            return
        try:
            is_max = bool(self.windowState() & C.Qt.WindowMaximized)
            geom = self.saved_normal_geometry()
            sizes = [max(100, int(v)) for v in self.main_splitter.sizes()]
            state: dict[str, object] = {
                "x": int(geom.x()),
                "y": int(geom.y()),
                "width": max(300, int(geom.width())),
                "height": max(300, int(geom.height())),
                "maximized": is_max,
            }
            if len(sizes) == 2:
                state["splitter_sizes"] = sizes
            self.backend.update_settings({"window_state": state})
        except Exception as exc:
            LOG.debug("save window_state skipped: %s", exc)

    def _minimize_to_tray(self) -> None:
        self._save_window_state()
        self.hide()
        if not self._tray_hint_shown and self.tray is not None and self.tray.isVisible():
            self._tray_hint_shown = True
            try:
                self.tray.showMessage(
                    "NATSLIVE Recorder",
                    "已最小化到系统托盘继续后台待录；右键托盘图标可随时彻底退出。",
                    W.QSystemTrayIcon.Information,
                    3500,
                )
            except Exception:
                pass

    def closeEvent(self, event: G.QCloseEvent) -> None:
        if not self.offline and not self._quitting and self.tray is not None and self.tray.isVisible():
            action = str(self.backend.get_setting("close_action") or "ask").strip().lower()
            if action == "tray":
                self._minimize_to_tray()
                event.ignore()
                return
            if action == "ask":
                dlg = widgets.build_close_confirm_dialog(self)
                try:
                    res = dlg.exec()
                    chosen = (
                        str(getattr(dlg, "chosen_action", "cancel"))
                        if res == W.QDialog.Accepted
                        else "cancel"
                    )
                    remember = bool(getattr(dlg, "remember_choice", False))
                finally:
                    try:
                        dlg.setParent(None)
                        dlg.deleteLater()
                    except RuntimeError:
                        pass
                if chosen in ("tray", "quit") and remember:
                    try:
                        self.backend.update_settings({"close_action": chosen})
                    except Exception as exc:
                        LOG.warning("failed to persist close_action: %s", exc)
                if chosen == "tray":
                    self._minimize_to_tray()
                    event.ignore()
                    return
                if chosen == "quit":
                    self._quitting = True
                else:
                    event.ignore()
                    return
        self._save_window_state()
        self.shutdown_backend()
        event.accept()
        app = W.QApplication.instance()
        if app is not None:
            app.quit()
