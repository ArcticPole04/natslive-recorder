"""Light schedule view, local notifications and task inspector."""

from __future__ import annotations

import math
import queue
import re
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from recorder import cli
from recorder.credential import (
    OFFICIAL_LOGIN_URL,
    CredentialError,
    describe_credential_error,
    inspect_auth_file,
    parse_auth_file,
    parse_auth_input,
    setup_auth_state,
)
from recorder.doctor import run_doctor
from recorder.ledger import Ledger, read_ledger
from recorder.storage import inspect_storage, reclaim_runs
from recorder.util import StorageError

from . import icons, theme
from .core import (
    ACTIVE,
    DEFAULT_MAX_RUNTIME_S,
    MAX_MAX_RUNTIME_S,
    MIN_MAX_RUNTIME_S,
    PENDING,
    QUALITY_CHOICES,
    STATUS,
    Planner,
    camera_label,
    match,
    normalize_cfg_max_runtime_s,
    normalized,
    task_camera,
    task_episode_id,
    validate_quality,
)
from .live_watch import (
    LiveWatchServer,
    WatchStream,
    discover_players,
    launch_external_player,
    stream_slug,
)
from .runtime import _AUTH_ERROR_MESSAGES, production
from .source import lookup_episode
from .widgets import (
    Divider,
    EmptyStateWidget,
    EpisodeDelegate,
    MonitorBar,
    StatusBadgeDelegate,
    StatusPill,
    SwitchCheckBox,
    TaskCard,
    TimeOrReadDelegate,
    add_password_toggle,
    build_dialog_chrome,
)
from .windows import set_startup, startup

def label(text: str = "", role: str = "muted", wrap: bool = False) -> W.QLabel:
    w = W.QLabel(text)
    w.setObjectName(role)
    w.setTextFormat(C.Qt.PlainText)
    w.setWordWrap(wrap)
    if wrap:
        w.setTextInteractionFlags(C.Qt.TextSelectableByMouse)
    return w


def button(text: str, fn, role: str = "") -> W.QPushButton:
    b = W.QPushButton(text)
    b.setObjectName(role)
    b.clicked.connect(fn)
    b.setCursor(C.Qt.PointingHandCursor)
    return b


QUALITY_PRESETS = tuple(
    (q, "最高画质（best）" if q == "best" else q) for q in QUALITY_CHOICES
)
RUNTIME_PRESETS = (
    (86400, "24 小时（最长）"),
    (43200, "12 小时"),
    (28800, "8 小时"),
    (21600, "6 小时"),
    (14400, "4 小时（默认）"),
    (10800, "3 小时"),
    (7200, "2 小时"),
    (3600, "1 小时"),
    (1800, "30 分钟"),
)


def _valid_runtime_s(raw: object) -> int | None:
    if type(raw) is int and MIN_MAX_RUNTIME_S <= raw <= MAX_MAX_RUNTIME_S:
        return raw
    if (
        isinstance(raw, float)
        and math.isfinite(raw)
        and raw.is_integer()
        and MIN_MAX_RUNTIME_S <= raw <= MAX_MAX_RUNTIME_S
    ):
        return int(raw)
    return None


def _populate_quality_combo(
    combo: W.QComboBox,
    current_quality: object,
    *,
    include_global: bool,
    extra_qualities: tuple[object, ...] = (),
) -> None:
    items = list(QUALITY_PRESETS)
    seen_vals = {value for value, _text in items}
    customs: list[str] = []
    for candidate in (current_quality, *extra_qualities):
        if (
            isinstance(candidate, str)
            and candidate
            and candidate not in seen_vals
        ):
            try:
                valid = validate_quality(candidate)
            except ValueError:
                valid = None
            if valid is not None and valid not in seen_vals:
                seen_vals.add(valid)
                customs.append(valid)
    for custom_q in sorted(customs, key=lambda q: int(q[:-1]), reverse=True):
        height = int(custom_q[:-1])
        insert_at = len(items)
        for idx, (value, _text) in enumerate(items):
            if value != "best" and int(value[:-1]) < height:
                insert_at = idx
                break
        items.insert(insert_at, (custom_q, f"自定义（{custom_q}）"))
    combo.clear()
    if include_global:
        combo.addItem("跟随全局设置", None)
    for value, text in items:
        combo.addItem(text, value)
    if isinstance(current_quality, str) and current_quality:
        _select_combo_data(combo, current_quality)


def _fill_runtime_combo(
    combo: W.QComboBox,
    *,
    custom: int | None = None,
    extras: tuple[int | None, ...] = (),
    include_none: bool = False,
) -> None:
    combo.clear()
    if include_none:
        combo.addItem("跟随全局设置", None)
    items = dict(RUNTIME_PRESETS)
    for val in (custom, *extras):
        if val is not None and val not in items:
            items[val] = f"自定义（{val} 秒）"
    for seconds in sorted(items, reverse=True):
        combo.addItem(items[seconds], seconds)


def _select_combo_data(combo: W.QComboBox, value: object) -> None:
    idx = combo.findData(value)
    combo.setCurrentIndex(idx if idx >= 0 else 0)


def mark(mode: str | None = None) -> G.QIcon:
    m = theme.resolve_mode(mode or theme.current_mode())
    image = G.QPixmap(64, 64)
    image.fill(C.Qt.transparent)
    painter = G.QPainter(image)
    painter.setRenderHint(G.QPainter.Antialiasing)
    painter.setPen(C.Qt.NoPen)
    painter.setBrush(G.QColor(theme.token(m, "brand")))
    painter.drawRoundedRect(2, 2, 60, 60, 14, 14)
    painter.setBrush(G.QColor(theme.token(m, "text-on-brand")))
    for x, h in [(13, 14), (23, 32), (33, 22), (43, 38)]:
        painter.drawRoundedRect(x, 32 - h // 2, 6, h, 3, 3)
    painter.end()
    return G.QIcon(image)


def local(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).astimezone().strftime("%m/%d   %H:%M")


class Window(W.QMainWindow):
    def __init__(self, p: Planner, offline: bool = False):
        super().__init__()
        self.p = p
        self.offline = offline
        self.runtime = None
        self._shutdown_runtime = None
        self._watch_server: LiveWatchServer | None = None
        self._watch_lock = threading.Lock()
        self._watch_snapshot: list[WatchStream] = []
        self._recent_watch_streams: dict[str, tuple[WatchStream, float | None]] = {}
        self._watch_recent_ttl_s = 180.0
        self._watch_recent_cap = 16
        self.key = ""
        self._synced_camera_mode = ""
        self._synced_ref_key: str = ""
        self._inspector_drafts: dict[str, dict[str, object]] = {}
        self._syncing_controls: bool = False
        self.mode = 0
        self.rows = []
        self._ledger_snapshot = {
            "status": "unavailable",
            "runs": {},
            "error": "LedgerUnavailable",
        }
        self._ledger_signature = None
        self._ledger_stat_key = None
        self._ledger_last_read = 0.0
        self._disk_free_cache: tuple[float, Path | None, str] = (0.0, None, "—")
        self._reconciling = False
        self._reconcile_timer: C.QTimer | None = None
        self._closed = False
        self._auth_needs_attention = False
        self.notice_ids = {n["id"] for n in p.notices}
        self.quitting = False
        self.tray = None
        self.setWindowTitle("NATSLIVE Recorder" + (" · 离线预览" if offline else ""))
        theme.apply_theme(W.QApplication.instance(), getattr(p, "ui_theme", "system"))
        self.setWindowIcon(mark())
        self.resize(1280, 800)
        self.setMinimumSize(960, 600)
        root = W.QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = W.QVBoxLayout(root)
        outer.setContentsMargins(20, 0, 20, 0)
        outer.setSpacing(0)

        # --- App Bar (48px) ---
        appbar = W.QFrame()
        appbar.setObjectName("appbar")
        appbar.setFixedHeight(48)
        top = W.QHBoxLayout(appbar)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(10)
        self._logo_lbl = label("")
        self._logo_lbl.setPixmap(self.windowIcon().pixmap(28, 28))
        top.addWidget(self._logo_lbl)
        top.addWidget(label("NATSLIVE", "logo"))
        top.addSpacing(12)

        nav_capsule = W.QFrame()
        nav_capsule.setObjectName("nav_capsule")
        nav_lay = W.QHBoxLayout(nav_capsule)
        nav_lay.setContentsMargins(3, 3, 3, 3)
        nav_lay.setSpacing(2)
        self.tabs = []
        self._tab_titles = ["节目表", "我的预约", "录制记录", "提醒"]
        self._tab_icons = [
            ("calendar", "calendar_filled"),
            ("record", "record"),
            ("film", "film"),
            ("bell", "bell_filled"),
        ]
        group = W.QButtonGroup(self)
        for i, title in enumerate(self._tab_titles):
            b = button(title, lambda _, idx=i: self.switch(idx), "tab")
            b.setCheckable(True)
            b.setIconSize(C.QSize(16, 16))
            group.addButton(b)
            nav_lay.addWidget(b)
            self.tabs.append(b)
        self.tabs[0].setChecked(True)
        top.addWidget(nav_capsule)
        top.addStretch()

        self.auth_btn = button("账号接入" if offline else "已接入", self.auth_setup, "auth_pill")
        self.auth_btn.setEnabled(not offline)
        if offline:
            self.auth_btn.setToolTip("离线预览模式不读取或修改真实账号，请正式启动后使用")
        top.addWidget(self.auth_btn)
        self.doctor_btn = button("环境自检", self.doctor_dialog, "subtle")
        self.doctor_btn.setEnabled(not offline)
        if offline:
            self.doctor_btn.setToolTip("离线预览模式不探测真实运行环境，请正式启动后使用")
        top.addWidget(self.doctor_btn)
        self.settings_btn = button("设置", self.settings, "subtle")
        top.addWidget(self.settings_btn)
        self.theme_btn = button("", self._cycle_theme, "icon_btn")
        self.theme_btn.setFixedSize(30, 30)
        self.theme_btn.setToolTip("切换亮色 / 暗色主题")
        top.addWidget(self.theme_btn)
        outer.addWidget(appbar)
        outer.addWidget(Divider())

        # --- Monitor Bar (64px / 28px collapsed, hidden on Notices tab) ---
        self.monitor_bar = MonitorBar()
        self.monitor_bar.card_clicked.connect(self._on_monitor_card_clicked)
        outer.addWidget(self.monitor_bar)
        self._monitor_divider = Divider()
        outer.addWidget(self._monitor_divider)

        # --- Toolbar (48px) ---
        toolbar = W.QFrame()
        toolbar.setObjectName("toolbar")
        toolbar.setFixedHeight(48)
        tools = W.QHBoxLayout(toolbar)
        tools.setContentsMargins(0, 8, 0, 8)
        tools.setSpacing(8)
        self.search = W.QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumHeight(32)
        self.search.setPlaceholderText("搜索出演者、节目名或简介    Ctrl+F")
        self.search.setAccessibleName("搜索节目")
        self.search.setMaxLength(80)
        self._search_action = self.search.addAction(
            icons.icon("search", 16, color="text-tertiary"),
            W.QLineEdit.LeadingPosition,
        )
        self.search.textChanged.connect(self.render)
        tools.addWidget(self.search, 1)
        self.only = W.QCheckBox("只看关注")
        self.only.setObjectName("filter_chip")
        self.only.setCursor(C.Qt.PointingHandCursor)
        self.only.toggled.connect(self.render)
        tools.addWidget(self.only)
        self.follow_btn = button("关注出演者", self.follow)
        self.follow_btn.setMinimumHeight(32)
        tools.addWidget(self.follow_btn)
        self.read = button("全部已读", self.mark_read)
        self.read.setMinimumHeight(32)
        tools.addWidget(self.read)
        self.refresh = button("刷新节目表", self.reload, "subtle")
        self.refresh.setMinimumHeight(32)
        self.refresh.setEnabled(not offline)
        tools.addWidget(self.refresh)
        self.add_ep_btn = button("按场次号添加…", self.add_episode_dialog)
        self.add_ep_btn.setMinimumHeight(32)
        self.add_ep_btn.setEnabled(not offline)
        if offline:
            self.add_ep_btn.setToolTip("离线预览模式不查询真实场次，请正式启动后使用")
        tools.addWidget(self.add_ep_btn)
        outer.addWidget(toolbar)

        # --- Main Splitter (List + Inspector) ---
        splitter = W.QSplitter()
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(12)
        outer.addWidget(splitter, 1)
        left = W.QFrame()
        left.setObjectName("sheet")
        lay = W.QVBoxLayout(left)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        splitter.addWidget(left)
        self.table = W.QTableWidget(0, 3)
        t = self.table
        lay.addWidget(t, 1)
        t.setAccessibleName("节目与预约列表")
        t.setShowGrid(False)
        t.setWordWrap(False)
        t.verticalHeader().hide()
        t.verticalHeader().setDefaultSectionSize(56)
        t.setSelectionBehavior(W.QAbstractItemView.SelectRows)
        t.setSelectionMode(W.QAbstractItemView.SingleSelection)
        t.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        t.setTextElideMode(C.Qt.ElideRight)
        t.setMouseTracking(True)
        t.horizontalHeader().setFixedHeight(36)
        t.horizontalHeader().setDefaultAlignment(C.Qt.AlignLeft | C.Qt.AlignVCenter)
        t.horizontalHeader().setSectionResizeMode(1, W.QHeaderView.Stretch)
        t.setColumnWidth(0, 150)
        t.setColumnWidth(2, 140)
        t.setItemDelegateForColumn(0, TimeOrReadDelegate(t))
        t.setItemDelegateForColumn(1, EpisodeDelegate(t))
        t.setItemDelegateForColumn(2, StatusBadgeDelegate(t))
        t.currentCellChanged.connect(self.select)
        t.setMinimumWidth(420)
        self.empty = EmptyStateWidget()
        self.empty.action_triggered.connect(self._on_empty_action)
        lay.addWidget(self.empty, 1)
        lay.addWidget(Divider())
        self.summary = label("", "tertiary")
        self.summary.setAlignment(C.Qt.AlignRight | C.Qt.AlignVCenter)
        self.summary.setContentsMargins(14, 8, 14, 8)
        lay.addWidget(self.summary)

        # --- Inspector (360..420px) ---
        inspector = W.QFrame()
        inspector.setObjectName("sheet")
        inspector.setMinimumWidth(360)
        inspector.setMaximumWidth(420)
        splitter.addWidget(inspector)
        column = W.QVBoxLayout(inspector)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        scroll = W.QScrollArea()
        scroll.setFrameShape(W.QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(356)
        column.addWidget(scroll, 1)
        self.inspector = inspector
        self.side = W.QWidget()
        self.side.setObjectName("side")
        scroll.setWidget(self.side)
        panel = W.QVBoxLayout(self.side)
        panel.setContentsMargins(20, 16, 20, 16)
        panel.setSpacing(14)

        # Section 1: Header
        hdr_row = W.QHBoxLayout()
        hdr_row.setContentsMargins(0, 0, 0, 0)
        hdr_row.setSpacing(8)
        self.state = StatusPill()
        hdr_row.addWidget(self.state)
        self.series_lbl = label("", "tertiary", True)
        hdr_row.addWidget(self.series_lbl, 1)
        panel.addLayout(hdr_row)
        self.title = label("", "headline", True)
        self.cast = label("", "normal", True)
        panel.addWidget(self.title)
        panel.addWidget(self.cast)

        # Section 2: Time (local & JST side-by-side)
        time_row = W.QHBoxLayout()
        time_row.setContentsMargins(0, 0, 0, 0)
        time_row.setSpacing(10)
        local_tag = label("本地", "tz_tag")
        self._local_time_lbl = label("", "mono")
        jst_tag = label("日本", "tz_tag")
        self._jst_time_lbl = label("", "mono")
        time_row.addWidget(local_tag)
        time_row.addWidget(self._local_time_lbl)
        time_row.addSpacing(4)
        time_row.addWidget(jst_tag)
        time_row.addWidget(self._jst_time_lbl)
        time_row.addStretch()
        panel.addLayout(time_row)
        self.when = label("", "muted", True)
        self.when.setVisible(False)
        panel.addWidget(self.when)

        panel.addWidget(Divider())

        # Section 3: Details (cameras banner + bounded description + task cards)
        self.cameras_banner = W.QFrame()
        self.cameras_banner.setObjectName("info_banner")
        cb_lay = W.QHBoxLayout(self.cameras_banner)
        cb_lay.setContentsMargins(10, 8, 10, 8)
        cb_lay.setSpacing(8)
        self._cameras_icon = W.QLabel()
        self._cameras_icon.setFixedSize(16, 16)
        cb_lay.addWidget(self._cameras_icon, 0, C.Qt.AlignTop)
        self.cameras_hint = label("", "teal", True)
        self.cameras_hint.setObjectName("cameras_hint")
        cb_lay.addWidget(self.cameras_hint, 1)
        self.cameras_banner.setVisible(False)
        panel.addWidget(self.cameras_banner)

        self.body = W.QTextEdit()
        self.body.setReadOnly(True)
        self.body.setAccessibleName("节目原文与提醒")
        self.body.setMinimumHeight(56)
        self.body.setMaximumHeight(96)
        self.body.setSizePolicy(W.QSizePolicy.Expanding, W.QSizePolicy.Maximum)
        panel.addWidget(self.body)

        self._task_cards_wrap = W.QWidget()
        self._task_cards_lay = W.QVBoxLayout(self._task_cards_wrap)
        self._task_cards_lay.setContentsMargins(0, 0, 0, 0)
        self._task_cards_lay.setSpacing(8)
        self._task_cards_wrap.setVisible(False)
        panel.addWidget(self._task_cards_wrap)

        self.report = label("", "alert", True)
        self.report.setVisible(False)
        panel.addWidget(self.report)

        # Section 4: Reservation Settings (collapsible/conditional)
        self._settings_section = W.QWidget()
        set_lay = W.QVBoxLayout(self._settings_section)
        set_lay.setContentsMargins(0, 4, 0, 0)
        set_lay.setSpacing(10)
        set_lay.addWidget(Divider())
        set_lay.addWidget(label("预约设置", "section_title"))
        self.important = SwitchCheckBox("重要场次 · 资源冲突时优先")
        set_lay.addWidget(self.important)

        form = W.QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(8)
        form.setLabelAlignment(C.Qt.AlignLeft | C.Qt.AlignVCenter)
        self.replay = W.QComboBox()
        self.replay.setAccessibleName("回放标记")
        self.replay.addItems(["回放情况：未知", "有回放", "没有回放 · 优先保留直播"])
        self._replay_lbl = label("回放", "muted")
        form.addRow(self._replay_lbl, self.replay)

        self.camera_box = W.QComboBox()
        self.camera_box.setAccessibleName("录制机位")
        self.camera_box.addItems([
            "录制机位：仅主机位（默认）",
            "录制机位：主 + 副双机位并发",
            "录制机位：仅副机位",
        ])
        self.camera_box.setToolTip(
            "同场双机位将占用 2 路并发槽位；建议将单任务分片线程数控制在 1–3 以降低限流风险"
        )
        self._camera_lbl = label("机位", "muted")
        form.addRow(self._camera_lbl, self.camera_box)
        set_lay.addLayout(form)

        self.advanced_toggle = W.QPushButton("高级选项（画质 / 时长） ▸")
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setChecked(False)
        self.advanced_toggle.setObjectName("advanced_toggle")
        self.advanced_toggle.setCursor(C.Qt.PointingHandCursor)
        self.advanced_toggle.toggled.connect(self._on_advanced_toggled)
        set_lay.addWidget(self.advanced_toggle)

        self.advanced_panel = W.QFrame()
        self.advanced_panel.setObjectName("advanced_panel")
        adv_lay = W.QFormLayout(self.advanced_panel)
        adv_lay.setContentsMargins(10, 10, 10, 10)
        adv_lay.setSpacing(8)
        self.quality_box = W.QComboBox()
        self.quality_box.setObjectName("task_quality_box")
        self.quality_box.setAccessibleName("单场画质覆盖")
        _populate_quality_combo(self.quality_box, None, include_global=True)
        self.runtime_box = W.QComboBox()
        self.runtime_box.setObjectName("task_max_runtime_box")
        self.runtime_box.setAccessibleName("单场最长录制时长")
        _fill_runtime_combo(self.runtime_box, include_none=True)
        self.important.toggled.connect(
            lambda checked: self._record_draft("important", bool(checked))
        )
        self.replay.currentIndexChanged.connect(
            lambda idx: self._record_draft(
                "replay", ["unknown", "yes", "no"][idx]
            )
            if 0 <= idx < 3
            else None
        )
        self.camera_box.currentIndexChanged.connect(
            lambda idx: self._record_draft("camera", ("main", "both", "secondary")[idx])
            if 0 <= idx < 3
            else None
        )
        self.quality_box.currentIndexChanged.connect(
            self._on_quality_box_changed
        )
        self.runtime_box.currentIndexChanged.connect(
            self._on_runtime_box_changed
        )
        adv_lay.addRow(label("单场画质", "muted"), self.quality_box)
        adv_lay.addRow(label("单场最长录制", "muted"), self.runtime_box)
        self.advanced_panel.setVisible(False)
        set_lay.addWidget(self.advanced_panel)
        panel.addWidget(self._settings_section)
        panel.addStretch()

        # Section 5: Fixed Bottom Actions Bar
        act_bar = W.QFrame()
        act_bar.setObjectName("inspector_actions")
        act_lay = W.QVBoxLayout(act_bar)
        act_lay.setContentsMargins(20, 12, 20, 14)
        act_lay.setSpacing(8)
        self.book_btn = button("预约录制", self.book, "primary")
        self.book_btn.setMinimumHeight(40)
        act_lay.addWidget(self.book_btn)

        self.watch_btn = button("实时观看", self.watch_live, "primary")
        self.watch_btn.setMinimumHeight(36)
        self.watch_btn.setToolTip(
            "本地只读回环实时观看（支持浏览器双屏回看及 VLC / ffplay 外部播放器，零影响录制）"
        )
        self.watch_btn.setVisible(False)
        act_lay.addWidget(self.watch_btn)

        sec_row = W.QHBoxLayout()
        sec_row.setContentsMargins(0, 0, 0, 0)
        sec_row.setSpacing(8)
        self.cancel_btn = button("取消预约", self.cancel, "danger")
        self.cancel_btn.setMinimumHeight(32)
        sec_row.addWidget(self.cancel_btn, 1)
        self.reacquire_btn = button("重新获取", self.reacquire)
        self.reacquire_btn.setMinimumHeight(32)
        self.reacquire_btn.setToolTip("重新下载并核验失效素材；旧原片与失效回执保留")
        self.reacquire_btn.setVisible(False)
        sec_row.addWidget(self.reacquire_btn, 1)
        self.files = button("查看录制素材", self.outputs)
        self.files.setMinimumHeight(32)
        sec_row.addWidget(self.files, 1)
        act_lay.addLayout(sec_row)
        column.addWidget(act_bar)

        splitter.setSizes([860, 380])
        splitter.setStretchFactor(0, 1)

        # --- Status Bar (28px) ---
        outer.addSpacing(8)
        outer.addWidget(Divider())
        statusbar = W.QFrame()
        statusbar.setObjectName("statusbar")
        statusbar.setFixedHeight(28)
        bottom = W.QHBoxLayout(statusbar)
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(10)
        self.recover_btn = button("恢复计划文件…", self.recover_plan, "danger")
        self.recover_btn.setVisible(False)
        self.status = label(
            "离线预览 · 使用示例数据" if offline else "正在启动…", "muted", False
        )
        self.health = label("", "mono")
        bottom.addWidget(self.recover_btn)
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.health)
        outer.addWidget(statusbar)

        self._refresh_icons()
        theme.on_system_change(self._on_system_theme_changed)

        G.QShortcut(G.QKeySequence.Find, self, activated=self.search.setFocus)
        G.QShortcut(G.QKeySequence.Refresh, self, activated=self.reload)
        self.timer = C.QTimer(self)
        self.timer.timeout.connect(self.pulse)
        if not offline:
            self.install_tray()
            self.reload()
            self.timer.start(1000)
        self.render()

    def switch(self, index: int) -> None:
        self.mode = index
        self.tabs[index].setChecked(True)
        self.key = ""
        self.only.setChecked(False)
        self.search.clear()
        self.render()

    def _on_empty_action(self) -> None:
        if self.search.text().strip() or self.only.isChecked():
            self.search.clear()
            self.only.setChecked(False)
            self.render()
            return
        if self.mode == 0:
            self.reload()
        elif self.mode == 1:
            self.switch(0)

    def _apply_ui_theme(self, pref: str | None = None) -> None:
        target = pref or getattr(self.p, "ui_theme", "system")
        theme.apply_theme(W.QApplication.instance(), target)
        icons.clear_cache()
        self.setWindowIcon(mark())
        self._logo_lbl.setPixmap(self.windowIcon().pixmap(28, 28))
        self._refresh_icons()
        self.table.viewport().update()
        self.state.update()

    def _on_system_theme_changed(self, _mode: str) -> None:
        if getattr(self.p, "ui_theme", "system") == "system":
            self._apply_ui_theme("system")

    def _cycle_theme(self) -> None:
        nxt = "dark" if theme.current_mode() == "light" else "light"
        if not self.offline and not getattr(self.p, "recovery_needed", False):
            try:
                self.p.update_settings(
                    self.p.stay,
                    list(self.p.follows),
                    ui_theme=nxt,
                )
            except (OSError, ValueError):
                pass
        else:
            self.p.ui_theme = nxt
        self._apply_ui_theme(nxt)

    def _refresh_icons(self) -> None:
        for idx, b in enumerate(self.tabs):
            reg, filled = self._tab_icons[idx]
            active = idx == self.mode
            b.setIcon(
                icons.icon(
                    filled if active else reg,
                    16,
                    color="text-primary" if active else "text-secondary",
                )
            )
        self._search_action.setIcon(icons.icon("search", 16, color="text-tertiary"))
        self.doctor_btn.setIcon(icons.icon("wrench", 16, color="text-secondary"))
        self.settings_btn.setIcon(icons.icon("settings", 16, color="text-secondary"))
        self.theme_btn.setIcon(icons.icon("dark_theme", 16, color="text-secondary"))
        self.follow_btn.setIcon(icons.icon("person", 16, color="text-secondary"))
        self.read.setIcon(icons.icon("checkmark_circle", 16, color="text-secondary"))
        self.refresh.setIcon(icons.icon("arrow_clockwise", 16, color="text-secondary"))
        self.add_ep_btn.setIcon(icons.icon("add", 16, color="text-secondary"))
        self.files.setIcon(icons.icon("folder_open", 16, color="text-secondary"))
        self.reacquire_btn.setIcon(icons.icon("arrow_clockwise", 16, color="text-secondary"))
        self._update_auth_button(self._auth_needs_attention)
        self.monitor_bar.refresh_icons()
        self.empty.refresh_icons()

    def _disk_free_text(self) -> str:
        if self.offline and self.runtime is None:
            return "—"
        root = self._ledger_root()
        if root is None:
            return "—"
        now_m = time.monotonic()
        cached_ts, cached_root, cached_txt = self._disk_free_cache
        if cached_root == root and (now_m - cached_ts) < 30.0:
            return cached_txt
        try:
            info = inspect_storage(root)
            free_b = info.get("free_bytes")
            txt = f"{free_b / (1024**3):.1f} GB" if free_b is not None else "—"
        except Exception:
            txt = "—"
        self._disk_free_cache = (now_m, root, txt)
        return txt

    def _update_monitor_bar(self) -> None:
        show = self.mode != 3
        self.monitor_bar.setVisible(show)
        self._monitor_divider.setVisible(show)
        if not show:
            return
        p = self.p
        active = sum(t.phase in ACTIVE for t in p.tasks.values())
        pending_eps: set[str] = set()
        error_eps: set[str] = set()
        for tk, t in p.tasks.items():
            eid = task_episode_id(tk)
            ledger = self._task_ledger(t)
            if t.phase == "done" and ledger and ledger.get("kind") != "verified":
                pending_eps.add(eid)
            if t.phase == "failed" or (ledger and ledger.get("kind") == "lost"):
                error_eps.add(eid)
        self.monitor_bar.update_metrics(
            active=active,
            pending=len(pending_eps),
            errors=len(error_eps),
            disk_text=self._disk_free_text(),
        )

    def _on_monitor_card_clicked(self, key: str) -> None:
        if key == "active":
            self.switch(1)
        elif key in ("pending", "error"):
            self.switch(2)
        elif key == "disk" and not self.offline:
            self.storage_dialog()

    def _update_tab_badges(self) -> None:
        p = self.p
        pending_eps = {
            task_episode_id(tk)
            for tk, t in p.tasks.items()
            if t.phase in PENDING
        }
        check_eps = {
            task_episode_id(tk)
            for tk, t in p.tasks.items()
            if t.phase == "done" and (self._task_ledger(t) or {}).get("kind") != "verified"
        }
        unread = sum(not x["read"] for x in p.notices)
        counts = [0, len(pending_eps), len(check_eps), unread]
        for idx, (title, cnt) in enumerate(zip(self._tab_titles, counts, strict=True)):
            self.tabs[idx].setText(f"{title}  {cnt}" if cnt else title)
            reg, filled = self._tab_icons[idx]
            active = idx == self.mode
            self.tabs[idx].setIcon(
                icons.icon(
                    filled if active else reg,
                    16,
                    color="text-primary" if active else "text-secondary",
                )
            )

    def _rebuild_task_cards(self, tasks: list[tuple[str, object]]) -> None:
        while self._task_cards_lay.count():
            item = self._task_cards_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        if not tasks:
            self._task_cards_wrap.setVisible(False)
            return
        for tk, t in tasks:
            phase = t.phase
            ledger = self._task_ledger(t)
            st = STATUS.get(phase, "")
            if phase == "done" and ledger and ledger.get("label"):
                st = ledger["label"]
            detail = self._format_task_report(tk, t, include_prefix=False)
            alert = ""
            if phase in ACTIVE and self.runtime:
                alert = getattr(self.runtime, "live_alerts", {}).get(tk, "")
            card = TaskCard(camera_label(tk, t), st, detail=detail, alert=alert)
            self._task_cards_lay.addWidget(card)
        self._task_cards_wrap.setVisible(True)

    @staticmethod
    def _valid_run_id(value: object) -> bool:
        return bool(re.fullmatch(r"[0-9a-f]{32}", str(value or "")))

    @classmethod
    def _file_run_id(cls, path: Path) -> str | None:
        if (
            path.parent.name == "verified"
            and path.suffix.lower() == ".ts"
            and cls._valid_run_id(path.stem)
        ):
            return path.stem
        parts = path.parts
        for index, part in enumerate(parts[:-1]):
            if part == "runs" and cls._valid_run_id(parts[index + 1]):
                return parts[index + 1]
        return None

    def _ledger_root(self) -> Path | None:
        runtime = self.runtime
        if runtime is None:
            return None
        cfg = getattr(runtime, "cfg", None)
        if isinstance(cfg, dict):
            paths = cfg.get("paths")
            if isinstance(paths, dict) and paths.get("media_root"):
                try:
                    return cli._media_root(cfg).resolve()
                except (KeyError, TypeError, ValueError, OSError):
                    pass
        meter = getattr(runtime, "meter", None)
        root = getattr(meter, "root", None)
        if isinstance(root, (str, Path)):
            return Path(root).resolve()
        return None

    @staticmethod
    def _ledger_signature_of(snapshot: dict) -> tuple:
        return (
            snapshot.get("status"),
            snapshot.get("error"),
            tuple(
                sorted(
                    (
                        rid,
                        row.get("state"),
                        row.get("changed"),
                        tuple(row.get("reasons") or ()),
                        row.get("reused_run"),
                    )
                    for rid, row in (snapshot.get("runs") or {}).items()
                )
            ),
        )

    @staticmethod
    def _ledger_file_stat(root: Path | None) -> tuple:
        if root is None:
            return (None,)
        db = root / ".natslive" / "recorder.sqlite"
        wal = root / ".natslive" / "recorder.sqlite-wal"
        parts: list = [str(root)]
        for p in (db, wal):
            try:
                st = p.stat()
                parts.append((True, st.st_mtime_ns, st.st_size))
            except OSError:
                parts.append((False, 0, 0))
        return tuple(parts)

    def _refresh_ledger(self, *, force: bool = False) -> bool:
        root = self._ledger_root()
        stat_key = self._ledger_file_stat(root)
        now_m = time.monotonic()
        if (
            not force
            and self._ledger_stat_key == stat_key
            and (now_m - self._ledger_last_read) < 30.0
        ):
            return False
        if root is None:
            snapshot = {
                "status": "unavailable",
                "runs": {},
                "error": "LedgerPathUnavailable",
            }
        else:
            snapshot = read_ledger(root)
        self._ledger_stat_key = stat_key
        self._ledger_last_read = now_m
        signature = self._ledger_signature_of(snapshot)
        changed = signature != self._ledger_signature
        self._ledger_snapshot = snapshot
        self._ledger_signature = signature
        return changed

    def reconcile_ledger(self, parent=None, on_done=None) -> None:
        if self.offline and self.runtime is None:
            return
        if getattr(self.p, "recovery_needed", False):
            W.QMessageBox.warning(
                parent or self,
                "需先恢复计划文件",
                "预约计划文件处于损坏待恢复状态，请先点击主窗口「恢复计划文件…」完成备份与重建后再执行账本对账。",
            )
            return
        if self._reconciling:
            return
        media_root = self._ledger_root()
        if media_root is None and not self.offline:
            try:
                cfg = self._load_p1_config()
                if isinstance(cfg, dict):
                    media_root = cli._media_root(cfg)
            except (KeyError, TypeError, ValueError, OSError, RuntimeError):
                media_root = None
        if media_root is None:
            W.QMessageBox.warning(
                parent or self,
                "账本对账不可用",
                "无法确定媒体根目录，请先检查配置或正式启动后再执行账本对账。",
            )
            return
        media_root = Path(media_root).resolve()
        owner = parent or self
        owner_alive = [True]
        if parent is not None:
            if hasattr(parent, "finished"):
                parent.finished.connect(lambda *_a: owner_alive.__setitem__(0, False))
            if hasattr(parent, "destroyed"):
                parent.destroyed.connect(lambda *_a: owner_alive.__setitem__(0, False))
        result_queue: queue.Queue = queue.Queue()
        self._reconciling = True
        self.status.setText("正在执行账本对账与恢复…")
        try:
            W.QApplication.setOverrideCursor(C.Qt.WaitCursor)
        except Exception:
            pass

        def work() -> None:
            try:
                result = Ledger(media_root).reconcile(full=True)
            except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as exc:
                result_queue.put(("error", f"{type(exc).__name__}: {exc}"))
            except Exception as exc:
                result_queue.put(("error", f"{type(exc).__name__}: {exc}"))
            else:
                result_queue.put(("ok", result))

        try:
            threading.Thread(target=work, name="desktop-reconcile", daemon=True).start()
        except Exception as exc:
            try:
                W.QApplication.restoreOverrideCursor()
            except Exception:
                pass
            self._reconciling = False
            self.status.setText("无法启动账本对账线程。")
            msg_parent = owner if (parent is None or owner_alive[0]) else self
            if not self._closed:
                W.QMessageBox.warning(
                    msg_parent,
                    "账本对账失败",
                    f"无法启动后台对账线程：{type(exc).__name__}: {exc}",
                )
            return
        timer = C.QTimer(self)
        timer.setInterval(50)
        self._reconcile_timer = timer

        def finish() -> None:
            timer.stop()
            timer.deleteLater()
            if self._reconcile_timer is timer:
                self._reconcile_timer = None
            if self._reconciling:
                try:
                    W.QApplication.restoreOverrideCursor()
                except Exception:
                    pass
                self._reconciling = False

        def poll() -> None:
            try:
                kind, payload = result_queue.get_nowait()
            except queue.Empty:
                return
            finish()
            if self._closed:
                return
            msg_parent = owner if (parent is None or owner_alive[0]) else self
            if kind == "error" or not isinstance(payload, dict):
                self.status.setText("账本对账失败。")
                W.QMessageBox.warning(
                    msg_parent,
                    "账本对账失败",
                    f"执行账本对账时出错，部分检查可能未完成，已核验成片文件未被删除。\n{payload}",
                )
                return
            try:
                if any(t.pending_check_run for t in self.p.tasks.values()):
                    self.p.reconcile_recovered(media_root, include_review=True)
                self._refresh_ledger(force=True)
                self.render()
                if on_done is not None and (parent is None or owner_alive[0]):
                    on_done()
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
                self.status.setText("账本对账已完成，但界面刷新出错。")
                W.QMessageBox.warning(
                    msg_parent,
                    "账本对账后刷新失败",
                    f"对账已完成，但刷新界面或任务状态时出错：{type(exc).__name__}: {exc}",
                )
                return
            states = payload.get("states") if isinstance(payload.get("states"), dict) else {}
            busy = payload.get("busy") if isinstance(payload.get("busy"), list) else []
            faults = payload.get("faults") if isinstance(payload.get("faults"), list) else []
            state_text = "、".join(f"{k}={v}" for k, v in states.items()) or "无"
            lines = [
                f"媒体目录：{media_root}",
                f"各状态计数：{state_text}",
                f"活跃忙任务数：{len(busy)}",
                f"异常故障数：{len(faults)}",
            ]
            for fault in faults[:8]:
                if isinstance(fault, dict):
                    lines.append(f"· 故障：{fault.get('target', '')}（{fault.get('error', '')}）")
            self.status.setText("账本对账与恢复完成。")
            W.QMessageBox.information(msg_parent, "账本对账完成", "\n".join(lines))

        timer.timeout.connect(poll)
        timer.start()

    def add_episode_dialog(self, parent=None) -> None:
        if self.offline and self.runtime is None:
            return
        if getattr(self.p, "recovery_needed", False):
            W.QMessageBox.warning(
                parent or self,
                "需先恢复计划文件",
                "预约计划文件处于损坏待恢复状态，请先点击主窗口「恢复计划文件…」完成备份与重建后再添加场次。",
            )
            return
        client = getattr(self.runtime, "client", None) if self.runtime is not None else None
        dlg = W.QDialog(parent or self)
        lay, footer = build_dialog_chrome(dlg, "按场次号添加", min_width=540)
        lay.addWidget(
            label(
                "输入纯数字场次号、官方节目链接（https://natslive.jp/episodes/…）或 Base64 GID。",
                "muted",
                True,
            )
        )
        ref_row = W.QHBoxLayout()
        ref_row.setSpacing(8)
        ref_edit = W.QLineEdit()
        ref_edit.setPlaceholderText("例如 18304 或 https://natslive.jp/episodes/18304")
        ref_row.addWidget(ref_edit, 1)
        query_btn = button("查询场次", lambda: start_lookup(False))
        query_btn.setIcon(icons.icon("search", 15, color="text-secondary"))
        ref_row.addWidget(query_btn)
        lay.addLayout(ref_row)
        info_card = W.QFrame()
        info_card.setObjectName("card")
        ic_lay = W.QVBoxLayout(info_card)
        ic_lay.setContentsMargins(12, 10, 12, 10)
        info_lbl = label("尚未查询场次", "muted", True)
        ic_lay.addWidget(info_lbl)
        lay.addWidget(info_card)
        form = W.QFormLayout()
        form.setContentsMargins(0, 4, 0, 0)
        form.setSpacing(10)
        cam_box = W.QComboBox()
        cam_box.addItems(["仅主机位", "主 + 副双机位并发", "仅副机位"])
        form.addRow(label("录制机位", "muted"), cam_box)
        mode_box = W.QComboBox()
        mode_box.addItems([
            "自动判断（未播/在播预约直播，已结束补回放）",
            "直接补录回放",
            "预约直播",
        ])
        form.addRow(label("录制模式", "muted"), mode_box)
        lay.addLayout(form)
        lay.addStretch()
        add_btn = W.QPushButton("添加到队列")
        add_btn.setObjectName("primary")
        add_btn.setCursor(C.Qt.PointingHandCursor)
        state = {"ref": None, "result": None, "pending_add": False, "busy": False, "closed": False}
        lookup_queue: queue.Queue = queue.Queue()
        timer = C.QTimer(dlg)
        timer.setInterval(50)
        dlg.finished.connect(lambda *_a: (state.__setitem__("closed", True), timer.stop()))
        cam_values = ("main", "both", "secondary")
        mode_values = ("auto", "vod", "live")

        def apply_result(result: dict) -> None:
            ep = result["episode"]
            live_cams = "、".join(result.get("live_cameras") or ()) or "无"
            archive_cams = "、".join(result.get("archive_cameras") or ()) or "无"
            live_txt = f"可直播录制（机位：{live_cams}）" if result.get("has_live") else "当前不在播"
            archive_txt = (
                f"可补录回放（机位：{archive_cams}）" if result.get("has_archive") else "暂无可用回放"
            )
            info_lbl.setText(
                f"场次 {ep.eid}：{ep.title}\n直播：{live_txt}    回放：{archive_txt}"
            )
            state["result"] = result

        def perform_add(result: dict) -> None:
            ep = result["episode"]
            try:
                touched = self.p.add_manual_episode(
                    ep,
                    mode=mode_values[mode_box.currentIndex()],
                    cameras=cam_values[cam_box.currentIndex()],
                )
            except (OSError, ValueError) as exc:
                W.QMessageBox.warning(
                    dlg,
                    "添加失败",
                    f"无法添加场次到队列：{exc}",
                )
                return
            if self.runtime is not None:
                self.runtime.next_fetch = 0
                sids = getattr(self.runtime, "source_ids", None)
                if isinstance(sids, list) and ep.eid not in sids:
                    sids.append(ep.eid)
                ninfo = getattr(self.runtime, "next_info", None)
                if isinstance(ninfo, dict):
                    ninfo.pop(ep.eid, None)
            dlg.accept()
            ep_tasks = self.p.episode_tasks(ep.eid)
            target_tab = 1 if any(t.phase in PENDING for _, t in ep_tasks) else 2
            self.switch(target_tab)
            for idx, (k, _values, _note) in enumerate(self.rows):
                if k == ep.eid:
                    self.table.setCurrentCell(idx, 1)
                    self.select(idx)
                    break
            if touched:
                self.status.setText(f"已添加场次 {ep.eid} 到队列。")
            else:
                self.status.setText(
                    f"场次 {ep.eid} 所选机位已在录制中、已完成或待核对，未重复添加。"
                )

        def set_busy(busy: bool) -> None:
            state["busy"] = busy
            query_btn.setEnabled(not busy)
            add_btn.setEnabled(not busy)
            ref_edit.setEnabled(not busy)
            if busy:
                timer.start()
            elif timer.isActive():
                timer.stop()

        def start_lookup(pending_add: bool) -> None:
            if state["busy"] or state["closed"]:
                return
            raw = ref_edit.text()
            if client is None:
                W.QMessageBox.warning(dlg, "无法查询", "当前未连接节目源，无法查询场次。")
                return
            state["pending_add"] = pending_add
            if not pending_add:
                state["ref"] = None
                state["result"] = None
            info_lbl.setText("正在查询场次…")
            set_busy(True)

            def work() -> None:
                try:
                    res = lookup_episode(client, raw)
                except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError) as exc:
                    lookup_queue.put(("error", f"{exc}"))
                except Exception as exc:
                    lookup_queue.put(("error", f"{type(exc).__name__}: {exc}"))
                else:
                    lookup_queue.put(("ok", (raw, res)))

            try:
                threading.Thread(target=work, name="desktop-episode-lookup", daemon=True).start()
            except Exception as exc:
                set_busy(False)
                state["pending_add"] = False
                info_lbl.setText("查询失败")
                W.QMessageBox.warning(
                    dlg,
                    "查询失败",
                    f"无法启动后台查询线程：{type(exc).__name__}: {exc}",
                )
                return

        def poll_lookup() -> None:
            if state["closed"]:
                timer.stop()
                return
            try:
                kind, payload = lookup_queue.get_nowait()
            except queue.Empty:
                return
            set_busy(False)
            pending_add = state["pending_add"]
            state["pending_add"] = False
            if kind != "ok":
                info_lbl.setText("查询失败")
                W.QMessageBox.warning(dlg, "查询失败", f"无法查询该场次：{payload}")
                return
            raw, result = payload
            state["ref"] = raw
            apply_result(result)
            if pending_add:
                perform_add(result)

        timer.timeout.connect(poll_lookup)

        def on_add() -> None:
            if state["busy"]:
                return
            raw = ref_edit.text()
            if state["result"] is not None and state["ref"] == raw:
                perform_add(state["result"])
            else:
                start_lookup(True)

        add_btn.clicked.connect(on_add)
        footer.addStretch()
        footer.addWidget(button("关闭", dlg.reject))
        footer.addWidget(add_btn)
        dlg.exec()

    def _task_run_ids(self, t) -> list[str]:
        ids: list[str] = []

        def add(value: object) -> None:
            text = str(value or "")
            if self._valid_run_id(text) and text not in ids:
                ids.append(text)

        for rid in t.runs:
            add(rid)
        for raw in t.files:
            inferred = self._file_run_id(Path(raw))
            if inferred:
                add(inferred)
        return ids

    def _current_ledger_ids(self, t, snapshot: dict) -> list[str]:
        rows = snapshot.get("runs") or {}
        run_candidates = [
            str(rid) for rid in t.runs if self._valid_run_id(rid)
        ]
        file_candidates: list[str] = []
        for raw in t.files:
            inferred = self._file_run_id(Path(raw))
            if inferred and inferred not in file_candidates:
                file_candidates.append(inferred)
        primary = next(
            (rid for rid in reversed(run_candidates) if rid in rows), None
        )
        if primary is None:
            primary = next(
                (rid for rid in reversed(file_candidates) if rid in rows), None
            )
        if primary is None:
            if not run_candidates and not file_candidates:
                return []
            primary = (run_candidates or file_candidates)[-1]
        current = [primary]
        row = rows.get(primary)
        if row:
            reused = row.get("reused_run") or (row.get("report") or {}).get(
                "reused_run"
            )
            if self._valid_run_id(reused) and reused not in current:
                current.append(reused)
        return current

    def _task_ledger(self, t) -> dict | None:
        snapshot = self._ledger_snapshot
        status = snapshot.get("status")
        ids = self._task_run_ids(t)
        if status != "ok":
            if t.phase == "done" or ids:
                unreadable = status == "unreadable"
                return {
                    "kind": "pending",
                    "label": (
                        "待核对（账本不可读）"
                        if unreadable
                        else "待核对（账本不可用）"
                    ),
                    "detail": (
                        "权威账本不可读，暂不能确认归档有效；未修改账本。"
                        if unreadable
                        else "权威账本不可用，暂不能确认归档有效；未修改账本。"
                    ),
                    "can_reacquire": False,
                    "ids": ids,
                }
            return None
        rows = snapshot.get("runs") or {}
        if not ids:
            if t.phase == "done" or t.files:
                return {
                    "kind": "pending",
                    "label": "待核对（账本无记录）",
                    "detail": "权威账本中没有对应运行记录，暂不能确认归档有效。",
                    "can_reacquire": t.phase == "done",
                    "ids": [],
                }
            return None
        current = self._current_ledger_ids(t, snapshot)
        present = [rows[rid] for rid in current if rid in rows]
        lost = [row for row in present if row.get("state") == "LOST"]
        if lost:
            reasons: list[str] = []
            for row in lost:
                for reason in row.get("reasons") or ():
                    if reason not in reasons:
                        reasons.append(reason)
            if "REUSED_ARCHIVE_LOST" in reasons:
                why = "复用回执已失效"
            elif "PUBLISHED_FILE_MISSING_OR_CHANGED" in reasons:
                why = "归档文件缺失或已被改动"
            else:
                why = "运行已被标记为失效"
            return {
                "kind": "lost",
                "label": "已失效 · 待核对",
                "detail": (
                    f"权威账本显示{why}，不再作为有效归档；"
                    "原片与失效回执仍保留，可重新获取。"
                ),
                "can_reacquire": t.phase == "done",
                "ids": ids,
            }
        if any(rid not in rows for rid in current):
            return {
                "kind": "pending",
                "label": "待核对（账本无记录）",
                "detail": "权威账本缺少对应运行记录，暂不能确认归档有效。",
                "can_reacquire": t.phase == "done",
                "ids": ids,
            }
        selected = present
        for row in selected:
            state = row.get("state")
            if state == "VERIFIED":
                continue
            if state == "ALREADY_COMPLETE":
                reused = row.get("reused_run") or (row.get("report") or {}).get(
                    "reused_run"
                )
                origin = rows.get(reused)
                if origin and origin.get("state") == "VERIFIED":
                    continue
                return {
                    "kind": "pending",
                    "label": "待核对",
                    "detail": "复用来源尚未通过权威账本核验，暂不能确认归档有效。",
                    "can_reacquire": t.phase == "done",
                    "ids": ids,
                }
            reasons_map = {
                "RUNNING": "录制仍在进行",
                "PUBLISHING": "归档仍在发布中",
                "PARTIAL": "录制片段不完整",
                "UNKNOWN": "核验证据不足",
                "INTERRUPTED": "录制被中断",
                "FATAL": "录制未生成可用文件",
            }
            why = reasons_map.get(state, "状态未知")
            return {
                "kind": "pending",
                "label": "待核对",
                "detail": f"权威账本状态：{why}，暂不能确认有效归档。",
                "can_reacquire": t.phase == "done",
                "ids": ids,
            }
        return {
            "kind": "verified",
            "label": None,
            "detail": "",
            "can_reacquire": False,
            "ids": ids,
        }

    def _ledger_row_state(self, rid: str | None) -> str:
        snapshot = self._ledger_snapshot
        if snapshot.get("status") != "ok":
            return str(snapshot.get("status") or "unavailable")
        rows = snapshot.get("runs") or {}
        row = rows.get(rid) if rid else None
        if not row:
            return "missing"
        state = row.get("state")
        if state == "LOST":
            return "lost"
        if state == "VERIFIED":
            return "verified"
        if state == "ALREADY_COMPLETE":
            reused = row.get("reused_run") or (row.get("report") or {}).get(
                "reused_run"
            )
            origin = rows.get(reused)
            if origin and origin.get("state") == "VERIFIED":
                return "verified"
            if origin and origin.get("state") == "LOST":
                return "lost"
        return "pending"

    @staticmethod
    def _multi_camera(cams: tuple[str, ...]) -> bool:
        return len(set(cams)) >= 2

    def _record_draft(self, field: str, value: object) -> None:
        if not self._syncing_controls and self.key:
            self._inspector_drafts.setdefault(self.key, {})[field] = value

    def _on_quality_box_changed(self, _idx: int) -> None:
        self._record_draft("quality", self.quality_box.currentData())
        self._refresh_advanced_toggle_text()

    def _on_runtime_box_changed(self, _idx: int) -> None:
        self._record_draft("runtime", self.runtime_box.currentData())
        self._refresh_advanced_toggle_text()

    def _on_advanced_toggled(self, checked: bool) -> None:
        self.advanced_panel.setVisible(checked)
        self._refresh_advanced_toggle_text()

    def _refresh_advanced_toggle_text(self) -> None:
        custom = (
            self.quality_box.currentData() is not None
            or self.runtime_box.currentData() is not None
        )
        scope = "已自定义" if custom else "画质 / 时长"
        arrow = "▾" if self.advanced_toggle.isChecked() else "▸"
        self.advanced_toggle.setText(f"高级选项（{scope}） {arrow}")

    def _episode_display_state(self, eid: str, suspect: bool) -> str:
        tasks = self.p.episode_tasks(eid)
        if not tasks:
            if eid in self.p.air:
                ep = self.p.episodes.get(eid)
                cams = tuple(getattr(ep, "cameras", ()) or ()) if ep else ()
                return "直播中·双机位" if self._multi_camera(cams) else "直播中"
            return "疑似出演" if suspect else "待开播"
        active_tasks = [(tk, t) for tk, t in tasks if t.phase != "cancelled"]
        pool = active_tasks or tasks
        if len(pool) == 1:
            tk, t = pool[0]
            state = STATUS.get(t.phase, "")
            ledger = self._task_ledger(t)
            if t.phase == "done" and ledger and ledger.get("label"):
                state = ledger["label"]
            if task_camera(tk, t) != "main":
                return f"副机位·{state}"
            return state
        phases = [t.phase for _, t in pool]
        active_n = sum(ph in ACTIVE for ph in phases)
        if active_n == len(pool):
            return "录制中·双机位"
        if active_n:
            return f"录制中({active_n}/{len(pool)})"
        if all(ph == "wait" for ph in phases):
            return "已预约·双机位"
        ledgers = [self._task_ledger(t) for _, t in pool]
        if all(ph == "done" for ph in phases):
            if any(ld and ld.get("kind") == "lost" for ld in ledgers):
                return "已失效·双机位"
            if any(ld and ld.get("kind") != "verified" for ld in ledgers):
                return "待核对·双机位"
            return "已核验·双机位"
        if any(ph == "backup" for ph in phases):
            return "等待回放·双机位"
        if any(ph == "done" for ph in phases) and any(ph in ("failed", "review", "cancelled") for ph in phases):
            return "部分完成·双机位"
        if any(ph == "review" for ph in phases):
            return "待确认·双机位"
        if any(ph == "failed" for ph in phases):
            return "未完成·双机位"
        if any(ph == "wait" for ph in phases):
            return "已预约·双机位"
        return "已取消·双机位"

    def _format_task_report(self, tk: str, t, *, include_prefix: bool) -> str:
        phase = t.phase
        ledger = self._task_ledger(t)
        msg = t.detail
        if phase == "done" and ledger and ledger.get("kind") != "verified":
            msg = ledger.get("detail") or ""
        elif phase == "done" and ledger and ledger.get("detail"):
            msg = (msg + " · " if msg else "") + ledger["detail"]
        if phase in ACTIVE and self.runtime and tk in self.runtime.folders:
            try:
                if phase == "vod":
                    total = sum(
                        f.stat().st_size
                        for f in self.runtime.folders[tk].glob("a*/**/*.ts")
                        if f.is_file()
                    )
                    msg += f" · 回放下载中（暂存 {total / 1048576:.1f} MB，合并前不含最终成片）"
                else:
                    total = sum(
                        f.stat().st_size
                        for f in self.runtime.folders[tk].glob("a*/capture.ts")
                    )
                    msg += f" · 已写入 {total / 1048576:.1f} MB"
            except OSError:
                msg += " · 等待写入"
            alert = getattr(self.runtime, "live_alerts", {}).get(tk, "")
            if alert:
                msg += f" · 告警：{alert}"
        if phase == "backup" and t.after:
            msg += " · 下次尝试 " + local(t.after)
        if not include_prefix:
            return msg
        st = STATUS.get(phase, "")
        if phase == "done" and ledger and ledger.get("label"):
            st = ledger["label"]
        head = f"【{camera_label(tk, t)} · {st}】"
        return f"{head} {msg}" if msg else head

    def render(self, *_) -> None:
        p = self.p
        self._refresh_ledger()
        self.recover_btn.setVisible(bool(getattr(p, "recovery_needed", False)))
        q = self.search.text().strip()
        n = sum(not x["read"] for x in p.notices)
        self._update_tab_badges()
        self._update_monitor_bar()
        self.read.setVisible(self.mode == 3)
        self.read.setEnabled(bool(n))
        self.only.setVisible(self.mode == 0)
        self.follow_btn.setVisible(self.mode != 3)
        self.search.setVisible(self.mode != 3)
        self.follow_btn.setText("取消关注" if q and self.following() else "关注出演者")
        self.follow_btn.setEnabled(bool(q))
        rows = []
        now = int(time.time())
        self.table.setHorizontalHeaderLabels(
            ["提醒状态", "内容", "操作"]
            if self.mode == 3
            else ["本地开播时间", "出演者 / 节目", "状态"]
        )
        if self.mode == 3:
            for note in p.notices:
                rows.append(
                    (
                        note["eid"],
                        (
                            "已读" if note["read"] else "未读",
                            note["title"] + "\n" + note["body"].split("\n")[0],
                            "查看详情",
                        ),
                        note,
                    )
                )
        else:
            for e in sorted(
                p.episodes.values(), key=lambda x: x.start, reverse=self.mode == 2
            ):
                k = e.eid
                tasks = p.episode_tasks(k)
                if (
                    self.mode == 0
                    and not self.offline
                    and e.end < now
                    and k not in p.air | p.upcoming
                ):
                    continue
                if self.mode == 1 and not any(t.phase in PENDING for _, t in tasks):
                    continue
                if self.mode == 2 and (not tasks or all(t.phase == "wait" for _, t in tasks)):
                    continue
                if q and not match(e, q):
                    continue
                hits = [match(e, name) for name in p.follows]
                suspect = ("mention" in hits and "cast" not in hits) or (
                    q and match(e, q) == "mention"
                )
                if self.only.isChecked() and not any(hits):
                    continue
                state = self._episode_display_state(k, suspect)
                rows.append(
                    (
                        k,
                        (
                            local(e.start),
                            (e.cast or "出演名单待更新")
                            + "\n"
                            + (" · ".join(filter(None, [e.series, e.title]))),
                            state,
                        ),
                        None,
                    )
                )
        old = self.key
        selected = self.table.currentRow()
        previous_note = (
            self.rows[selected][2] if 0 <= selected < len(self.rows) else None
        )
        self.rows = rows
        t = self.table
        t.blockSignals(True)
        t.setRowCount(len(rows))
        target = 0
        for i, (k, values, note) in enumerate(rows):
            if (old == k and self.mode != 3) or (
                previous_note and note and previous_note["id"] == note["id"]
            ):
                target = i
            ep_obj = p.episodes.get(k) if self.mode != 3 else None
            is_imp = bool(
                self.mode != 3 and any(tk_obj.important for _, tk_obj in p.episode_tasks(k))
            )
            jst_sub = ""
            if ep_obj is not None:
                jst_dt = datetime.fromtimestamp(ep_obj.start, timezone(timedelta(hours=9)))
                jst_sub = "JST " + jst_dt.strftime("%m/%d %H:%M")
            for col, value in enumerate(values):
                item = W.QTableWidgetItem(value)
                if col == 0 and jst_sub:
                    item.setData(C.Qt.UserRole + 2, jst_sub)
                if col == 1 and is_imp:
                    item.setData(C.Qt.UserRole + 1, True)
                t.setItem(i, col, item)
        t.setVisible(bool(rows))
        self.empty.setVisible(not rows)
        if q or self.only.isChecked():
            self.empty.configure(
                "search",
                "没有匹配的节目",
                "换个名字，或清除筛选条件",
                "清除筛选",
            )
        else:
            empty_specs = [
                ("calendar_search", "暂无节目", "点右上角刷新获取最新节目表", "刷新节目表", not self.offline),
                ("calendar_add", "还没有预约", "到节目表选择场次后预约录制", "去节目表", True),
                ("film", "录制开始后这里会保留结果", "已核验的成片会出现在这里", "", False),
                ("bell", "关注出演者后新场次会出现在这里", "", "", False),
            ]
            ic_name, e_title, e_desc, e_act, e_en = empty_specs[self.mode]
            self.empty.configure(ic_name, e_title, e_desc, e_act, e_en)
        if rows:
            t.setCurrentCell(target, 1)
        t.blockSignals(False)
        self.select(target if rows else -1)
        self.summary.setText(
            f"{len(rows)} 条    ·    已关注 {len(p.follows)} 人    ·    {sum(x.phase in ACTIVE for x in p.tasks.values())} 路录制中"
        )
        self.notify()

    def _sync_inspector_controls(self, k: str, *, preserve_draft: bool = True) -> None:
        tasks = self.p.episode_tasks(k)
        non_cancelled = [(tk, t) for tk, t in tasks if t.phase != "cancelled"]
        ref_pool = non_cancelled or tasks
        ref_tk, ref_task = next(
            ((tk, t) for tk, t in ref_pool if task_camera(tk, t) == "main"),
            ref_pool[0] if ref_pool else ("", None),
        )
        draft = self._inspector_drafts.get(k, {}) if preserve_draft else {}
        cam_modes = ("main", "both", "secondary")
        important_val = (
            draft["important"]
            if "important" in draft
            else bool(ref_task and ref_task.important)
        )
        replay_val = draft.get(
            "replay", ref_task.replay if ref_task else "unknown"
        )
        mode_val = draft.get("camera", self.p.episode_camera_mode(k))
        saved_q = getattr(ref_task, "quality", None) if ref_task else None
        saved_rt = _valid_runtime_s(
            getattr(ref_task, "max_runtime_s", None) if ref_task else None
        )
        q_val = draft["quality"] if "quality" in draft else saved_q
        rt_val = draft["runtime"] if "runtime" in draft else saved_rt
        self._syncing_controls = True
        try:
            self.important.setChecked(bool(important_val))
            self.replay.setCurrentIndex(
                ["unknown", "yes", "no"].index(replay_val)
                if replay_val in ("unknown", "yes", "no")
                else 0
            )
            self.camera_box.setCurrentIndex(
                cam_modes.index(mode_val) if mode_val in cam_modes else 0
            )
            _populate_quality_combo(
                self.quality_box,
                q_val,
                include_global=True,
                extra_qualities=(saved_q,),
            )
            _select_combo_data(self.quality_box, q_val)
            custom_rt = _valid_runtime_s(rt_val)
            _fill_runtime_combo(
                self.runtime_box,
                custom=custom_rt,
                extras=(saved_rt,),
                include_none=True,
            )
            _select_combo_data(self.runtime_box, custom_rt)
        finally:
            self._syncing_controls = False
        self._synced_camera_mode = self.p.episode_camera_mode(k)
        self._synced_ref_key = ref_tk
        self._refresh_advanced_toggle_text()

    def select(self, row: int, *_) -> None:
        if row < 0 or row >= len(self.rows):
            self.key = ""
            self._synced_camera_mode = ""
            self._synced_ref_key = ""
            self._inspector_drafts.clear()
            self.inspector.hide()
            self.cameras_banner.setVisible(False)
            self.reacquire_btn.setVisible(False)
            self.watch_btn.setVisible(False)
            return
        k, values, note = self.rows[row]
        changed = self.key != k
        self.key = k
        self.inspector.show()
        self._refresh_ledger()
        e = self.p.episodes.get(k)
        tasks = self.p.episode_tasks(k)
        if not e:
            self._synced_camera_mode = ""
            self._synced_ref_key = ""
            self.inspector.hide()
            self.cameras_banner.setVisible(False)
            self.reacquire_btn.setVisible(False)
            self.watch_btn.setVisible(False)
            return
        non_cancelled = [(tk, t) for tk, t in tasks if t.phase != "cancelled"]
        ref_pool = non_cancelled or tasks
        current_mode = self.p.episode_camera_mode(k)
        current_ref_key = next(
            (tk for tk, t in ref_pool if task_camera(tk, t) == "main"),
            ref_pool[0][0] if ref_pool else "",
        )
        if changed:
            self._sync_inspector_controls(k, preserve_draft=True)
        else:
            if current_mode != self._synced_camera_mode:
                self._inspector_drafts.get(k, {}).pop("camera", None)
            if (
                current_mode != self._synced_camera_mode
                or current_ref_key != self._synced_ref_key
            ):
                self._sync_inspector_controls(k, preserve_draft=True)
        display_state = values[2]
        if len(ref_pool) == 1:
            t0 = ref_pool[0][1]
            ledger0 = self._task_ledger(t0)
            if t0.phase == "done" and ledger0 and ledger0.get("label"):
                display_state = (
                    f"副机位·{ledger0['label']}"
                    if task_camera(ref_pool[0][0], t0) != "main"
                    else ledger0["label"]
                )
        self.state.setText(values[0] if note else display_state)
        self.series_lbl.setText(
            note["title"] if note else (e.series or "NATSLIVE")
        )
        self.title.setText(e.title)
        self.cast.setText(e.cast or "出演者信息尚未同步")
        jst = datetime.fromtimestamp(e.start, timezone(timedelta(hours=9)))
        local_str = local(e.start)
        jst_str = jst.strftime("%m/%d %H:%M")
        self._local_time_lbl.setText(local_str)
        self._jst_time_lbl.setText(jst_str)
        self.when.setText(f"本地  {local_str}    日本  {jst_str}")
        cams = tuple(dict.fromkeys(getattr(e, "cameras", ()) or ()))
        is_live_src = (k in self.p.air) or bool(e.live)
        prefix = "当前直播" if is_live_src else "已查回放"
        if self._multi_camera(cams):
            parts = ["主机位" if c == "main" else f"副机位（{c}）" for c in cams]
            self.cameras_hint.setObjectName("teal")
            self.cameras_hint.style().unpolish(self.cameras_hint)
            self.cameras_hint.style().polish(self.cameras_hint)
            self.cameras_banner.setProperty("accent", "brand")
            self.cameras_banner.style().unpolish(self.cameras_banner)
            self.cameras_banner.style().polish(self.cameras_banner)
            self._cameras_icon.setPixmap(icons.pixmap("info", 16, color="brand"))
            self.cameras_hint.setText(
                f"{prefix}可用机位：{' + '.join(parts)} · 支持双机位并发"
            )
            self.cameras_banner.setVisible(True)
        elif cams == ("main",):
            self.cameras_hint.setObjectName("muted")
            self.cameras_hint.style().unpolish(self.cameras_hint)
            self.cameras_hint.style().polish(self.cameras_hint)
            self.cameras_banner.setProperty("accent", "")
            self.cameras_banner.style().unpolish(self.cameras_banner)
            self.cameras_banner.style().polish(self.cameras_banner)
            self._cameras_icon.setPixmap(icons.pixmap("info", 16, color="st-info"))
            self.cameras_hint.setText(f"{prefix}已检测到机位：仅主机位")
            self.cameras_banner.setVisible(True)
        elif cams:
            self.cameras_hint.setObjectName("muted")
            self.cameras_hint.style().unpolish(self.cameras_hint)
            self.cameras_hint.style().polish(self.cameras_hint)
            self.cameras_banner.setProperty("accent", "")
            self.cameras_banner.style().unpolish(self.cameras_banner)
            self.cameras_banner.style().polish(self.cameras_banner)
            self._cameras_icon.setPixmap(icons.pixmap("info", 16, color="st-info"))
            self.cameras_hint.setText(f"{prefix}已检测到机位：仅副机位（{cams[0]}）")
            self.cameras_banner.setVisible(True)
        else:
            self.cameras_banner.setVisible(False)
        body = note["body"] if note else e.description or "暂无节目简介"
        if self.body.toPlainText() != body:
            self.body.setPlainText(body)
        include_prefix = len(tasks) > 1 or any(task_camera(tk, t) != "main" for tk, t in tasks)
        report_lines = [
            line
            for tk, t in tasks
            if (line := self._format_task_report(tk, t, include_prefix=include_prefix))
        ]
        msg = "\n".join(report_lines)
        self.report.setText(msg)
        self.report.setVisible(False)
        self._rebuild_task_cards(tasks)
        all_editable = not tasks or all(
            t.phase in ("wait", "cancelled") and not t.pending_check_run
            for _, t in tasks
        )
        can_add_camera = (
            not all_editable
            and any(t.phase in ACTIVE for _, t in tasks)
            and len(non_cancelled) < 2
        )
        has_wait = any(t.phase == "wait" for _, t in tasks)
        has_retryable = any(t.phase in ("review", "failed") for _, t in tasks)
        has_pending = any(t.phase in PENDING for _, t in tasks)
        has_active = any(t.phase in ACTIVE for _, t in tasks)
        can_reacquire = any(
            t.phase == "done" and bool((self._task_ledger(t) or {}).get("can_reacquire"))
            for _, t in tasks
        )
        self._settings_section.setVisible(all_editable or can_add_camera)
        self.important.setVisible(all_editable)
        self._replay_lbl.setVisible(all_editable)
        self.replay.setVisible(all_editable)
        self._camera_lbl.setVisible(all_editable or can_add_camera)
        self.camera_box.setVisible(all_editable or can_add_camera)
        adv_visible = all_editable or can_add_camera
        self.advanced_toggle.setVisible(adv_visible)
        self.advanced_panel.setVisible(adv_visible and self.advanced_toggle.isChecked())
        if all_editable:
            self.book_btn.setText(
                "保存预约设置"
                if has_wait
                else ("立即录制" if k in self.p.air else "预约录制")
            )
        elif can_add_camera:
            self.book_btn.setText("追加另一机位")
        elif has_retryable:
            self.book_btn.setText("补录回放")
        book_visible = all_editable or can_add_camera or has_retryable
        self.book_btn.setVisible(book_visible)
        self.cancel_btn.setVisible(has_pending)
        self.cancel_btn.setText("停止录制" if has_active else "取消预约")
        self.reacquire_btn.setVisible(can_reacquire)
        self._refresh_watch_snapshot()
        live_watch = self._episode_live_watch_streams(k)
        self.watch_btn.setText("实时观看（双机位）" if len(live_watch) > 1 else "实时观看")
        watch_role = "primary" if not book_visible else ""
        if self.watch_btn.objectName() != watch_role:
            self.watch_btn.setObjectName(watch_role)
            self.watch_btn.style().unpolish(self.watch_btn)
            self.watch_btn.style().polish(self.watch_btn)
        self.watch_btn.setIcon(
            icons.icon(
                "play",
                16,
                color="text-on-brand" if watch_role == "primary" else "text-primary",
            )
        )
        self.watch_btn.setVisible(bool(live_watch))
        self.files.setVisible(any(t.files or t.runs for _, t in tasks))

    def _save_failed(self) -> None:
        message = "保存失败：无法写入预约计划，请检查磁盘空间和写入权限；本次操作未生效。"
        self.status.setText(message)
        self.report.setText(message)
        self.report.setVisible(True)

    def recover_plan(self) -> None:
        if not getattr(self.p, "recovery_needed", False):
            return
        try:
            backup = self.p.backup_corrupt_plan()
        except OSError:
            self.status.setText("恢复失败：无法备份或重建预约计划，请检查磁盘空间和写入权限。")
            return
        self.render()
        if not self.offline:
            self.reload()
        if backup is not None:
            self.status.setText(f"已备份损坏计划到 {backup}，并新建空白预约。")
        else:
            self.status.setText("已新建空白预约（原计划文件不存在，未生成备份）。")

    def book(self) -> None:
        if not self.key:
            return
        tasks = self.p.episode_tasks(self.key)
        all_editable = not tasks or all(
            t.phase in ("wait", "cancelled") and not t.pending_check_run
            for _, t in tasks
        )
        non_cancelled = [(tk, t) for tk, t in tasks if t.phase != "cancelled"]
        can_add_camera = (
            not all_editable
            and any(t.phase in ACTIVE for _, t in tasks)
            and len(non_cancelled) < 2
        )
        retryable = [tk for tk, t in tasks if t.phase in ("review", "failed")]
        cam_modes = ("main", "both", "secondary")
        selected_cam = cam_modes[self.camera_box.currentIndex()]
        try:
            if not all_editable and not can_add_camera and retryable:
                self.p.retry_many(retryable)
            elif can_add_camera:
                ref = non_cancelled[0][1]
                self.p.book(
                    self.key,
                    ref.important,
                    ref.replay,
                    cameras="both" if selected_cam != "both" else selected_cam,
                    quality=self.quality_box.currentData(),
                    max_runtime_s=self.runtime_box.currentData(),
                )
                self.camera_box.setCurrentIndex(1)
            else:
                self.p.book(
                    self.key,
                    self.important.isChecked(),
                    ["unknown", "yes", "no"][self.replay.currentIndex()],
                    cameras=selected_cam,
                    quality=self.quality_box.currentData(),
                    max_runtime_s=self.runtime_box.currentData(),
                )
        except OSError:
            self._save_failed()
            return
        if self.runtime:
            self.runtime.next_fetch = 0
        self._inspector_drafts.pop(self.key, None)
        self.render()
        if self.key:
            self._sync_inspector_controls(self.key, preserve_draft=False)

    def reacquire(self) -> None:
        if self.offline and self.runtime is None:
            return
        if not self.key:
            return
        self._refresh_ledger(force=True)
        targets = [
            tk
            for tk, t in self.p.episode_tasks(self.key)
            if t.phase == "done" and bool((self._task_ledger(t) or {}).get("can_reacquire"))
        ]
        if not targets:
            self.status.setText("无法重新获取：权威账本不可用或未确认归档失效。")
            return
        try:
            applied = self.p.reacquire_many(targets)
        except OSError:
            self._save_failed()
            return
        if not applied:
            self.render()
            return
        if self.runtime:
            self.runtime.next_fetch = 0
        self.render()
        self.status.setText(
            "已请求重新获取；旧原片与失效回执保留，新素材将重新下载并核验。"
        )

    def _confirm_cancel_tasks(self, targets: list[tuple[str, int, str, str]]) -> None:
        if not targets:
            return
        if len(targets) == 1:
            prompt = "停止此场并取消后续自动补录？已经录到的文件会保留。"
        else:
            names = "、".join(lbl for _, _, _, lbl in targets)
            prompt = f"停止此场（{names}）并取消后续自动补录？已经录到的文件会保留。"
        if (
            W.QMessageBox.question(
                self,
                "取消任务",
                prompt,
                W.QMessageBox.Yes | W.QMessageBox.No,
                W.QMessageBox.No,
            )
            != W.QMessageBox.Yes
        ):
            return
        try:
            applied = self.p.cancel_many(
                [(tk, version, phase) for tk, version, phase, _lbl in targets]
            )
        except OSError:
            self._save_failed()
            return
        if applied and self.key:
            self._inspector_drafts.get(self.key, {}).pop("camera", None)
            self._sync_inspector_controls(self.key, preserve_draft=True)
        self.render()
        if not applied:
            self.status.setText("任务状态已更新，未执行取消。")

    def cancel(self) -> None:
        if not self.key:
            return
        pending = [
            (tk, t.version, t.phase, camera_label(tk, t))
            for tk, t in self.p.episode_tasks(self.key)
            if t.phase in PENDING
        ]
        if not pending:
            return
        if len(pending) == 1:
            self._confirm_cancel_tasks(pending)
            return
        menu = W.QMenu(self)
        menu.addAction(
            "停止 / 取消全部机位",
            lambda _checked=False, items=pending: self._confirm_cancel_tasks(items),
        )
        for item in pending:
            menu.addAction(
                f"仅停止 / 取消 {item[3]}",
                lambda _checked=False, one=(item,): self._confirm_cancel_tasks(list(one)),
            )
        menu.exec(self.cancel_btn.mapToGlobal(C.QPoint(0, 0)))

    def following(self) -> str:
        return next(
            (
                x
                for x in self.p.follows
                if normalized(x) == normalized(self.search.text())
            ),
            "",
        )

    def follow(self) -> None:
        name = self.following()
        try:
            if name:
                self.p.unfollow(name)
            else:
                self.p.follow(self.search.text())
        except OSError:
            self._save_failed()
            return
        self.render()

    def mark_read(self) -> None:
        try:
            self.p.read_all()
        except OSError:
            self._save_failed()
            return
        self.render()

    def _output_entries(self) -> list[tuple[str, Path]]:
        root = self._ledger_root()
        if root is None or not self.key:
            return []
        self._refresh_ledger()
        tasks = self.p.episode_tasks(self.key)
        if not tasks:
            return []
        entries: list[tuple[str, Path]] = []
        seen: set[str] = set()
        multi = len(tasks) > 1 or any(task_camera(tk, t) != "main" for tk, t in tasks)

        def add(label_text: str, path: Path, open_path: Path | None = None) -> None:
            key = str(path.resolve())
            if key in seen:
                return
            seen.add(key)
            entries.append((label_text, open_path or path))

        for tk, t in tasks:
            prefix = f"[{camera_label(tk, t)}] " if multi else ""
            for raw in t.files:
                path = Path(raw).resolve()
                if not path.is_file() or path.suffix.lower() != ".ts":
                    continue
                try:
                    rel = path.relative_to(root).as_posix()
                except ValueError:
                    continue
                rid = self._file_run_id(path)
                row_state = (
                    self._ledger_row_state(rid)
                    if rid
                    else str(self._ledger_snapshot.get("status") or "unavailable")
                )
                if path.parent.name == "verified":
                    if row_state == "verified":
                        label_text = "已归档 · " + rel
                    elif row_state == "lost":
                        label_text = "失效归档（不可用） · " + rel
                    else:
                        label_text = "待核对（未确认有效） · " + rel
                else:
                    label_text = "原片（保留） · " + rel
                add(prefix + label_text, path, path.parent)
            for rid in self._task_run_ids(t):
                work = (root / "runs" / rid).resolve()
                if not work.is_dir():
                    continue
                for raw in sorted(work.glob("a*/capture.ts")):
                    path = raw.resolve()
                    try:
                        rel = path.relative_to(root).as_posix()
                    except ValueError:
                        continue
                    add(prefix + "原片（保留） · " + rel, path, path.parent)
                receipt = (work / "verify.json").resolve()
                row_state = self._ledger_row_state(rid)
                if receipt.is_file() and row_state == "lost":
                    rel = receipt.relative_to(root).as_posix()
                    add(prefix + "失效回执 · " + rel, receipt, receipt)
                elif receipt.is_file() and row_state != "verified":
                    rel = receipt.relative_to(root).as_posix()
                    add(prefix + "待核对回执 · " + rel, receipt, receipt)
                add(prefix + "批次目录 · " + rid[:12], work, work)
        return entries

    def _build_watch_stream(self, tk: str, t, root: Path, folder: Path, *, active: bool) -> WatchStream:
        eid = task_episode_id(tk)
        ep = self.p.episodes.get(eid)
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

    def _refresh_watch_snapshot(self) -> list[WatchStream]:
        if self.offline and self.runtime is None:
            with self._watch_lock:
                self._watch_snapshot = []
                self._recent_watch_streams.clear()
            return []
        root = self._ledger_root()
        runtime = self.runtime
        if root is None or runtime is None:
            with self._watch_lock:
                self._watch_snapshot = []
            return []
        folders = getattr(runtime, "folders", None)
        if not isinstance(folders, dict):
            with self._watch_lock:
                self._watch_snapshot = []
            return []
        now_m = time.monotonic()
        active_streams: list[WatchStream] = []
        active_ids: set[str] = set()
        items = sorted(
            list(self.p.tasks.items()),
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
            ws = self._build_watch_stream(tk, t, root, folder, active=True)
            active_streams.append(ws)
            active_ids.add(ws.stream_id)

        # Snapshot prior ended candidates under lock, perform filesystem checks OUTSIDE lock.
        with self._watch_lock:
            prior = dict(self._recent_watch_streams)
        ended_candidates: list[tuple[str, WatchStream, float]] = []
        for sid, (cached, ended_at) in prior.items():
            if sid in active_ids:
                continue
            ts_ended = ended_at if ended_at is not None else now_m
            if (now_m - ts_ended) > self._watch_recent_ttl_s:
                continue
            if not cached.run_dir.is_dir():
                continue
            ended_candidates.append((sid, cached, ts_ended))
        ended_candidates.sort(key=lambda row: row[2], reverse=True)
        ended_candidates = ended_candidates[: self._watch_recent_cap]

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

        with self._watch_lock:
            self._recent_watch_streams = next_recent
            self._watch_snapshot = out

        srv = self._watch_server
        if srv is not None:
            valid_runs: set[str] = set()
            for ws in out:
                try:
                    valid_runs.add(str(ws.run_dir.resolve()))
                except OSError:
                    continue
            srv.cache.prune(valid_runs)
        return list(out)

    def _collect_watch_streams(self) -> list[WatchStream]:
        with self._watch_lock:
            return list(self._watch_snapshot)

    def _episode_live_watch_streams(self, eid: str) -> list[WatchStream]:
        if not eid or (self.offline and self.runtime is None):
            return []
        root = self._ledger_root()
        runtime = self.runtime
        if root is None or runtime is None:
            return []
        folders = getattr(runtime, "folders", None)
        if not isinstance(folders, dict):
            return []
        streams: list[WatchStream] = []
        for tk, t in self.p.episode_tasks(eid):
            if t.phase != "live":
                continue
            folder = folders.get(tk)
            if not isinstance(folder, Path):
                continue
            streams.append(self._build_watch_stream(tk, t, root, folder, active=True))
        return streams

    def _ensure_watch_server(self) -> LiveWatchServer | None:
        if self.offline and self.runtime is None:
            return None
        if self._watch_server is None or not self._watch_server.running:
            srv = LiveWatchServer(self._collect_watch_streams)
            srv.start()
            self._watch_server = srv
        return self._watch_server

    def _stop_watch_server(self) -> None:
        srv = self._watch_server
        self._watch_server = None
        with self._watch_lock:
            self._watch_snapshot = []
            self._recent_watch_streams.clear()
        if srv is not None:
            srv.stop()

    def _open_external_watch(
        self,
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
                self.status.setText(f"已用 {player_kind} 打开双机位实时流（副机位默认静音防回声）。")
            else:
                self.status.setText(f"已用 {player_kind} 打开 {streams[0].camera_label} 实时流。")
        except (OSError, ValueError) as exc:
            self.status.setText(f"无法启动外部播放器（{player_kind}）：{exc}")

    def _copy_watch_url(self, url: str, label_text: str) -> None:
        cb = W.QApplication.clipboard()
        if cb is not None:
            cb.setText(url)
        self.status.setText(f"已复制 {label_text}（仅限本机 127.0.0.1 访问）。")

    def watch_live(self) -> None:
        if self.offline and self.runtime is None:
            return
        if not self.key:
            return
        ep_streams = self._episode_live_watch_streams(self.key)
        if not ep_streams:
            self.status.setText("当前场次没有正在进行的直播录制（回放补录请在下载完成后查看素材）。")
            return
        srv = self._ensure_watch_server()
        if srv is None:
            return
        self._refresh_watch_snapshot()
        players = discover_players()
        menu = W.QMenu(self)
        watch_url = srv.watch_page_url(episode_id=self.key)
        menu.addAction(
            "浏览器实时观看（双屏 / 画中画 / 拖动回看）",
            lambda _checked=False, url=watch_url: G.QDesktopServices.openUrl(C.QUrl(url)),
        )
        menu.addSeparator()
        if len(ep_streams) > 1 and "vlc" in players:
            menu.addAction(
                "VLC 双窗口同时打开双机位（副机位静音）",
                lambda _checked=False, items=tuple(ep_streams): self._open_external_watch(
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
                    lambda _checked=False, pk=player_kind, item=s: self._open_external_watch(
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
                lambda _checked=False, u=ts_u, lbl=f"{s.camera_label} TS 实时流地址": self._copy_watch_url(u, lbl),
            )
            menu.addAction(
                f"复制 {s.camera_label} 回看流地址（HLS）",
                lambda _checked=False, u=hls_u, lbl=f"{s.camera_label} HLS 地址": self._copy_watch_url(u, lbl),
            )
        menu.exec(self.watch_btn.mapToGlobal(C.QPoint(0, 0)))

    def outputs(self) -> None:
        if self.offline and self.runtime is None:
            return
        if self._ledger_root() is None:
            return
        entries = self._output_entries()
        menu = W.QMenu(self)
        for label_text, target in entries:
            menu.addAction(
                label_text,
                lambda _checked=False, path=target: G.QDesktopServices.openUrl(
                    C.QUrl.fromLocalFile(str(path))
                ),
            )
        if not menu.actions():
            W.QMessageBox.warning(
                self, "找不到素材", "请检查媒体目录和录制文件是否仍然存在。"
            )
        else:
            menu.exec(self.files.mapToGlobal(C.QPoint(0, 0)))

    def settings(self) -> None:
        dlg = W.QDialog(self)
        body_lay, footer = build_dialog_chrome(dlg, "设置与关注", min_width=640, min_height=440)
        body_lay.setContentsMargins(0, 0, 0, 0)
        body_lay.setSpacing(0)
        in_recovery = bool(getattr(self.p, "recovery_needed", False))
        if in_recovery:
            warn_wrap = W.QWidget()
            wl = W.QVBoxLayout(warn_wrap)
            wl.setContentsMargins(20, 12, 20, 0)
            wl.addWidget(
                label(
                    "预约计划文件处于损坏待恢复状态，请先点击主窗口「恢复计划文件…」后再保存设置。",
                    "alert",
                    True,
                )
            )
            body_lay.addWidget(warn_wrap)

        split = W.QHBoxLayout()
        split.setContentsMargins(0, 0, 0, 0)
        split.setSpacing(0)
        body_lay.addLayout(split, 1)

        nav_frame = W.QFrame()
        nav_frame.setObjectName("dialog_nav")
        nav_frame.setFixedWidth(136)
        nav_lay = W.QVBoxLayout(nav_frame)
        nav_lay.setContentsMargins(10, 14, 10, 14)
        nav_lay.setSpacing(4)
        split.addWidget(nav_frame)

        stack = W.QStackedWidget()
        split.addWidget(stack, 1)

        nav_group = W.QButtonGroup(dlg)
        nav_items = [
            ("通用", "settings"),
            ("录制", "record"),
            ("关注", "person"),
            ("存储", "folder_open"),
        ]
        for idx, (nav_title, ic_name) in enumerate(nav_items):
            nb = button(nav_title, lambda _, i=idx: stack.setCurrentIndex(i), "nav_item")
            nb.setCheckable(True)
            nb.setIcon(icons.icon(ic_name, 16, color="text-secondary"))
            nav_group.addButton(nb)
            nav_lay.addWidget(nb)
            if idx == 0:
                nb.setChecked(True)
        nav_lay.addStretch()

        # --- Page 0: 通用 ---
        p_gen = W.QWidget()
        gen_lay = W.QVBoxLayout(p_gen)
        gen_lay.setContentsMargins(22, 18, 22, 18)
        gen_lay.setSpacing(12)
        gen_lay.addWidget(label("常规与启动", "subtitle"))
        auto = SwitchCheckBox("登录 Windows 后在托盘恢复预约")
        auto.setEnabled(not self.offline and not in_recovery)
        if not self.offline and not in_recovery:
            try:
                auto.setChecked(startup())
            except OSError:
                auto.setEnabled(False)
        stay = SwitchCheckBox("只要有待录预约就保持唤醒")
        stay.setChecked(self.p.stay)
        gen_lay.addWidget(auto)
        gen_lay.addWidget(stay)
        gen_lay.addWidget(
            label(
                "默认提前 5 分钟请求唤醒。请确认 Windows 允许唤醒定时器。\n录制期间阻止自动睡眠，仍可锁屏。",
                "muted",
                True,
            )
        )
        gen_lay.addWidget(Divider())
        gen_lay.addWidget(label("外观", "subtitle"))
        theme_row = W.QHBoxLayout()
        theme_row.addWidget(label("界面主题", "muted"))
        theme_row.addStretch()
        theme_combo = W.QComboBox()
        theme_combo.setObjectName("ui_theme_combo")
        theme_combo.addItem("跟随系统", "system")
        theme_combo.addItem("浅色（Fluent Light）", "light")
        theme_combo.addItem("深色（Fluent Dark）", "dark")
        _select_combo_data(theme_combo, getattr(self.p, "ui_theme", "system"))
        theme_row.addWidget(theme_combo)
        gen_lay.addLayout(theme_row)
        gen_lay.addStretch()
        stack.addWidget(p_gen)

        # --- Page 1: 录制 ---
        p_rec = W.QWidget()
        rec_lay = W.QVBoxLayout(p_rec)
        rec_lay.setContentsMargins(22, 18, 22, 18)
        rec_lay.setSpacing(12)
        rec_lay.addWidget(label("录制与并发", "subtitle"))
        cfg_sup = None
        if not self.offline and (
            self.p.download_threads is None
            or self.p.max_concurrent is None
            or self.p.max_runtime_s is None
        ):
            try:
                cfg = self._load_p1_config()
                sup = cfg.get("supervisor") if isinstance(cfg, dict) else None
                if isinstance(sup, dict):
                    cfg_sup = sup
            except Exception:
                cfg_sup = None
        threads_row = W.QHBoxLayout()
        threads_row.addWidget(label("单任务分片并发下载线程数", "muted"))
        threads_row.addStretch()
        threads_spin = W.QSpinBox()
        threads_spin.setObjectName("download_threads_spin")
        threads_spin.setRange(1, 10)
        threads_spin.setSuffix(" 线程")
        default_threads = 1
        if self.p.download_threads is not None:
            default_threads = self.p.download_threads
        elif cfg_sup is not None:
            raw = cfg_sup.get("streamlink_segment_threads", 1)
            if type(raw) is int and 1 <= raw <= 10:
                default_threads = raw
        threads_spin.setValue(max(1, min(10, default_threads)))
        threads_row.addWidget(threads_spin)
        rec_lay.addLayout(threads_row)
        rec_lay.addWidget(
            label(
                "保存在本地桌面设置（plan.json），同时应用于直播分片与回放下载（1–10，默认 1，对新开始的录制生效；过高可能触发平台限流或 HTTP 403）。",
                "muted",
                True,
            )
        )
        conc_row = W.QHBoxLayout()
        conc_row.addWidget(label("最大同时录制路数", "muted"))
        conc_row.addStretch()
        conc_spin = W.QSpinBox()
        conc_spin.setObjectName("max_concurrent_spin")
        conc_spin.setRange(1, 8)
        conc_spin.setSuffix(" 路")
        default_conc = 2
        if self.p.max_concurrent is not None:
            default_conc = self.p.max_concurrent
        elif cfg_sup is not None:
            raw = cfg_sup.get("max_concurrent", 2)
            if type(raw) is int and 1 <= raw <= 8:
                default_conc = raw
        conc_spin.setValue(max(1, min(8, default_conc)))
        conc_row.addWidget(conc_spin)
        rec_lay.addLayout(conc_row)
        rec_lay.addWidget(
            label(
                "保存在本地桌面设置（plan.json），默认 2 路；同场双机位占 2 路，总连接数 ≈ 同时录制路数 × 单任务分片线程数，过高可能触发限流或 HTTP 403。",
                "muted",
                True,
            )
        )
        rec_lay.addWidget(Divider())
        q_row = W.QHBoxLayout()
        q_row.addWidget(label("默认录制画质", "muted"))
        q_row.addStretch()
        q_combo = W.QComboBox()
        q_combo.setObjectName("quality_combo")
        _populate_quality_combo(q_combo, self.p.quality or "best", include_global=False)
        _select_combo_data(q_combo, self.p.quality or "best")
        q_row.addWidget(q_combo)
        rec_lay.addLayout(q_row)
        rt_row = W.QHBoxLayout()
        rt_row.addWidget(label("单场最长录制时长", "muted"))
        rt_row.addStretch()
        rt_combo = W.QComboBox()
        rt_combo.setObjectName("max_runtime_combo")
        raw_rt = self.p.max_runtime_s
        if raw_rt is None:
            raw_rt = (
                cfg_sup.get("max_runtime_s", DEFAULT_MAX_RUNTIME_S)
                if cfg_sup is not None
                else DEFAULT_MAX_RUNTIME_S
            )
        default_rt = normalize_cfg_max_runtime_s(raw_rt)
        _fill_runtime_combo(rt_combo, custom=default_rt, include_none=False)
        _select_combo_data(rt_combo, default_rt)
        rt_row.addWidget(rt_combo)
        rec_lay.addLayout(rt_row)
        rec_lay.addStretch()
        stack.addWidget(p_rec)

        # --- Page 2: 关注 ---
        p_fol = W.QWidget()
        fol_lay = W.QVBoxLayout(p_fol)
        fol_lay.setContentsMargins(22, 18, 22, 18)
        fol_lay.setSpacing(10)
        fol_lay.addWidget(label("已关注的出演者", "subtitle"))
        names = W.QListWidget()
        names.addItems(self.p.follows)
        fol_lay.addWidget(names, 1)

        def remove() -> None:
            if names.currentRow() >= 0:
                names.takeItem(names.currentRow())

        rm_btn = button("移除选中的关注", remove)
        rm_btn.setIcon(icons.icon("delete", 15, color="text-secondary"))
        fol_lay.addWidget(rm_btn, 0, C.Qt.AlignLeft)
        stack.addWidget(p_fol)

        # --- Page 3: 存储 ---
        p_sto = W.QWidget()
        sto_lay = W.QVBoxLayout(p_sto)
        sto_lay.setContentsMargins(22, 18, 22, 18)
        sto_lay.setSpacing(12)
        sto_lay.addWidget(label("存储占用与安全回收", "subtitle"))
        sto_lay.addWidget(
            label(
                "查看已核验成片、活跃任务与可安全回收的临时原片目录；回收操作仅移入 Windows 回收站，不会删除已核验成片与 SQLite 账本。",
                "muted",
                True,
            )
        )
        storage_btn = button("存储与清理…", lambda: self.storage_dialog(dlg))
        storage_btn.setIcon(icons.icon("folder_open", 15, color="text-secondary"))
        storage_btn.setEnabled(not self.offline and not in_recovery)
        if self.offline:
            storage_btn.setToolTip("离线预览模式不访问或清理真实媒体目录，请正式启动后使用")
        elif in_recovery:
            storage_btn.setToolTip("请先恢复损坏的预约计划文件后再访问存储与清理")
        sto_lay.addWidget(storage_btn, 0, C.Qt.AlignLeft)
        sto_lay.addStretch()
        stack.addWidget(p_sto)

        def save() -> None:
            if getattr(self.p, "recovery_needed", False):
                W.QMessageBox.warning(
                    dlg,
                    "无法保存设置",
                    "预约计划文件处于损坏待恢复状态，请先点击主窗口「恢复计划文件…」后再保存设置。",
                )
                return
            chosen_theme = theme_combo.currentData() or "system"
            try:
                self.p.update_settings(
                    stay.isChecked(),
                    [names.item(i).text() for i in range(names.count())],
                    download_threads=threads_spin.value(),
                    max_concurrent=conc_spin.value(),
                    quality=q_combo.currentData(),
                    max_runtime_s=rt_combo.currentData(),
                    ui_theme=chosen_theme,
                )
            except (OSError, ValueError):
                W.QMessageBox.warning(
                    dlg,
                    "保存失败",
                    "无法写入预约计划，请检查磁盘空间和写入权限；设置未保存。",
                )
                return
            try:
                if auto.isEnabled():
                    set_startup(auto.isChecked())
            except (OSError, ValueError):
                self._apply_ui_theme(chosen_theme)
                self.render()
                W.QMessageBox.warning(
                    dlg,
                    "部分保存失败",
                    "预约设置已保存，但无法更新本机登录启动项，请检查 Python 路径和系统权限。",
                )
                return
            self._apply_ui_theme(chosen_theme)
            dlg.accept()
            self.render()

        footer.addStretch()
        footer.addWidget(button("取消", dlg.reject))
        save_btn = button("保存设置", save, "primary")
        save_btn.setEnabled(not in_recovery)
        footer.addWidget(save_btn)
        dlg.exec()

    def storage_dialog(self, parent=None) -> None:
        if self.offline:
            W.QMessageBox.information(
                parent or self,
                "离线预览模式",
                "当前为离线预览模式，不访问或清理真实媒体目录；请正式启动后再使用此功能。",
            )
            return
        if getattr(self.p, "recovery_needed", False):
            W.QMessageBox.warning(
                parent or self,
                "需先恢复计划文件",
                "预约计划文件处于损坏待恢复状态，请先点击主窗口「恢复计划文件…」完成备份与重建后再管理存储与回收。",
            )
            return
        try:
            cfg = self._load_p1_config()
            media_root = cli._media_root(cfg)
            info = inspect_storage(media_root)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            W.QMessageBox.warning(
                parent or self,
                "无法打开存储与清理",
                f"无法读取配置或媒体目录（{type(exc).__name__}），请先检查 recorder/config.toml。",
            )
            return
        dlg = W.QDialog(parent or self)
        lay, footer = build_dialog_chrome(dlg, "存储占用与安全回收", min_width=600, min_height=420)
        dlg_alive = [True]
        dlg.finished.connect(lambda *_a: dlg_alive.__setitem__(0, False))
        dlg.destroyed.connect(lambda *_a: dlg_alive.__setitem__(0, False))
        mb = cli._fmt_bytes
        summary_card = W.QFrame()
        summary_card.setObjectName("card")
        sc_lay = W.QVBoxLayout(summary_card)
        sc_lay.setContentsMargins(14, 12, 14, 12)
        sc_lay.setSpacing(6)
        summary_lbl = label("", "teal", True)
        retention_lbl = label(info["retention_note"], "muted", True)
        sc_lay.addWidget(summary_lbl)
        sc_lay.addWidget(retention_lbl)
        lay.addWidget(summary_card)
        lst = W.QListWidget()
        lst.setSelectionMode(W.QAbstractItemView.MultiSelection)
        lay.addWidget(lst, 1)
        reclaim_btn = W.QPushButton("回收所选原片/临时素材")
        reclaim_btn.setObjectName("danger")
        reclaim_btn.setIcon(icons.icon("delete", 15, color="st-danger"))
        reclaim_btn.setCursor(C.Qt.PointingHandCursor)

        def render_storage() -> None:
            if not dlg_alive[0]:
                return
            free_txt = (
                f"{info['free_bytes'] / (1024**3):.1f} GB"
                if info.get("free_bytes") is not None
                else "未知"
            )
            summary_lbl.setObjectName("teal" if info["ledger_status"] != "unreadable" else "alert")
            summary_lbl.style().unpolish(summary_lbl)
            summary_lbl.style().polish(summary_lbl)
            summary_lbl.setText(
                f"媒体目录：{info['media_root']}（账本：{info['ledger_status']}）\n"
                f"已核验成片：{mb(info['verified_bytes'])}   ·   活跃任务：{mb(info['active_bytes'])}   ·   "
                f"可安全回收：{mb(info['reclaimable_bytes'])}   ·   剩余空间：{free_txt}"
            )
            retention_lbl.setText(info["retention_note"])
            lst.clear()
            for c in info["candidates"]:
                item = W.QListWidgetItem(
                    f"{c['run_id'][:12]} [{c['state']}] {mb(c['bytes'])} · {c['reason']}"
                )
                item.setData(C.Qt.UserRole, c["run_id"])
                lst.addItem(item)
            reclaim_btn.setEnabled(bool(info["candidates"]))

        def refresh_storage() -> None:
            if not dlg_alive[0]:
                return
            latest = inspect_storage(media_root)
            info.clear()
            info.update(latest)
            render_storage()

        def open_media_root() -> None:
            if self.offline and self.runtime is None:
                return
            G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(media_root)))

        render_storage()

        def do_reclaim() -> None:
            rids = [item.data(C.Qt.UserRole) for item in lst.selectedItems()]
            if not rids:
                return
            if (
                W.QMessageBox.question(
                    dlg,
                    "确认移入回收站",
                    f"将所选 {len(rids)} 个终态运行的原始尝试目录（aNNN）移入回收站？\n"
                    "已核验成片（verified/）、verify.json 与 SQLite 账本均保留。",
                    W.QMessageBox.Yes | W.QMessageBox.No,
                    W.QMessageBox.No,
                )
                != W.QMessageBox.Yes
            ):
                return
            res = reclaim_runs(media_root, rids, confirm=True)
            reclaimed_ids = list(res.get("reclaimed_ids") or [])
            partial_ids = list(res.get("partial_ids") or [])
            skipped_map = dict(res.get("skipped") or {})
            details_map = dict(res.get("details") or {})
            if res.get("ok") and not partial_ids and not skipped_map:
                W.QMessageBox.information(
                    dlg,
                    "回收请求已提交",
                    f"已请求将 {len(reclaimed_ids)} 项（约 {mb(res['reclaimed_bytes'])}）移入系统回收站。\n"
                    "实际可恢复性取决于目标卷的 Windows 回收站策略与配额。",
                )
                dlg.accept()
            elif reclaimed_ids or partial_ids:
                lines = [
                    f"已完成 {len(reclaimed_ids)} 项，部分移出 {len(partial_ids)} 项，跳过/失败 {len(skipped_map)} 项"
                    f"（累计已请求移入约 {mb(res['reclaimed_bytes'])}）。"
                ]
                for pid in partial_ids:
                    det = details_map.get(pid) or {}
                    lines.append(
                        f"· {pid[:12]}：已移出 {det.get('moved_dirs') or []}，"
                        f"失败于 {det.get('failed_dir') or '?'}（剩余 {det.get('remaining_dirs') or []}）"
                    )
                if partial_ids:
                    lines.append("已移出的目录不会自动回滚，如需找回请从系统回收站恢复。")
                W.QMessageBox.warning(dlg, "部分回收完成", "\n".join(lines))
                dlg.accept()
            else:
                W.QMessageBox.warning(
                    dlg,
                    "未执行回收",
                    f"未能回收所选项目（{res.get('error') or '已跳过'}），所选原片目录均未被移走。",
                )

        reclaim_btn.clicked.connect(do_reclaim)
        footer.addWidget(reclaim_btn)
        footer.addWidget(button("账本对账与恢复", lambda: self.reconcile_ledger(dlg, on_done=refresh_storage)))
        footer.addWidget(button("刷新列表", refresh_storage))
        footer.addWidget(button("打开媒体根目录", open_media_root))
        footer.addStretch()
        footer.addWidget(button("关闭", dlg.accept, "primary"))
        dlg.exec()

    def _load_p1_config(self) -> dict:
        if self.runtime and isinstance(self.runtime.cfg, dict) and self.runtime.cfg:
            return self.runtime.cfg
        try:
            return cli.load_config(cli.ROOT / "recorder" / "config.toml")
        except OSError:
            return {}

    def _update_auth_button(self, needs_attention: bool) -> None:
        self._auth_needs_attention = needs_attention
        role = "primary" if needs_attention else "auth_pill"
        if self.auth_btn.objectName() != role:
            self.auth_btn.setObjectName(role)
            self.auth_btn.style().unpolish(self.auth_btn)
            self.auth_btn.style().polish(self.auth_btn)
        if self.offline:
            self.auth_btn.setText("账号接入")
            self.auth_btn.setIcon(icons.icon("person_key", 15, color="text-disabled"))
        elif needs_attention:
            self.auth_btn.setText("需重新授权")
            self.auth_btn.setIcon(icons.icon("warning", 15, color="text-on-brand"))
        else:
            self.auth_btn.setText("已接入")
            self.auth_btn.setIcon(icons.icon("checkmark_circle_filled", 15, color="st-success"))

    def _apply_auth_saved(self) -> None:
        self._update_auth_button(False)
        if self.offline:
            self.status.setText("本地凭据已保存；退出离线预览后正式启动即可生效。")
            return
        if self.runtime and self.runtime.running:
            self.runtime.auth_error = ""
            self.runtime.next_fetch = 0
            self.status.setText("新凭据已保存，正在进行的录制不受影响，正在重新同步节目表…")
            return
        if self.runtime is not None:
            self.shutdown_runtime()
            self.runtime = None
            self._shutdown_runtime = None
        self.reload()

    def auth_setup(self) -> None:
        if self.offline:
            W.QMessageBox.information(
                self,
                "离线预览模式",
                "当前为离线预览模式，不读取或修改真实账号凭据；请正式启动后再使用此功能。",
            )
            return
        cfg = self._load_p1_config()
        auth_path = cli._auth_path(cfg)
        securetoken_url = str(
            cfg.get("credential", {}).get(
                "securetoken_url", "https://securetoken.googleapis.com/v1/token"
            )
        )
        cur = inspect_auth_file(auth_path)
        dlg = W.QDialog(self)
        lay, footer = build_dialog_chrome(dlg, "账号接入 / 重新授权", min_width=560)
        status_card = W.QFrame()
        status_card.setObjectName("card")
        st_lay = W.QVBoxLayout(status_card)
        st_lay.setContentsMargins(14, 10, 14, 10)
        st_lay.addWidget(
            label(
                f"当前状态：{cur['status']}  （文件：{auth_path}）\n"
                "安全边界：本工具不收集密码、不代跑登录，仅保存你本人登录产生的本地续期凭据，绝不在日志或界面回显原文。",
                "muted",
                True,
            )
        )
        lay.addWidget(status_card)
        step1 = W.QHBoxLayout()
        step1.addWidget(label("第 1 步：在系统浏览器亲自登录官方账号", "subtitle"))
        step1.addStretch()
        step1.addWidget(
            button(
                "打开官方登录页",
                lambda: G.QDesktopServices.openUrl(C.QUrl(OFFICIAL_LOGIN_URL)),
            )
        )
        lay.addLayout(step1)
        lay.addWidget(
            label(
                "第 2 步：导入 JSON（浏览器 DevTools → Application → IndexedDB → firebaseLocalStorageDb），或分别粘贴 refresh_token 与 api_key：",
                "muted",
                True,
            )
        )
        json_box = W.QLineEdit()
        json_box.setEchoMode(W.QLineEdit.Password)
        json_box.setPlaceholderText("可选：直接粘贴单行 JSON（输入已遮罩）")
        add_password_toggle(json_box)
        file_row = W.QHBoxLayout()
        file_row.setSpacing(8)
        file_row.addWidget(json_box, 1)

        def pick_file() -> None:
            picked, _ = W.QFileDialog.getOpenFileName(
                dlg, "选择本地 JSON 文件", "", "JSON Files (*.json);;All Files (*)"
            )
            if not picked:
                return
            try:
                rt, ak = parse_auth_file(picked)
            except CredentialError as exc:
                W.QMessageBox.warning(
                    dlg,
                    "导入失败",
                    f"无法解析所选文件（{exc.kind.value}），请确认文件包含有效的 refresh_token 与 api_key。",
                )
                return
            rt_edit.setText(rt)
            ak_edit.setText(ak)
            json_box.clear()
            hint_lbl.setText("已从本地文件提取凭据（输入框已遮罩），请点击「验证并保存」。")

        file_row.addWidget(button("从 JSON 文件导入…", pick_file))
        lay.addLayout(file_row)

        rt_edit = W.QLineEdit()
        rt_edit.setEchoMode(W.QLineEdit.Password)
        rt_edit.setPlaceholderText("refresh_token（输入已遮罩）")
        add_password_toggle(rt_edit)
        ak_edit = W.QLineEdit()
        ak_edit.setEchoMode(W.QLineEdit.Password)
        ak_edit.setPlaceholderText("公开 Firebase api_key（输入已遮罩）")
        add_password_toggle(ak_edit)
        lay.addWidget(rt_edit)
        lay.addWidget(ak_edit)

        skip_verify = SwitchCheckBox("跳过联网校验（仅做格式校验并离线保存）")
        lay.addWidget(skip_verify)
        hint_lbl = label("", "alert", True)
        lay.addWidget(hint_lbl)
        lay.addStretch()

        def save_auth() -> None:
            raw_json = json_box.text().strip()
            try:
                if raw_json:
                    rt, ak = parse_auth_input(raw_json)
                else:
                    rt, ak = rt_edit.text(), ak_edit.text()
            except CredentialError as exc:
                hint_lbl.setText(f"输入格式无效（{exc.kind.value}），请检查后重试。")
                return
            do_verify = not skip_verify.isChecked()
            force = False
            if not do_verify and inspect_auth_file(auth_path)["status"] in (
                "ready",
                "expired",
            ):
                if (
                    W.QMessageBox.question(
                        dlg,
                        "覆盖已有有效凭据",
                        "当前已存在有效本地凭据，跳过校验将直接覆盖它。确定继续？",
                        W.QMessageBox.Yes | W.QMessageBox.No,
                        W.QMessageBox.No,
                    )
                    != W.QMessageBox.Yes
                ):
                    return
                force = True
            try:
                setup_auth_state(
                    auth_path,
                    securetoken_url,
                    refresh_token=rt,
                    api_key=ak,
                    verify=do_verify,
                    force=force,
                )
            except CredentialError as exc:
                raw_msg = (exc.args[0] if exc.args and isinstance(exc.args[0], str) else "").lower()
                if any(k in raw_msg for k in ("save failed", "acl failed", "lock busy", "disk_full")):
                    msg = describe_credential_error(exc)
                else:
                    msg = _AUTH_ERROR_MESSAGES.get(
                        exc.kind.value, describe_credential_error(exc)
                    )
                hint_lbl.setText(msg)
                return
            except (StorageError, OSError) as exc:
                kind = getattr(exc, "kind", None) or type(exc).__name__
                hint_lbl.setText(f"本地写入凭据失败（{kind}），原有凭据未被修改；请检查磁盘空间与权限后重试。")
                return
            json_box.clear()
            rt_edit.clear()
            ak_edit.clear()
            dlg.accept()
            self._apply_auth_saved()

        footer.addStretch()
        footer.addWidget(button("取消", dlg.reject))
        footer.addWidget(button("验证并保存", save_auth, "primary"))
        dlg.exec()

    def doctor_dialog(self) -> None:
        if self.offline:
            W.QMessageBox.information(
                self,
                "离线预览模式",
                "当前为离线预览模式，不探测真实运行环境或写入探测文件；请正式启动后再使用此功能。",
            )
            return
        in_recovery = bool(getattr(self.p, "recovery_needed", False))
        try:
            cfg = self._load_p1_config()
            report = run_doctor(cfg, deep=not in_recovery, check_desktop=True)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            W.QMessageBox.warning(
                self,
                "环境自检失败",
                f"无法读取配置或运行自检（{type(exc).__name__}），请检查 recorder/config.toml。",
            )
            return
        summary_map = {
            "ready": "可录（全部必选与可选检查通过）",
            "limited": "受限（必选检查通过，但存在非阻断警告）",
            "blocked": "不可录（存在必选失败项，请按提示修复）",
        }
        dlg = W.QDialog(self)
        lay, footer = build_dialog_chrome(dlg, "环境自检", min_width=600, min_height=460)
        summary_card = W.QFrame()
        summary_card.setObjectName("card")
        sc_lay = W.QVBoxLayout(summary_card)
        sc_lay.setContentsMargins(14, 10, 14, 10)
        sc_lay.addWidget(
            label(
                f"综合结论：{summary_map.get(report['summary'], report['summary'])}\n"
                f"工具根：{report['tools_root']} ({report['tools_source']})",
                "teal" if report["ok"] else "alert",
                True,
            )
        )
        lay.addWidget(summary_card)

        order = {"fail": 0, "error": 0, "warn": 1, "warning": 1, "skip": 2, "ok": 3}
        sorted_checks = sorted(
            report["checks"],
            key=lambda c: order.get(str(c.get("status", "")).lower(), 2),
        )
        scroll = W.QScrollArea()
        scroll.setFrameShape(W.QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        list_wrap = W.QWidget()
        list_lay = W.QVBoxLayout(list_wrap)
        list_lay.setContentsMargins(0, 0, 4, 0)
        list_lay.setSpacing(8)
        for c in sorted_checks:
            st = str(c.get("status", "")).lower()
            if st in ("fail", "error"):
                ic_name, ic_color = "dismiss_circle_filled", "st-danger"
            elif st in ("warn", "warning"):
                ic_name, ic_color = "warning", "st-warning"
            elif st == "ok":
                ic_name, ic_color = "checkmark_circle_filled", "st-success"
            else:
                ic_name, ic_color = "info", "st-info"
            row_card = W.QFrame()
            row_card.setObjectName("card")
            rl = W.QHBoxLayout(row_card)
            rl.setContentsMargins(12, 10, 12, 10)
            rl.setSpacing(10)
            ic_lbl = W.QLabel()
            ic_lbl.setFixedSize(18, 18)
            ic_lbl.setPixmap(icons.pixmap(ic_name, 16, color=ic_color))
            rl.addWidget(ic_lbl, 0, C.Qt.AlignTop)
            col = W.QVBoxLayout()
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(3)
            col.addWidget(label(f"{c['name']}  [{c['status']}]", "subtitle", True))
            if c.get("detail"):
                col.addWidget(label(str(c["detail"]), "muted", True))
            if c.get("hint"):
                col.addWidget(label(f"建议：{c['hint']}", "teal", True))
            rl.addLayout(col, 1)
            list_lay.addWidget(row_card)
        list_lay.addStretch()
        scroll.setWidget(list_wrap)
        lay.addWidget(scroll, 1)

        footer.addWidget(button("打开账号接入…", lambda: (dlg.accept(), self.auth_setup())))
        reconcile_btn = button("账本对账与恢复", lambda: self.reconcile_ledger(dlg))
        if getattr(self.p, "recovery_needed", False):
            reconcile_btn.setEnabled(False)
            reconcile_btn.setToolTip("请先恢复损坏的预约计划文件后再执行账本对账")
        footer.addWidget(reconcile_btn)
        footer.addStretch()
        footer.addWidget(button("关闭", dlg.accept, "primary"))
        dlg.exec()

    def reload(self) -> None:
        if getattr(self.p, "recovery_needed", False):
            self.status.setText("预约计划文件无法解析，原文件未改动；请点击“恢复计划文件…”先备份再新建。")
            self.recover_btn.setVisible(True)
            return
        if self.offline:
            return
        if not self.runtime:
            try:
                self.runtime = production(self.p)
            except CredentialError as exc:
                self._update_auth_button(True)
                self.status.setText(
                    _AUTH_ERROR_MESSAGES.get(
                        exc.kind.value,
                        f"账号状态异常（{exc.kind.value}）· 请点击「账号接入」配置本地凭据",
                    )
                )
                return
            except (
                OSError,
                RuntimeError,
                ValueError,
                LookupError,
                TypeError,
                AttributeError,
                ImportError,
            ) as exc:
                self.status.setText(
                    f"启动失败（{type(exc).__name__}）· 请点击「环境自检」检查配置与依赖后刷新"
                )
                return
        self._update_auth_button(bool(getattr(self.runtime, "auth_error", "")))
        self.runtime.next_fetch = 0
        self.runtime.next_info.clear()
        self.status.setText("正在更新节目表…")
        if self._refresh_ledger(force=True):
            self.render()

    def pulse(self) -> None:
        r = self.runtime
        if not r:
            return
        before = self.p._last
        try:
            r.step(int(time.time()))
        except OSError:
            self.status.setText("无法保存预约，请检查磁盘空间和写入权限")
            return
        if self.quitting and not r.running:
            W.QApplication.quit()
            return
        self._update_auth_button(bool(getattr(r, "auth_error", "")))
        self.status.setText(
            r.power_error
            or r.sync + (f" · {len(r.missing)} 场出演信息未同步" if r.missing else "")
        )
        self.health.setText(r.health)
        ledger_changed = self._refresh_ledger()
        if before != self.p._last or ledger_changed:
            self.render()
        elif self.key and any(tk in r.running for tk, _ in self.p.episode_tasks(self.key)):
            self.select(self.table.currentRow())
        elif self._watch_server is not None and self._watch_server.running:
            self._refresh_watch_snapshot()

    def notify(self) -> None:
        notes = [n for n in self.p.notices if n["id"] not in self.notice_ids]
        self.notice_ids = {n["id"] for n in self.p.notices}
        if notes and self.tray:
            self.tray.showMessage(
                notes[0]["title"] + (f" 等 {len(notes)} 条" if len(notes) > 1 else ""),
                notes[0]["body"][:180],
            )

    def restore(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def install_tray(self) -> None:
        if not W.QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = W.QSystemTrayIcon(self.windowIcon(), self)
        self.tray.setToolTip("NATSLIVE Recorder")
        menu = W.QMenu(self)
        menu.addAction("打开节目表", self.restore)
        menu.addAction("完全退出", self.quit_app)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: (
                self.restore()
                if reason in (W.QSystemTrayIcon.Trigger, W.QSystemTrayIcon.DoubleClick)
                else None
            )
        )
        self.tray.messageClicked.connect(lambda: (self.restore(), self.switch(3)))
        self.tray.show()

    def shutdown_runtime(self) -> None:
        self._stop_watch_server()
        runtime = self.runtime
        if runtime is None or runtime is self._shutdown_runtime:
            return
        self._shutdown_runtime = runtime
        runtime.shutdown()

    def quit_app(self) -> None:
        if (
            any(t.phase in PENDING for t in self.p.tasks.values())
            and W.QMessageBox.question(
                self,
                "完全退出",
                "退出会中断录制，并暂停等待直至下次启动。确定退出？",
                W.QMessageBox.Yes | W.QMessageBox.No,
                W.QMessageBox.No,
            )
            != W.QMessageBox.Yes
        ):
            return
        self.quitting = True
        if self.runtime:
            self.shutdown_runtime()
            if self.runtime.running:
                self.status.setText("正在保存素材并退出…")
                self.setEnabled(False)
                return
        W.QApplication.quit()

    def closeEvent(self, event: G.QCloseEvent) -> None:
        if self.offline or self.quitting:
            self._closed = True
            theme.off_system_change(self._on_system_theme_changed)
            if self._reconcile_timer is not None:
                self._reconcile_timer.stop()
                self._reconcile_timer = None
            if self._reconciling:
                try:
                    W.QApplication.restoreOverrideCursor()
                except Exception:
                    pass
                self._reconciling = False
            self._stop_watch_server()
            event.accept()
            return
        event.ignore()
        if not self.tray:
            self.quit_app()
            return
        self.hide()
        if not self.p.tip:
            self.tray.showMessage("仍在后台运行", "点击托盘图标返回；右键可完全退出。")
            self.p.tip = True
            try:
                self.p.save()
            except OSError:
                self.p.tip = False
                self._save_failed()
