"""V2 thin Fluent 3 main window backed solely by DesktopBackend."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import shutil
import threading
from pathlib import Path

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from . import dialogs, icons, services, theme, watch_bridge, widgets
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


def _format_local_and_jst(ts: object) -> tuple[str, str]:
    try:
        epoch = int(ts or 0)
    except (TypeError, ValueError):
        return "—", ""
    if epoch <= 0:
        return "—", ""
    local_dt = datetime.fromtimestamp(epoch).astimezone()
    jst_dt = datetime.fromtimestamp(epoch, tz=JST)
    return local_dt.strftime("%m-%d %H:%M"), f"JST {jst_dt.strftime('%m-%d %H:%M')}"


def _format_runtime_label(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600} 小时"
    if seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


def _episode_cast_name(ep: dict) -> str:
    return str(ep.get("cast_name") or ep.get("cast") or "").strip()


def _episode_status_text(ep: dict, jobs: list[dict], artifacts: list[dict]) -> str:
    states = {str(j.get("state") or "") for j in jobs}
    if "RUNNING" in states:
        return "录制中"
    if "HEALING_WAIT" in states:
        return "等待回放补全"
    if "BOOKED" in states:
        return "已预约"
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
    if ep.get("is_live"):
        return "直播中"
    if "CANCELLED" in states:
        return "已取消"
    return "待开播"


class Window(W.QMainWindow):
    """Thin Fluent 3 main window subscribing exclusively to DesktopBackend."""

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
        self._selected_library_item: dict | None = None
        self._selected_notice: dict | None = None
        self._rows: list[tuple[str, dict]] = []
        self._quitting = False
        self._shutdown_done = False

        # Live watch server state (used by watch_bridge)
        self._watch_lock = threading.Lock()
        self._watch_snapshot: list = []
        self._recent_watch_streams: dict = {}
        self._watch_server = None
        self._watch_recent_ttl_s = 120.0
        self._watch_recent_cap = 8

        # Optional Windows power holder
        self.power: Power | None = None
        if not self.offline:
            try:
                self.power = Power()
            except Exception as exc:
                LOG.warning("Power helper unavailable: %s", exc)

        self.setWindowTitle("NATSLIVE Recorder" + ("（离线预览）" if self.offline else ""))
        self.resize(1240, 780)
        self.setMinimumSize(960, 620)

        # System theme listener
        self._theme_cb = lambda _mode: self._on_system_theme_changed()
        theme.on_system_change(self._theme_cb)

        self._build_ui()
        self._build_tray()
        self._bind_shortcuts()

        self.timer = C.QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.pulse)
        self.timer.start()

        self.render()
        if not self.offline:
            self.backend.refresh_schedule_async(enrich_public=True)

    # ── UI Construction ───────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = W.QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = W.QVBoxLayout(root)
        outer.setContentsMargins(16, 10, 16, 10)
        outer.setSpacing(8)

        # AppBar
        appbar = W.QFrame()
        appbar.setObjectName("appbar")
        ab_lay = W.QHBoxLayout(appbar)
        ab_lay.setContentsMargins(0, 0, 0, 0)
        ab_lay.setSpacing(10)

        logo = widgets.label("NATSLIVE", "logo")
        ab_lay.addWidget(logo)
        if self.offline:
            badge = W.QLabel("离线预览")
            badge.setObjectName("tz_tag")
            ab_lay.addWidget(badge)

        ab_lay.addSpacing(8)
        capsule = W.QFrame()
        capsule.setObjectName("nav_capsule")
        cap_lay = W.QHBoxLayout(capsule)
        cap_lay.setContentsMargins(4, 3, 4, 3)
        cap_lay.setSpacing(2)
        self._tab_group = W.QButtonGroup(self)
        self._tab_group.setExclusive(True)
        self.tab_buttons: dict[str, W.QPushButton] = {}
        for tab_key, label_text in (
            ("schedule", "节目表"),
            ("booked", "已预约"),
            ("library", "成片库"),
            ("notices", "通知"),
        ):
            btn = W.QPushButton(label_text)
            btn.setObjectName("tab")
            btn.setCheckable(True)
            btn.setCursor(C.Qt.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, k=tab_key: self.set_tab(k))
            self._tab_group.addButton(btn)
            cap_lay.addWidget(btn)
            self.tab_buttons[tab_key] = btn
        self.tab_buttons["schedule"].setChecked(True)
        ab_lay.addWidget(capsule)
        ab_lay.addStretch()

        self.auth_btn = widgets.button("待接入账号", self._open_auth_dialog, "auth_pill")
        ab_lay.addWidget(self.auth_btn)

        self.diag_btn = widgets.button("环境自检", self._open_diagnostics_dialog)
        ab_lay.addWidget(self.diag_btn)

        self.library_btn = widgets.button("成片与存储", self._open_library_dialog)
        ab_lay.addWidget(self.library_btn)

        self.settings_btn = widgets.button("设置", self._open_settings_dialog)
        ab_lay.addWidget(self.settings_btn)

        self.theme_btn = W.QPushButton()
        self.theme_btn.setObjectName("icon_btn")
        self.theme_btn.setFixedSize(32, 32)
        self.theme_btn.setToolTip("切换亮色 / 深色主题")
        self.theme_btn.setCursor(C.Qt.PointingHandCursor)
        self.theme_btn.clicked.connect(self._toggle_theme)
        ab_lay.addWidget(self.theme_btn)
        outer.addWidget(appbar)

        # MonitorBar
        self.monitor_bar = widgets.MonitorBar()
        self.monitor_bar.card_clicked.connect(self._on_monitor_card_clicked)
        outer.addWidget(self.monitor_bar)

        # Active streams quick-jump strip
        self.active_streams_bar = W.QFrame()
        self.active_streams_bar.setObjectName("info_banner")
        self.active_streams_lay = W.QHBoxLayout(self.active_streams_bar)
        self.active_streams_lay.setContentsMargins(10, 6, 10, 6)
        self.active_streams_lay.setSpacing(8)
        self.active_streams_bar.setVisible(False)
        outer.addWidget(self.active_streams_bar)

        # Toolbar
        toolbar = W.QFrame()
        toolbar.setObjectName("toolbar")
        tb_lay = W.QHBoxLayout(toolbar)
        tb_lay.setContentsMargins(0, 0, 0, 0)
        tb_lay.setSpacing(8)

        self.search_edit = W.QLineEdit()
        self.search_edit.setObjectName("search_edit")
        self.search_edit.setPlaceholderText("搜索标题 / 系列 / 出演者（Ctrl+F）")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(lambda _t: self.render())
        tb_lay.addWidget(self.search_edit, 1)

        self.only_follows_chk = W.QCheckBox("只看关注")
        self.only_follows_chk.setObjectName("filter_chip")
        self.only_follows_chk.setCursor(C.Qt.PointingHandCursor)
        self.only_follows_chk.toggled.connect(lambda _c: self.render())
        tb_lay.addWidget(self.only_follows_chk)

        self.follow_btn = widgets.button("关注出演者", self._toggle_follow_current)
        tb_lay.addWidget(self.follow_btn)

        self.mark_read_btn = widgets.button("全部已读", self._mark_all_read)
        tb_lay.addWidget(self.mark_read_btn)

        self.refresh_btn = widgets.button("刷新节目表", self._refresh_schedule)
        tb_lay.addWidget(self.refresh_btn)

        self.add_btn = widgets.button("按场次号添加…", self._open_add_episode_dialog, "primary")
        tb_lay.addWidget(self.add_btn)
        outer.addWidget(toolbar)

        # Main Splitter: Left Table + Right Inspector
        splitter = W.QSplitter(C.Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        left_sheet = W.QFrame()
        left_sheet.setObjectName("sheet")
        left_lay = W.QVBoxLayout(left_sheet)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(0)

        self.left_stack = W.QStackedWidget()
        self.table = W.QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["时间", "节目", "状态"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(56)
        self.table.setSelectionBehavior(W.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(W.QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setFocusPolicy(C.Qt.StrongFocus)
        hdr = self.table.horizontalHeader()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, W.QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, W.QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, W.QHeaderView.Fixed)
        self.table.setColumnWidth(2, 132)
        self.table.setItemDelegateForColumn(0, widgets.TimeOrReadDelegate(self.table))
        self.table.setItemDelegateForColumn(1, widgets.EpisodeDelegate(self.table))
        self.table.setItemDelegateForColumn(2, widgets.StatusBadgeDelegate(self.table))
        self.table.itemSelectionChanged.connect(self._on_selection_changed)

        self.empty_state = widgets.EmptyStateWidget()
        self.left_stack.addWidget(self.table)
        self.left_stack.addWidget(self.empty_state)
        left_lay.addWidget(self.left_stack, 1)
        splitter.addWidget(left_sheet)

        # Right Inspector
        right_sheet = W.QFrame()
        right_sheet.setObjectName("sheet")
        right_sheet.setMinimumWidth(330)
        right_outer = W.QVBoxLayout(right_sheet)
        right_outer.setContentsMargins(0, 0, 0, 0)
        right_outer.setSpacing(0)

        scroll = W.QScrollArea()
        scroll.setWidgetResizable(True)
        side = W.QWidget()
        side.setObjectName("side")
        s_lay = W.QVBoxLayout(side)
        s_lay.setContentsMargins(20, 18, 20, 16)
        s_lay.setSpacing(10)

        self.status_pill = widgets.StatusPill("")
        s_lay.addWidget(self.status_pill)

        series_row = W.QHBoxLayout()
        self.series_lbl = widgets.label("", "section_title")
        series_row.addWidget(self.series_lbl, 1)
        self.custom_folder_btn = widgets.button(
            "自定义系列目录名…", self._edit_custom_program_folder, "subtle"
        )
        series_row.addWidget(self.custom_folder_btn)
        s_lay.addLayout(series_row)

        self.title_lbl = widgets.label("请选择左侧节目", "headline", wrap=True)
        s_lay.addWidget(self.title_lbl)

        self.cast_lbl = widgets.label("", "muted", wrap=True)
        s_lay.addWidget(self.cast_lbl)

        self.time_lbl = widgets.label("", "mono", wrap=True)
        s_lay.addWidget(self.time_lbl)

        self.multi_cam_lbl = widgets.label("", "teal", wrap=True)
        self.multi_cam_lbl.setVisible(False)
        s_lay.addWidget(self.multi_cam_lbl)

        self.desc_edit = W.QTextEdit()
        self.desc_edit.setReadOnly(True)
        self.desc_edit.setMaximumHeight(110)
        s_lay.addWidget(self.desc_edit)

        # Booking configuration block
        self.booking_group = W.QWidget()
        bg_lay = W.QVBoxLayout(self.booking_group)
        bg_lay.setContentsMargins(0, 0, 0, 0)
        bg_lay.setSpacing(8)
        bg_lay.addWidget(widgets.Divider())
        bg_lay.addWidget(widgets.label("预约配置", "section_title"))

        mode_row = W.QHBoxLayout()
        mode_row.addWidget(widgets.label("录制模式", "muted"))
        mode_row.addStretch()
        self.mode_box = W.QComboBox()
        self.mode_box.setObjectName("inspector_mode_combo")
        for text, val in (
            ("自动判断（推荐）", "auto"),
            ("直播录制", "live"),
            ("回放补录", "vod"),
        ):
            self.mode_box.addItem(text, val)
        self.mode_box.setMinimumWidth(160)
        mode_row.addWidget(self.mode_box)
        bg_lay.addLayout(mode_row)

        cam_row = W.QHBoxLayout()
        cam_row.addWidget(widgets.label("录制机位", "muted"))
        cam_row.addStretch()
        self.cam_combo = W.QComboBox()
        self.cam_combo.setObjectName("inspector_cam_combo")
        for text, val in (
            ("仅主机位", "main"),
            ("双机位（主+副）", "both"),
            ("仅副机位", "secondary"),
        ):
            self.cam_combo.addItem(text, val)
        self.cam_combo.setMinimumWidth(160)
        cam_row.addWidget(self.cam_combo)
        bg_lay.addLayout(cam_row)

        self.important_chk = widgets.SwitchCheckBox("标为重要")
        bg_lay.addWidget(self.important_chk)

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
        right_outer.addWidget(scroll, 1)

        # Sticky inspector footer actions
        actions = W.QFrame()
        actions.setObjectName("inspector_actions")
        act_lay = W.QVBoxLayout(actions)
        act_lay.setContentsMargins(16, 12, 16, 12)
        act_lay.setSpacing(8)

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
        file_row.addWidget(self.open_video_btn)
        file_row.addWidget(self.open_folder_btn)
        act_lay.addLayout(file_row)

        book_row = W.QHBoxLayout()
        self.book_btn = widgets.button("预约录制", self._book_selected, "primary")
        self.cancel_btn = widgets.button("取消预约", self._cancel_selected, "danger")
        book_row.addWidget(self.book_btn)
        book_row.addWidget(self.cancel_btn)
        act_lay.addLayout(book_row)

        right_outer.addWidget(actions)
        splitter.addWidget(right_sheet)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        outer.addWidget(splitter, 1)

        # StatusBar
        status_bar = W.QFrame()
        status_bar.setObjectName("statusbar")
        st_lay = W.QHBoxLayout(status_bar)
        st_lay.setContentsMargins(2, 2, 2, 0)
        self.status = widgets.label(
            "离线预览模式已就绪。" if self.offline else "就绪。", "muted"
        )
        st_lay.addWidget(self.status, 1)
        outer.addWidget(status_bar)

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

    # ── Theme & Icons ─────────────────────────────────────────────────────

    def _on_system_theme_changed(self) -> None:
        pref = str(self.backend.get_setting("ui_theme") or "system")
        if pref == "system":
            theme.apply_theme(W.QApplication.instance(), "system")
            self.refresh_theme()

    def refresh_theme(self) -> None:
        mode = theme.current_mode()
        self.theme_btn.setIcon(
            icons.icon("dark_theme", 16, color="text-secondary", mode=mode)
        )
        self.monitor_bar.refresh_icons()
        self.empty_state.refresh_icons()
        self.refresh_btn.setIcon(
            icons.icon("arrow_clockwise", 14, color="text-secondary", mode=mode)
        )
        self.settings_btn.setIcon(
            icons.icon("settings", 14, color="text-secondary", mode=mode)
        )
        self.diag_btn.setIcon(icons.icon("wrench", 14, color="text-secondary", mode=mode))
        self.library_btn.setIcon(
            icons.icon("film", 14, color="text-secondary", mode=mode)
        )

    def _toggle_theme(self, _checked: bool = False) -> None:
        next_mode = "light" if theme.current_mode() == "dark" else "dark"
        try:
            self.backend.update_settings({"ui_theme": next_mode})
        except Exception as exc:
            self.status.setText(f"切换主题失败：{exc}")
            return
        theme.apply_theme(W.QApplication.instance(), next_mode)
        self.refresh_theme()
        self.status.setText(f"已切换为{'深色' if next_mode == 'dark' else '浅色'}主题。")

    # ── Navigation & Filtering ────────────────────────────────────────────

    def set_tab(self, tab_key: str) -> None:
        if tab_key not in self.tab_buttons:
            return
        self.tab = tab_key
        self.tab_buttons[tab_key].setChecked(True)
        self.render()

    def select_episode(self, eid: str) -> None:
        target = str(eid or "").strip()
        self.key = target
        if not target:
            self._render_inspector()
            return
        if self.tab == "schedule":
            for idx, (kind, payload) in enumerate(self._rows):
                if kind == "episode" and str(payload.get("eid") or "") == target:
                    self.table.selectRow(idx)
                    return
        if self.backend.get_episode(target) is not None:
            self.tab = "schedule"
            self.tab_buttons["schedule"].setChecked(True)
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
        if card_key in ("active", "pending"):
            self.set_tab("booked")
        elif card_key == "error":
            self.set_tab("notices")
        elif card_key == "disk":
            self._open_library_dialog()

    def _toggle_advanced_panel(self, _checked: bool = False) -> None:
        show = not self.adv_panel.isVisible()
        self.adv_panel.setVisible(show)
        self.adv_toggle.setText("单场高级覆盖 ▾" if show else "单场高级覆盖 ▸")

    # ── Rendering ─────────────────────────────────────────────────────────

    def render(self) -> None:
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

        # Auth pill
        if self.offline:
            self.auth_btn.setText("离线预览")
            self.auth_btn.setEnabled(False)
        elif snap["auth_exists"]:
            self.auth_btn.setText("账号已接入" + (" · 权限提醒" if snap["auth_acl_warn"] else ""))
            self.auth_btn.setEnabled(True)
        else:
            self.auth_btn.setText("待接入账号")
            self.auth_btn.setEnabled(True)

        # Monitor bar
        active_streams = list(snap["active_streams"])
        pending_count = sum(
            1 for j in jobs if j.get("state") in ("HEALING_WAIT", "INTERRUPTED")
        )
        error_count = sum(1 for j in jobs if j.get("state") == "FAILED")
        if snap["sync_error"]:
            error_count += 1
        disk_text = "—"
        try:
            out_dir = Path(str(snap["output_dir"]))
            probe = out_dir if out_dir.exists() else out_dir.parent
            if probe.exists():
                disk_text = services.format_bytes(shutil.disk_usage(probe).free)
        except OSError:
            disk_text = "—"
        self.monitor_bar.update_metrics(
            active=len(active_streams),
            pending=pending_count,
            errors=error_count,
            disk_text=disk_text,
        )
        self._render_active_streams_bar(active_streams)

        # Index jobs & artifacts by eid
        jobs_by_eid: dict[str, list[dict]] = {}
        for j in jobs:
            jobs_by_eid.setdefault(str(j.get("eid") or ""), []).append(j)
        arts_by_eid: dict[str, list[dict]] = {}
        for a in artifacts:
            arts_by_eid.setdefault(str(a.get("eid") or ""), []).append(a)

        query = self.search_edit.text().strip().casefold()
        only_follows = self.only_follows_chk.isChecked()
        self.mark_read_btn.setVisible(self.tab == "notices")

        self._rows = []
        if self.tab in ("schedule", "booked"):
            self.table.setHorizontalHeaderLabels(["时间", "节目", "状态"])
            for ep in episodes:
                eid = str(ep.get("eid") or "")
                ep_jobs = jobs_by_eid.get(eid, [])
                if self.tab == "booked":
                    if not any(
                        j.get("state") in ("BOOKED", "RUNNING", "HEALING_WAIT", "INTERRUPTED")
                        for j in ep_jobs
                    ):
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
                self._rows.append(("episode", ep))
        elif self.tab == "library":
            self.table.setHorizontalHeaderLabels(["大小", "成片", "评级"])
            for item in self.backend.list_library_items():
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
            self.table.setHorizontalHeaderLabels(["状态", "内容", "操作"])
            for n in notices:
                hay = f"{n.get('title', '')} {n.get('body', '')}".casefold()
                if query and query not in hay:
                    continue
                self._rows.append(("notice", n))

        # Populate QTableWidget
        self.table.blockSignals(True)
        self.table.setRowCount(len(self._rows))
        selected_row = -1
        for row_idx, (kind, payload) in enumerate(self._rows):
            if kind == "episode":
                eid = str(payload.get("eid") or "")
                ep_jobs = jobs_by_eid.get(eid, [])
                ep_arts = arts_by_eid.get(eid, [])
                local_t, jst_t = _format_local_and_jst(payload.get("start_ts"))
                c0 = W.QTableWidgetItem(local_t)
                c0.setData(C.Qt.UserRole + 2, jst_t)
                cast = _episode_cast_name(payload)
                series = str(payload.get("series") or "")
                title = str(payload.get("title") or "")
                important = any(bool(j.get("important")) for j in ep_jobs)
                line2 = f"{series} · {title}" if series else title
                c1 = W.QTableWidgetItem(f"{cast or series or title}\n{line2}")
                c1.setData(C.Qt.UserRole + 1, important)
                c2 = W.QTableWidgetItem(_episode_status_text(payload, ep_jobs, ep_arts))
                if eid == self.key:
                    selected_row = row_idx
            elif kind == "library":
                c0 = W.QTableWidgetItem(str(payload.get("size_label") or "—"))
                c1 = W.QTableWidgetItem(
                    f"[{payload['series']}] {payload['title']}\n"
                    f"{payload['camera_label']} · {payload['quality_label']}"
                )
                c2 = W.QTableWidgetItem(str(payload.get("grade_label") or ""))
                if (
                    self._selected_library_item is not None
                    and payload.get("artifact_id") == self._selected_library_item.get("artifact_id")
                ):
                    selected_row = row_idx
            else:
                is_read = bool(payload.get("read"))
                c0 = W.QTableWidgetItem("已读" if is_read else "未读")
                c1 = W.QTableWidgetItem(
                    f"{payload.get('title', '')}\n{payload.get('body', '')}"
                )
                c2 = W.QTableWidgetItem("查看详情" if payload.get("eid") else "")
            self.table.setItem(row_idx, 0, c0)
            self.table.setItem(row_idx, 1, c1)
            self.table.setItem(row_idx, 2, c2)

        if self._rows:
            self.left_stack.setCurrentWidget(self.table)
            if selected_row >= 0:
                self.table.selectRow(selected_row)
        else:
            self.left_stack.setCurrentWidget(self.empty_state)
            if self.tab in ("schedule", "booked") and only_follows and not follows:
                et, ed = (
                    "尚未关注任何出演者",
                    "请在设置或选中节目后添加关注。",
                )
                self.status.setText("尚未关注任何出演者，请在设置或选中节目后添加关注。")
            else:
                empty_titles = {
                    "schedule": ("暂无匹配节目", "请调整搜索条件或稍后刷新节目表。"),
                    "booked": ("暂无已预约任务", "在「节目表」中选择节目并点击「预约录制」。"),
                    "library": ("暂无成片记录", "完成录制后，成片将按系列和标题自动整理在此。"),
                    "notices": ("暂无通知", "录制完成、回放补全及异常提醒会显示在这里。"),
                }
                et, ed = empty_titles.get(self.tab, ("暂无内容", ""))
            self.empty_state.configure("calendar_search", et, ed)
        self.table.blockSignals(False)

        self._render_inspector()

    def _render_active_streams_bar(self, streams: list[object]) -> None:
        while self.active_streams_lay.count():
            item = self.active_streams_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        if not streams:
            self.active_streams_bar.setVisible(False)
            return
        self.active_streams_bar.setVisible(True)
        self.active_streams_lay.addWidget(widgets.label("正在录制：", "teal"))
        for view in streams[:4]:
            eid = str(getattr(view, "eid", "") or "")
            title = str(getattr(view, "title", "") or eid)
            cam = services.camera_display_label(str(getattr(view, "camera", "main") or "main"))
            sz = services.format_bytes(int(getattr(view, "bytes_written", 0) or 0))
            segs = getattr(view, "segment_index", None)
            seg_txt = f" · {segs} 段" if segs is not None else ""
            chip = widgets.button(
                f"{title} · {cam} · {sz}{seg_txt}",
                lambda _checked=False, target=eid: self.select_episode(target),
            )
            self.active_streams_lay.addWidget(chip)
        self.active_streams_lay.addStretch()

    def _on_selection_changed(self) -> None:
        row = self.table.currentRow()
        if row < 0 or row >= len(self._rows):
            return
        kind, payload = self._rows[row]
        if kind == "episode":
            self.key = str(payload.get("eid") or "")
            self._selected_library_item = None
            self._selected_notice = None
        elif kind == "library":
            self._selected_library_item = payload
            self.key = str(payload.get("eid") or "")
            self._selected_notice = None
        else:
            self._selected_notice = payload
            self._selected_library_item = None
            eid = str(payload.get("eid") or "")
            if eid:
                self.key = eid
        self._render_inspector()

    def _render_inspector(self) -> None:
        # Library item view
        if self.tab == "library" and self._selected_library_item is not None:
            item = self._selected_library_item
            self.status_pill.setText(str(item.get("grade_label") or ""))
            self.series_lbl.setText(str(item.get("series") or ""))
            self.custom_folder_btn.setVisible(False)
            self.title_lbl.setText(str(item.get("title") or ""))
            self.cast_lbl.setText(
                f"{item.get('camera_label', '')} · {item.get('quality_label', '')} · {item.get('size_label', '')}"
            )
            self.time_lbl.setText(str(item.get("created_at") or ""))
            self.multi_cam_lbl.setVisible(False)
            self.desc_edit.setPlainText(str(item.get("note") or "成片已就绪，可直接点击下方按钮播放或打开所在文件夹。"))
            self.booking_group.setVisible(False)
            self.artifact_box.setVisible(False)
            self.watch_btn.setVisible(False)
            fp = str(item.get("file_path") or "")
            self.open_video_btn.setVisible(bool(fp))
            self.open_folder_btn.setVisible(bool(fp))
            self.book_btn.setVisible(False)
            self.cancel_btn.setVisible(False)
            return

        # Notice view without episode
        if self.tab == "notices" and self._selected_notice is not None and not self._selected_notice.get("eid"):
            n = self._selected_notice
            self.status_pill.setText("已读" if n.get("read") else "未读")
            self.series_lbl.setText("系统通知")
            self.custom_folder_btn.setVisible(False)
            self.title_lbl.setText(str(n.get("title") or ""))
            self.cast_lbl.setText("")
            self.time_lbl.setText(str(n.get("created_at") or ""))
            self.multi_cam_lbl.setVisible(False)
            self.desc_edit.setPlainText(str(n.get("body") or ""))
            self.booking_group.setVisible(False)
            self.artifact_box.setVisible(False)
            self.watch_btn.setVisible(False)
            self.open_video_btn.setVisible(False)
            self.open_folder_btn.setVisible(False)
            self.book_btn.setVisible(False)
            self.cancel_btn.setVisible(False)
            return

        ep = self.backend.get_episode(self.key) if self.key else None
        if ep is None:
            self.status_pill.setText("")
            self.series_lbl.setText("")
            self.custom_folder_btn.setVisible(False)
            self.title_lbl.setText("请选择左侧节目")
            self.cast_lbl.setText("")
            self.time_lbl.setText("")
            self.multi_cam_lbl.setVisible(False)
            self.desc_edit.clear()
            self.booking_group.setVisible(False)
            self.artifact_box.setVisible(False)
            self.watch_btn.setVisible(False)
            self.open_video_btn.setVisible(False)
            self.open_folder_btn.setVisible(False)
            self.book_btn.setVisible(False)
            self.cancel_btn.setVisible(False)
            return

        ep_jobs = self.backend.jobs_for_episode(self.key)
        ep_arts = [
            a for a in self.backend.list_library_items() if str(a.get("eid") or "") == self.key
        ]
        self.status_pill.setText(_episode_status_text(ep, ep_jobs, ep_arts))
        self.series_lbl.setText(str(ep.get("series") or "单期节目"))
        self.custom_folder_btn.setVisible(bool(ep.get("program_id")))
        self.title_lbl.setText(str(ep.get("title") or ""))
        self.cast_lbl.setText(f"出演：{_episode_cast_name(ep) or '未知'}")
        local_t, jst_t = _format_local_and_jst(ep.get("start_ts"))
        self.time_lbl.setText(f"本地 {local_t}  ·  {jst_t}" if jst_t else local_t)

        cameras = list(ep.get("cameras") or ["main"])
        if len(cameras) > 1:
            self.multi_cam_lbl.setText("该场次提供多机位，可在下方选择「双机位（主+副）」。")
            self.multi_cam_lbl.setVisible(True)
        else:
            self.multi_cam_lbl.setVisible(False)

        self.desc_edit.setPlainText(str(ep.get("description") or "暂无简介。"))

        # Populate booking controls from existing active jobs if any
        active_jobs = [
            j for j in ep_jobs if j.get("state") in ("BOOKED", "RUNNING", "HEALING_WAIT", "INTERRUPTED")
        ]
        booked_jobs = [j for j in active_jobs if j.get("state") == "BOOKED"]
        locked_jobs = [j for j in active_jobs if j.get("state") in ("RUNNING", "HEALING_WAIT")]
        fully_locked = bool(locked_jobs) and not booked_jobs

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
            self.important_chk.setChecked(any(bool(j.get("important")) for j in active_jobs))
            self.auto_replay_chk.setChecked(any(bool(j.get("auto_replay", True)) for j in active_jobs))
            q_ov = ref_job.get("quality_override")
            qi = self.quality_override_combo.findData(q_ov)
            self.quality_override_combo.setCurrentIndex(qi if qi >= 0 else 0)
            r_ov = ref_job.get("max_runtime_override")
            ri = self.runtime_override_combo.findData(r_ov)
            self.runtime_override_combo.setCurrentIndex(ri if ri >= 0 else 0)
            self.cancel_btn.setText(
                "停止录制" if any(j.get("state") == "RUNNING" for j in active_jobs) else "取消预约"
            )
            self.cancel_btn.setVisible(True)
        else:
            self.mode_box.setCurrentIndex(0)
            self.cancel_btn.setVisible(False)

        controls_enabled = not fully_locked
        self.mode_box.setEnabled(controls_enabled)
        self.cam_combo.setEnabled(controls_enabled)
        self.important_chk.setEnabled(controls_enabled)
        self.auto_replay_chk.setEnabled(controls_enabled)
        self.quality_override_combo.setEnabled(controls_enabled)
        self.runtime_override_combo.setEnabled(controls_enabled)
        self.book_btn.setEnabled(controls_enabled)
        if fully_locked:
            has_running = any(j.get("state") == "RUNNING" for j in locked_jobs)
            self.book_btn.setText(
                "录制进行中（不可修改）" if has_running else "等待回放补全（不可修改）"
            )
        elif active_jobs:
            self.book_btn.setText("保存设置")
        else:
            self.book_btn.setText("预约录制")
        self.book_btn.setVisible(True)

        # Live watch button
        live_streams = watch_bridge.episode_live_watch_streams(self, self.key)
        self.watch_btn.setVisible(bool(live_streams))

        # Direct open buttons for finished artifacts
        primary_art = self._best_artifact_for_episode(ep_arts)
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
        if not ep.get("is_live") and ep.get("has_archive"):
            return "vod"
        return "live"

    def _book_selected(self, _checked: bool = False) -> None:
        if not self.key:
            return
        ep = self.backend.get_episode(self.key)
        if ep is None:
            self.status.setText("未找到当前节目信息。")
            return
        cam_val = str(self.cam_combo.currentData() or "main")
        cameras = ("main", "secondary") if cam_val == "both" else (cam_val,)
        mode = self._resolve_booking_mode(ep)
        try:
            res = self.backend.update_episode_booking(
                self.key,
                cameras=cameras,
                mode=mode,
                important=self.important_chk.isChecked(),
                auto_replay=self.auto_replay_chk.isChecked(),
                quality_override=self.quality_override_combo.currentData(),
                max_runtime_override=self.runtime_override_combo.currentData(),
            )
        except Exception as exc:
            self.status.setText(f"预约失败：{exc}")
            return
        if isinstance(res, dict) and res.get("updated") is False:
            self.status.setText("任务已进入录制或补全阶段，无法修改预约设置。")
            self.render()
            return
        cancelled = list(res.get("cancelled") or []) if isinstance(res, dict) else []
        if cancelled:
            self.status.setText(f"已更新预约设置，并取消 {len(cancelled)} 项旧机位预约。")
        else:
            mode_lbl = "回放补录" if mode == "vod" else "直播录制"
            self.status.setText(f"已保存预约设置（{mode_lbl}）。")
        self.render()

    def _cancel_selected(self, _checked: bool = False) -> None:
        if not self.key:
            return
        jobs = self.backend.jobs_for_episode(self.key)
        cancelled = 0
        for j in jobs:
            if j.get("state") in ("BOOKED", "RUNNING", "HEALING_WAIT", "INTERRUPTED"):
                try:
                    if self.backend.cancel_job(str(j["job_id"])):
                        cancelled += 1
                except Exception as exc:
                    self.status.setText(f"取消失败：{exc}")
                    return
        self.status.setText(f"已取消 {cancelled} 项任务。" if cancelled else "没有可取消的任务。")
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
            self.status.setText("未找到对应的成片文件。")
            return
        if not p.exists():
            self.status.setText("未找到视频文件，可能已被移动或清理。")
            return
        if G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(p))) is False:
            self.status.setText("无法打开视频文件，请检查系统默认播放器。")

    def _open_selected_folder(self, _checked: bool = False) -> None:
        p = self._selected_artifact_path()
        if p is None:
            self.status.setText("未找到对应的成片目录。")
            return
        folder = p.parent
        if not folder.exists():
            self.status.setText("未找到成片所在文件夹。")
            return
        if G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(folder))) is False:
            self.status.setText("无法打开所在文件夹。")

    def _edit_custom_program_folder(self, _checked: bool = False) -> None:
        ep = self.backend.get_episode(self.key) if self.key else None
        if not ep or not ep.get("program_id"):
            return
        prog_id = str(ep["program_id"])
        text, ok = W.QInputDialog.getText(
            self,
            "自定义系列目录名",
            "留空则恢复使用默认系列名：",
            text=str(ep.get("series") or ""),
        )
        if not ok:
            return
        try:
            self.backend.set_custom_program_folder(prog_id, text.strip() or None)
            self.status.setText("已更新系列目录名。")
        except Exception as exc:
            self.status.setText(f"更新系列目录名失败：{exc}")
            return
        self.render()

    def _toggle_follow_current(self, _checked: bool = False) -> None:
        ep = self.backend.get_episode(self.key) if self.key else None
        if not ep:
            self.status.setText("请先选中一个节目。")
            return
        cast = _episode_cast_name(ep)
        if not cast:
            self.status.setText("当前节目无出演者信息。")
            return
        name = cast.split("・")[0].split("/")[0].strip()
        follows = list(self.backend.get_follows())
        if name in follows:
            self.backend.unfollow(name)
            self.status.setText(f"已取消关注：{name}")
        else:
            self.backend.follow(name)
            self.status.setText(f"已关注：{name}")
        self.render()

    def _mark_all_read(self, _checked: bool = False) -> None:
        try:
            count = self.backend.mark_all_notices_read()
            self.status.setText(f"已将 {count} 条通知标为已读。")
        except Exception as exc:
            self.status.setText(f"操作失败：{exc}")
            return
        self.render()

    def _refresh_schedule(self, _checked: bool = False) -> None:
        if self.offline:
            self.status.setText("离线预览模式不会联网刷新节目表。")
            return
        started = self.backend.refresh_schedule_async(enrich_public=True)
        self.status.setText("正在后台刷新节目表…" if started else "节目表正在刷新中。")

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
        watch_bridge.refresh_watch_snapshot(self)

        # Update Windows power hold state
        if self.power is not None:
            stay_awake = bool(self.backend.get_setting("stay_awake"))
            pending = self.backend.has_pending_work()
            try:
                self.power.apply(stay_awake and pending, None)
            except Exception as exc:
                LOG.warning("power.apply failed: %s", exc)

        if events:
            for ev in events:
                if ev.get("event") == "sync_done":
                    self.status.setText("节目表已更新。")
                elif ev.get("event") == "sync_error":
                    self.status.setText(f"刷新节目表失败：{ev.get('error', '')}")
            self.render()
        elif self.backend.active_streams():
            self._render_active_streams_bar(self.backend.active_streams())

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

    def closeEvent(self, event: G.QCloseEvent) -> None:
        if not self.offline and not self._quitting and self.tray is not None and self.tray.isVisible():
            self.hide()
            event.ignore()
            return
        self.shutdown_backend()
        event.accept()
        app = W.QApplication.instance()
        if app is not None:
            app.quit()
