"""V2 Fluent 3 dialogs: zero internal paths, human-readable actions."""

from __future__ import annotations

import logging
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from . import chrome, icons, services, theme, widgets
from .windows import set_startup, startup

LOG = logging.getLogger(__name__)

_QUALITY_LABELS: dict[str, str] = {
    "best": "最高画质（best）",
    "1080p": "1080p",
    "720p": "720p",
    "480p": "480p",
    "360p": "360p",
}


def _safe_parent(parent: object) -> W.QWidget | None:
    """Guard against QPushButton.clicked(bool) accidentally passing False as parent."""
    return parent if isinstance(parent, W.QWidget) else None


class _TaskSignalEmitter(C.QObject):
    finished = C.Signal(object, object)


class _DialogAsyncRunner(C.QObject):
    """Run blocking backend calls off the Qt UI thread with safe dialog-close cancellation."""

    def __init__(self, dlg: W.QDialog) -> None:
        super().__init__(dlg)
        self._cancelled = False
        self._active_count = 0
        dlg.finished.connect(self.cancel)
        dlg.destroyed.connect(self.cancel)

    def cancel(self, *_args: object) -> None:
        self._cancelled = True

    @property
    def busy(self) -> bool:
        return self._active_count > 0

    def start(
        self,
        work: Callable[[], Any],
        on_done: Callable[[Any, BaseException | None], None],
    ) -> None:
        self._active_count += 1
        done_called = False
        emitter = _TaskSignalEmitter(self)

        def _deliver(result: object, exc: object) -> None:
            nonlocal done_called
            if done_called:
                return
            done_called = True
            self._active_count = max(0, self._active_count - 1)
            try:
                emitter.deleteLater()
            except RuntimeError:
                pass
            if self._cancelled:
                return
            on_done(result, exc if isinstance(exc, BaseException) else None)

        emitter.finished.connect(_deliver, C.Qt.ConnectionType.QueuedConnection)

        def _run() -> None:
            res: object = None
            err: BaseException | None = None
            try:
                res = work()
            except BaseException as exc:
                err = exc
            if self._cancelled:
                return
            try:
                emitter.finished.emit(res, err)
            except RuntimeError:
                pass

        threading.Thread(target=_run, daemon=True, name="natslive-dialog-worker").start()


def _exec_dialog(dlg: W.QDialog) -> bool:
    try:
        return dlg.exec() == W.QDialog.Accepted
    finally:
        try:
            dlg.setParent(None)
            dlg.deleteLater()
        except RuntimeError:
            # WA_DeleteOnClose already destroyed the underlying C++ QDialog during exec().
            pass


def _info(parent: W.QWidget | None, title: str, text: str) -> None:
    dlg = widgets.build_message_dialog(
        _safe_parent(parent), title, text, severity="info", confirm_text="确定"
    )
    _exec_dialog(dlg)


def _warn(parent: W.QWidget | None, title: str, text: str) -> None:
    dlg = widgets.build_message_dialog(
        _safe_parent(parent), title, text, severity="warning", confirm_text="确定"
    )
    _exec_dialog(dlg)


def confirm_dialog(
    parent: W.QWidget | None,
    title: str,
    text: str,
    *,
    confirm_text: str = "确定",
    cancel_text: str = "取消",
    danger: bool = False,
) -> bool:
    dlg = widgets.build_message_dialog(
        _safe_parent(parent),
        title,
        text,
        severity="warning" if danger else "question",
        confirm_text=confirm_text,
        cancel_text=cancel_text,
        danger=danger,
    )
    return _exec_dialog(dlg)


def _ask(
    parent: W.QWidget | None,
    title: str,
    text: str,
    *,
    confirm_text: str = "确定",
    danger: bool = False,
) -> bool:
    return confirm_dialog(
        parent,
        title,
        text,
        confirm_text=confirm_text,
        cancel_text="取消",
        danger=danger,
    )


def prompt_text_dialog(
    parent: W.QWidget | None,
    title: str,
    prompt: str,
    *,
    initial_text: str = "",
    placeholder: str = "",
    confirm_text: str = "保存",
) -> tuple[str, bool]:
    dlg = widgets.build_input_dialog(
        _safe_parent(parent),
        title,
        prompt,
        initial_text=initial_text,
        placeholder=placeholder,
        confirm_text=confirm_text,
    )
    val_holder = [initial_text]

    def _capture() -> None:
        val_holder[0] = dlg.text_edit.text()  # type: ignore[attr-defined]

    dlg.accepted.connect(_capture)
    accepted = _exec_dialog(dlg)
    return val_holder[0], accepted


def _open_local_path(
    win,
    path: Path,
    label: str,
    *,
    dialog_parent: W.QWidget | None = None,
    ensure_dir: bool = False,
) -> bool:
    target = Path(path)
    if not target.exists():
        if ensure_dir:
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                msg = f"无法创建{label}：{exc}"
                win.status.setText(msg)
                if dialog_parent is not None:
                    _warn(dialog_parent, f"无法打开{label}", msg)
                return False
        else:
            msg = f"未找到{label}，文件可能已被移动或清理。"
            win.status.setText(msg)
            if dialog_parent is not None:
                _warn(dialog_parent, f"无法打开{label}", msg)
            return False
    ok = G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(target.resolve())))
    if ok is False:
        msg = f"无法打开{label}，请检查系统默认程序设置。"
        win.status.setText(msg)
        if dialog_parent is not None:
            _warn(dialog_parent, f"无法打开{label}", msg)
        return False
    return True


def _format_runtime_preset(seconds: int) -> str:
    sec = int(seconds)
    if sec % 3600 == 0:
        return f"{sec // 3600} 小时"
    if sec % 60 == 0:
        return f"{sec // 60} 分钟"
    return f"{sec} 秒"


def _copy_text_to_clipboard(text: str) -> bool:
    cb = W.QApplication.clipboard()
    if cb is None:
        return False
    cb.setText(text)
    return True


def _make_check_card(item: dict[str, object]) -> W.QFrame:
    status = str(item.get("status") or "warn").lower()
    if status == "ok":
        icon_name = "checkmark_circle"
        color_token = "st-success"
    elif status == "fail":
        icon_name = "dismiss_circle"
        color_token = "st-danger"
    else:
        icon_name = "warning"
        color_token = "st-warning"

    card = W.QFrame()
    card.setObjectName("card")
    card.setProperty("diag_check_card", True)
    lay = W.QHBoxLayout(card)
    lay.setContentsMargins(14, 12, 14, 12)
    lay.setSpacing(12)

    icon_lbl = W.QLabel()
    icon_lbl.setFixedSize(22, 22)
    icon_lbl.setPixmap(icons.pixmap(icon_name, 20, color=color_token))
    lay.addWidget(icon_lbl, 0, C.Qt.AlignTop)

    col = W.QVBoxLayout()
    col.setContentsMargins(0, 0, 0, 0)
    col.setSpacing(3)

    title_lbl = widgets.label(str(item.get("label") or ""), "subtitle")
    col.addWidget(title_lbl)

    summary_lbl = widgets.label(str(item.get("summary") or ""), "muted", wrap=True)
    col.addWidget(summary_lbl)

    hint_text = str(item.get("hint") or "").strip()
    if hint_text:
        hint_lbl = widgets.label(f"建议：{hint_text}", "tertiary", wrap=True)
        col.addWidget(hint_lbl)

    lay.addLayout(col, 1)
    return card


# ── 1. Settings Dialog (4 tabs) ───────────────────────────────────────────


def build_settings_dialog(win, parent: W.QWidget | None = None) -> W.QDialog:
    dlg = chrome.FramelessDialog(_safe_parent(parent), resizable=True)
    dlg.setAttribute(C.Qt.WidgetAttribute.WA_DeleteOnClose, True)
    dlg.setObjectName("settings_dialog")
    body_lay, footer_lay = widgets.build_dialog_chrome(
        dlg, "设置", preset="standard"
    )
    body_lay.setContentsMargins(0, 0, 0, 0)
    body_lay.setSpacing(0)

    settings = win.backend.get_all_settings()
    current_out_dir = str(win.backend.output_dir())

    split_row = W.QHBoxLayout()
    split_row.setContentsMargins(0, 0, 0, 0)
    split_row.setSpacing(0)

    nav = W.QFrame()
    nav.setObjectName("dialog_nav")
    nav.setFixedWidth(144)
    nav_lay = W.QVBoxLayout(nav)
    nav_lay.setContentsMargins(10, 14, 10, 14)
    nav_lay.setSpacing(4)

    pages = W.QStackedWidget()
    nav_buttons: list[W.QPushButton] = []

    def _select_page(idx: int) -> None:
        pages.setCurrentIndex(idx)
        for i, b in enumerate(nav_buttons):
            b.setChecked(i == idx)

    def _add_page(label_text: str, page: W.QWidget) -> None:
        idx = pages.addWidget(page)
        btn = W.QPushButton(label_text)
        btn.setObjectName("nav_item")
        btn.setCheckable(True)
        btn.setAutoExclusive(False)
        btn.setFocusPolicy(C.Qt.StrongFocus)
        btn.setCursor(C.Qt.PointingHandCursor)
        nav_lay.addWidget(btn)
        nav_buttons.append(btn)
        btn.clicked.connect(lambda _checked=False, i=idx: _select_page(i))

    # Page 0: 常规
    page_general = W.QWidget()
    g_lay = W.QVBoxLayout(page_general)
    g_lay.setContentsMargins(24, 20, 24, 20)
    g_lay.setSpacing(14)
    g_lay.addWidget(widgets.label("常规选项", "subtitle"))

    startup_chk = widgets.SwitchCheckBox("登录 Windows 时自动启动（后台托盘）")
    startup_init = False
    if not win.offline:
        try:
            startup_init = bool(startup())
        except Exception as exc:
            LOG.warning("startup() check failed: %s", exc)
    startup_chk.setChecked(startup_init)
    startup_chk.setEnabled(not win.offline)
    startup_chk.setObjectName("startup_chk")
    g_lay.addWidget(startup_chk)
    if win.offline:
        g_lay.addWidget(widgets.label("离线预览模式下禁用开机自启设置。", "tertiary"))

    stay_awake_chk = widgets.SwitchCheckBox("有待录任务时保持电脑唤醒")
    stay_awake_chk.setObjectName("stay_awake_chk")
    stay_awake_chk.setChecked(bool(settings.get("stay_awake", True)))
    stay_awake_chk.setEnabled(not win.offline)
    g_lay.addWidget(stay_awake_chk)
    if win.offline:
        g_lay.addWidget(widgets.label("离线预览模式下不控制系统休眠策略。", "tertiary"))

    g_lay.addWidget(widgets.Divider())
    theme_row = W.QHBoxLayout()
    theme_lbl = widgets.label("界面主题", "muted")
    theme_row.addWidget(theme_lbl)
    theme_row.addStretch()
    theme_combo = W.QComboBox()
    theme_combo.setObjectName("theme_combo")
    theme_combo.setAccessibleName("界面主题")
    theme_lbl.setBuddy(theme_combo)
    for text, value in (("跟随系统", "system"), ("浅色", "light"), ("深色", "dark")):
        theme_combo.addItem(text, value)
    cur_theme = str(settings.get("ui_theme") or "system")
    t_idx = theme_combo.findData(cur_theme)
    theme_combo.setCurrentIndex(t_idx if t_idx >= 0 else 0)
    theme_combo.setMinimumWidth(160)
    theme_row.addWidget(theme_combo)
    g_lay.addLayout(theme_row)

    close_row = W.QHBoxLayout()
    close_lbl = widgets.label("点击关闭按钮时", "muted")
    close_row.addWidget(close_lbl)
    close_row.addStretch()
    close_action_combo = W.QComboBox()
    close_action_combo.setObjectName("close_action_combo")
    close_action_combo.setAccessibleName("点击关闭按钮时")
    close_lbl.setBuddy(close_action_combo)
    for text, value in (
        ("每次询问", "ask"),
        ("最小化到系统托盘", "tray"),
        ("直接彻底退出", "quit"),
    ):
        close_action_combo.addItem(text, value)
    cur_close = str(settings.get("close_action") or "ask").strip().lower()
    ca_idx = close_action_combo.findData(cur_close)
    close_action_combo.setCurrentIndex(ca_idx if ca_idx >= 0 else 0)
    close_action_combo.setMinimumWidth(160)
    close_action_combo.setEnabled(not win.offline)
    close_row.addWidget(close_action_combo)
    g_lay.addLayout(close_row)

    g_lay.addWidget(widgets.Divider())
    g_lay.addWidget(widgets.label("网络代理", "subtitle"))

    proxy_mode_row = W.QHBoxLayout()
    proxy_mode_lbl = widgets.label("代理模式", "muted")
    proxy_mode_row.addWidget(proxy_mode_lbl)
    proxy_mode_row.addStretch()
    proxy_mode_combo = W.QComboBox()
    proxy_mode_combo.setObjectName("proxy_mode_combo")
    proxy_mode_combo.setAccessibleName("代理模式")
    proxy_mode_lbl.setBuddy(proxy_mode_combo)
    for text, value in (
        ("跟随系统代理（默认）", "system"),
        ("不使用代理（直连）", "none"),
        ("自定义代理", "custom"),
    ):
        proxy_mode_combo.addItem(text, value)
    cur_proxy_mode = str(settings.get("proxy_mode") or "system").strip().lower()
    pm_idx = proxy_mode_combo.findData(cur_proxy_mode)
    proxy_mode_combo.setCurrentIndex(pm_idx if pm_idx >= 0 else 0)
    proxy_mode_combo.setMinimumWidth(200)
    proxy_mode_row.addWidget(proxy_mode_combo)
    g_lay.addLayout(proxy_mode_row)

    proxy_url_wrap = W.QWidget()
    pu_lay = W.QVBoxLayout(proxy_url_wrap)
    pu_lay.setContentsMargins(0, 0, 0, 0)
    pu_lay.setSpacing(6)
    proxy_url_lbl = widgets.label("自定义代理地址", "muted")
    proxy_url_edit = W.QLineEdit(str(settings.get("proxy_url") or ""))
    proxy_url_edit.setObjectName("proxy_url_edit")
    proxy_url_edit.setAccessibleName("自定义代理地址")
    proxy_url_lbl.setBuddy(proxy_url_edit)
    proxy_url_edit.setPlaceholderText("例如 http://127.0.0.1:7890 或 http://user:pass@127.0.0.1:7890")
    pu_lay.addWidget(proxy_url_lbl)
    pu_lay.addWidget(proxy_url_edit)
    pu_lay.addWidget(
        widgets.label(
            "支持 http:// 或 https:// 代理，保存后立即对节目表、账号刷新与录制生效。",
            "tertiary",
            wrap=True,
        )
    )
    g_lay.addWidget(proxy_url_wrap)

    def _sync_proxy_url_visibility(_index: int = 0) -> None:
        is_custom = str(proxy_mode_combo.currentData() or "system") == "custom"
        proxy_url_wrap.setVisible(is_custom)
        proxy_url_edit.setVisible(is_custom)
        proxy_url_edit.setEnabled(is_custom)
        if not is_custom:
            widgets.set_field_invalid(proxy_url_edit, False)

    proxy_mode_combo.currentIndexChanged.connect(_sync_proxy_url_visibility)
    _sync_proxy_url_visibility()

    g_lay.addStretch()
    _add_page("常规", page_general)

    # Page 1: 录制
    page_record = W.QWidget()
    r_lay = W.QVBoxLayout(page_record)
    r_lay.setContentsMargins(24, 20, 24, 20)
    r_lay.setSpacing(12)
    r_lay.addWidget(widgets.label("录制与保存", "subtitle"))

    out_dir_lbl = widgets.label("成片保存目录", "muted")
    r_lay.addWidget(out_dir_lbl)
    dir_row = W.QHBoxLayout()
    out_dir_edit = W.QLineEdit(str(settings.get("output_dir") or current_out_dir))
    out_dir_edit.setObjectName("output_dir_edit")
    out_dir_edit.setAccessibleName("成片保存目录")
    out_dir_lbl.setBuddy(out_dir_edit)
    out_dir_edit.setPlaceholderText(current_out_dir)
    out_dir_edit.setCursorPosition(0)
    out_dir_edit.setToolTip(out_dir_edit.text().strip() or current_out_dir)
    out_dir_edit.textChanged.connect(
        lambda txt: out_dir_edit.setToolTip(txt.strip() or current_out_dir)
    )
    dir_row.addWidget(out_dir_edit, 1)

    def _browse_output_dir(_checked: bool = False) -> None:
        start_dir = out_dir_edit.text().strip() or current_out_dir
        chosen = W.QFileDialog.getExistingDirectory(dlg, "选择成片保存目录", start_dir)
        if chosen:
            out_dir_edit.setText(chosen)
            out_dir_edit.setCursorPosition(0)

    def _open_output_dir(_checked: bool = False) -> None:
        p = Path(out_dir_edit.text().strip() or current_out_dir)
        _open_local_path(win, p, "成片保存目录")

    dir_row.addWidget(widgets.button("选择文件夹…", _browse_output_dir))
    dir_row.addWidget(widgets.button("打开", _open_output_dir))
    r_lay.addLayout(dir_row)
    r_lay.addWidget(widgets.Divider())

    form = W.QFormLayout()
    form.setSpacing(10)
    form.setLabelAlignment(C.Qt.AlignLeft | C.Qt.AlignVCenter)

    quality_combo = W.QComboBox()
    quality_combo.setObjectName("quality_combo")
    quality_combo.setAccessibleName("默认录制画质")
    for q in services.QUALITY_CHOICES:
        quality_combo.addItem(_QUALITY_LABELS.get(q, q), q)
    cur_quality = str(settings.get("quality") or "best")
    q_idx = quality_combo.findData(cur_quality)
    quality_combo.setCurrentIndex(q_idx if q_idx >= 0 else 0)
    form.addRow("默认录制画质", quality_combo)

    default_camera_combo = W.QComboBox()
    default_camera_combo.setObjectName("default_camera_combo")
    default_camera_combo.setAccessibleName("默认录制机位")
    for cam_label, cam_val in widgets.BOOKING_CAMERA_OPTIONS:
        default_camera_combo.addItem(cam_label, cam_val)
    cur_def_cam = str(settings.get("default_camera") or "both").strip().lower()
    dc_idx = default_camera_combo.findData(cur_def_cam)
    default_camera_combo.setCurrentIndex(dc_idx if dc_idx >= 0 else 0)
    form.addRow("默认录制机位", default_camera_combo)

    runtime_wrap = W.QHBoxLayout()
    runtime_combo = W.QComboBox()
    runtime_combo.setObjectName("runtime_combo")
    runtime_combo.setAccessibleName("单场最长录制时长")
    for sec in services.RUNTIME_PRESETS_S:
        runtime_combo.addItem(_format_runtime_preset(sec), sec)
    runtime_combo.addItem("自定义秒数…", -1)
    runtime_spin = widgets.spinbox(
        60, 86400, int(settings.get("max_runtime_s") or 14400), suffix=" 秒", object_name="runtime_custom_spin"
    )
    runtime_spin.setAccessibleName("自定义最长录制秒数")
    cur_runtime = int(settings.get("max_runtime_s") or 14400)
    rt_idx = runtime_combo.findData(cur_runtime)
    if rt_idx >= 0:
        runtime_combo.setCurrentIndex(rt_idx)
        runtime_spin.setValue(cur_runtime)
        runtime_spin.setVisible(False)
    else:
        runtime_combo.setCurrentIndex(runtime_combo.count() - 1)
        runtime_spin.setValue(max(60, min(86400, cur_runtime)))
        runtime_spin.setVisible(True)

    def _on_runtime_changed(_index: int) -> None:
        val = runtime_combo.currentData()
        is_custom = val == -1
        runtime_spin.setVisible(is_custom)
        if not is_custom and isinstance(val, int):
            runtime_spin.setValue(val)

    runtime_combo.currentIndexChanged.connect(_on_runtime_changed)
    runtime_wrap.addWidget(runtime_combo, 1)
    runtime_wrap.addWidget(runtime_spin)
    form.addRow("单场最长录制时长", runtime_wrap)

    max_concurrent_spin = widgets.spinbox(
        1, 8, int(settings.get("max_concurrent") or 2), suffix=" 路", object_name="max_concurrent_spin"
    )
    form.addRow("最大同时录制路数", max_concurrent_spin)

    r_lay.addLayout(form)
    r_lay.addStretch()
    _add_page("录制", page_record)

    # Page 2: 高级
    page_adv = W.QWidget()
    a_lay = W.QVBoxLayout(page_adv)
    a_lay.setContentsMargins(24, 20, 24, 20)
    a_lay.setSpacing(12)
    a_lay.addWidget(widgets.label("封装与回放补全", "subtitle"))

    container_row = W.QHBoxLayout()
    container_lbl = widgets.label("成片封装格式", "muted")
    container_row.addWidget(container_lbl)
    container_row.addStretch()
    container_combo = W.QComboBox()
    container_combo.setObjectName("container_combo")
    container_combo.setAccessibleName("成片封装格式")
    container_lbl.setBuddy(container_combo)
    container_combo.addItem("MP4（单遍无损转封装，推荐）", "mp4")
    container_combo.addItem("TS（零拷贝原片）", "ts")
    cur_container = str(settings.get("container") or "mp4").lower()
    c_idx = container_combo.findData(cur_container)
    container_combo.setCurrentIndex(c_idx if c_idx >= 0 else 0)
    container_combo.setMinimumWidth(240)
    container_row.addWidget(container_combo)
    a_lay.addLayout(container_row)

    auto_vod_heal_chk = widgets.SwitchCheckBox(
        "直播含瑕疵或失败时自动等待回放无损补全"
    )
    auto_vod_heal_chk.setObjectName("auto_vod_heal_chk")
    auto_vod_heal_chk.setChecked(bool(settings.get("auto_vod_heal", True)))
    a_lay.addWidget(auto_vod_heal_chk)

    keep_live_chk = widgets.SwitchCheckBox("回放补全后保留直播原版")
    keep_live_chk.setObjectName("keep_live_chk")
    keep_live_chk.setChecked(bool(settings.get("keep_live_after_vod_heal", False)))
    a_lay.addWidget(keep_live_chk)

    a_lay.addWidget(widgets.Divider())
    a_lay.addWidget(widgets.label("下载并发调节（高级）", "subtitle"))
    adv_form = W.QFormLayout()
    adv_form.setSpacing(10)
    adv_form.setLabelAlignment(C.Qt.AlignLeft | C.Qt.AlignVCenter)

    segment_threads_spin = widgets.spinbox(
        1, 10, int(settings.get("segment_threads") or 4), suffix=" 线程", object_name="segment_threads_spin"
    )
    adv_form.addRow("直播下载并发数（1–10）", segment_threads_spin)

    vod_segment_threads_spin = widgets.spinbox(
        1, 32, int(settings.get("vod_segment_threads") or 16), suffix=" 线程", object_name="vod_segment_threads_spin"
    )
    adv_form.addRow("回放补录下载并发数（1–32）", vod_segment_threads_spin)
    a_lay.addLayout(adv_form)

    a_lay.addWidget(
        widgets.label(
            "注：若检测到回放画质明显低于直播，系统始终自动保留两份并提醒",
            "tertiary",
            wrap=True,
        )
    )

    a_lay.addWidget(widgets.Divider())
    ffmpeg_lbl = widgets.label("自定义 FFmpeg 路径（可选）", "muted")
    a_lay.addWidget(ffmpeg_lbl)
    ff_row = W.QHBoxLayout()
    ffmpeg_edit = W.QLineEdit(str(settings.get("ffmpeg_path") or ""))
    ffmpeg_edit.setObjectName("ffmpeg_edit")
    ffmpeg_edit.setAccessibleName("自定义 FFmpeg 路径")
    ffmpeg_lbl.setBuddy(ffmpeg_edit)
    ffmpeg_edit.setPlaceholderText("留空自动发现系统或内置 FFmpeg")
    ff_row.addWidget(ffmpeg_edit, 1)

    def _browse_ffmpeg(_checked: bool = False) -> None:
        chosen, _ = W.QFileDialog.getOpenFileName(
            dlg,
            "选择 FFmpeg 可执行文件",
            ffmpeg_edit.text().strip(),
            "可执行文件 (*.exe);;所有文件 (*)",
        )
        if chosen:
            ffmpeg_edit.setText(chosen)

    ff_row.addWidget(widgets.button("浏览…", _browse_ffmpeg))
    a_lay.addLayout(ff_row)
    a_lay.addStretch()
    _add_page("高级", page_adv)

    # Page 3: 关注
    page_follows = W.QWidget()
    f_lay = W.QVBoxLayout(page_follows)
    f_lay.setContentsMargins(24, 20, 24, 20)
    f_lay.setSpacing(10)
    f_lay.addWidget(widgets.label("已关注出演者", "subtitle"))
    follows_list = W.QListWidget()
    follows_list.setObjectName("follows_list")
    follows_list.setAccessibleName("已关注出演者")
    pending_follows = list(settings.get("follows") or [])
    for name in pending_follows:
        follows_list.addItem(str(name))
    f_lay.addWidget(follows_list, 1)

    def _remove_selected_follow(_checked: bool = False) -> None:
        row = follows_list.currentRow()
        if row >= 0:
            follows_list.takeItem(row)

    f_btn_row = W.QHBoxLayout()
    f_btn_row.addStretch()
    f_btn_row.addWidget(widgets.button("移除选中", _remove_selected_follow))
    f_lay.addLayout(f_btn_row)
    _add_page("关注", page_follows)

    nav_lay.addStretch()
    if nav_buttons:
        _select_page(0)

    split_row.addWidget(nav)
    split_row.addWidget(pages, 1)
    body_lay.addLayout(split_row, 1)

    def _save(_checked: bool = False) -> None:
        widgets.set_field_invalid(out_dir_edit, False)
        widgets.set_field_invalid(proxy_url_edit, False)
        settings_feedback.clear_feedback()
        proxy_mode_val = str(proxy_mode_combo.currentData() or "system").strip().lower()
        proxy_url_raw = proxy_url_edit.text().strip()
        if proxy_mode_val == "custom":
            if not proxy_url_raw:
                _select_page(0)
                widgets.set_field_invalid(proxy_url_edit, True)
                settings_feedback.set_feedback(
                    "自定义代理模式下请填写代理地址（例如 http://127.0.0.1:7890）。", "error"
                )
                return
            try:
                services.normalize_proxy_url(proxy_url_raw)
            except Exception as exc:
                _select_page(0)
                widgets.set_field_invalid(proxy_url_edit, True)
                uerr = services.humanize_error(exc)
                settings_feedback.set_feedback(
                    f"代理地址格式无效：{uerr.summary}", "error", tooltip=uerr.detail
                )
                return
        elif proxy_url_raw:
            try:
                services.normalize_proxy_url(proxy_url_raw)
            except Exception:
                proxy_url_raw = ""
        out_dir_raw = out_dir_edit.text().strip()
        if out_dir_raw:
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in out_dir_raw):
                _select_page(1)
                widgets.set_field_invalid(out_dir_edit, True)
                settings_feedback.set_feedback(
                    "成片保存目录包含非法控制字符，请重新选择。", "error"
                )
                return
            try:
                is_abs = Path(out_dir_raw).expanduser().is_absolute()
            except (OSError, ValueError):
                is_abs = False
            if not is_abs:
                _select_page(1)
                widgets.set_field_invalid(out_dir_edit, True)
                settings_feedback.set_feedback(
                    "成片保存目录必须是绝对路径，请重新选择或填写完整路径。", "error"
                )
                return
        rt_data = runtime_combo.currentData()
        max_rt = int(runtime_spin.value()) if rt_data == -1 else int(rt_data)
        new_follows = [
            follows_list.item(i).text().strip()
            for i in range(follows_list.count())
            if follows_list.item(i).text().strip()
        ]
        new_theme = str(theme_combo.currentData() or "system")
        updates: dict[str, object] = {
            "stay_awake": bool(stay_awake_chk.isChecked()),
            "ui_theme": new_theme,
            "close_action": str(close_action_combo.currentData() or "ask"),
            "output_dir": out_dir_raw,
            "quality": str(quality_combo.currentData() or "best"),
            "default_camera": str(default_camera_combo.currentData() or "both"),
            "max_runtime_s": max_rt,
            "max_concurrent": int(max_concurrent_spin.value()),
            "segment_threads": int(segment_threads_spin.value()),
            "vod_segment_threads": int(vod_segment_threads_spin.value()),
            "container": str(container_combo.currentData() or "mp4"),
            "auto_vod_heal": bool(auto_vod_heal_chk.isChecked()),
            "keep_live_after_vod_heal": bool(keep_live_chk.isChecked()),
            "ffmpeg_path": ffmpeg_edit.text().strip(),
            "proxy_mode": proxy_mode_val,
            "proxy_url": proxy_url_raw,
            "follows": new_follows,
        }
        try:
            win.backend.update_settings(updates)
        except Exception as exc:
            uerr = services.humanize_error(exc)
            settings_feedback.set_feedback(
                f"无法保存设置：{uerr.summary}", "error", tooltip=uerr.detail
            )
            return

        if not win.offline and startup_chk.isChecked() != startup_init:
            try:
                set_startup(startup_chk.isChecked())
            except Exception as exc:
                uerr = services.humanize_error(exc)
                _warn(dlg, "开机自启设置失败", f"其他设置已保存，但开机自启更新失败：{uerr.summary}")

        theme.apply_theme(W.QApplication.instance(), new_theme)
        if hasattr(win, "refresh_theme"):
            win.refresh_theme()
        if hasattr(win, "set_status"):
            win.set_status("设置已保存", level="success")
        else:
            win.status.setText("设置已保存")
        win.render()
        dlg.accept()

    settings_feedback = widgets.FieldFeedbackLabel()
    settings_feedback.setObjectName("settings_feedback_lbl")
    out_dir_edit.textChanged.connect(
        lambda _t: (
            widgets.set_field_invalid(out_dir_edit, False),
            settings_feedback.clear_feedback(),
        )
    )
    proxy_url_edit.textChanged.connect(
        lambda _t: (
            widgets.set_field_invalid(proxy_url_edit, False),
            settings_feedback.clear_feedback(),
        )
    )
    footer_lay.addWidget(settings_feedback, 1)
    footer_lay.addWidget(widgets.button("取消", dlg.reject))
    save_btn = widgets.button("保存", _save, "primary")
    save_btn.setObjectName("primary")
    save_btn.setProperty("action_id", "settings_save")
    save_btn.setDefault(True)
    out_dir_edit.returnPressed.connect(_save)
    proxy_url_edit.returnPressed.connect(_save)
    ffmpeg_edit.returnPressed.connect(_save)
    footer_lay.addWidget(save_btn)

    # Expose key widgets for tests and callers
    dlg.nav_buttons = nav_buttons  # type: ignore[attr-defined]
    dlg.pages = pages  # type: ignore[attr-defined]
    dlg.out_dir_edit = out_dir_edit  # type: ignore[attr-defined]
    dlg.quality_combo = quality_combo  # type: ignore[attr-defined]
    dlg.default_camera_combo = default_camera_combo  # type: ignore[attr-defined]
    dlg.runtime_combo = runtime_combo  # type: ignore[attr-defined]
    dlg.msg_lbl = settings_feedback  # type: ignore[attr-defined]
    dlg.runtime_spin = runtime_spin  # type: ignore[attr-defined]
    dlg.max_concurrent_spin = max_concurrent_spin  # type: ignore[attr-defined]
    dlg.segment_threads_spin = segment_threads_spin  # type: ignore[attr-defined]
    dlg.vod_segment_threads_spin = vod_segment_threads_spin  # type: ignore[attr-defined]
    dlg.container_combo = container_combo  # type: ignore[attr-defined]
    dlg.auto_vod_heal_chk = auto_vod_heal_chk  # type: ignore[attr-defined]
    dlg.keep_live_chk = keep_live_chk  # type: ignore[attr-defined]
    dlg.ffmpeg_edit = ffmpeg_edit  # type: ignore[attr-defined]
    dlg.proxy_mode_combo = proxy_mode_combo  # type: ignore[attr-defined]
    dlg.proxy_url_edit = proxy_url_edit  # type: ignore[attr-defined]
    dlg.theme_combo = theme_combo  # type: ignore[attr-defined]
    dlg.close_action_combo = close_action_combo  # type: ignore[attr-defined]
    dlg.stay_awake_chk = stay_awake_chk  # type: ignore[attr-defined]
    dlg.startup_chk = startup_chk  # type: ignore[attr-defined]
    dlg.follows_list = follows_list  # type: ignore[attr-defined]
    dlg.save_btn = save_btn  # type: ignore[attr-defined]
    return dlg


def settings_dialog(win, parent=None) -> bool:
    parent_w = _safe_parent(parent)
    dlg = build_settings_dialog(win, parent_w)
    return _exec_dialog(dlg)


# ── 2. Library & Safe Recycle Dialog ──────────────────────────────────────


def build_library_dialog(win, parent: W.QWidget | None = None) -> W.QDialog:
    dlg = chrome.FramelessDialog(_safe_parent(parent), resizable=True)
    dlg.setAttribute(C.Qt.WidgetAttribute.WA_DeleteOnClose, True)
    dlg.setObjectName("library_dialog")
    body_lay, footer_lay = widgets.build_dialog_chrome(
        dlg, "成片与存储", preset="standard"
    )

    current_dir = [win.backend.output_dir()]

    summary_card = W.QFrame()
    summary_card.setObjectName("card")
    sc_lay = W.QVBoxLayout(summary_card)
    sc_lay.setContentsMargins(16, 12, 16, 12)
    sc_lay.setSpacing(8)

    dir_lbl = widgets.ElidedLabel("subtitle", elide_mode=C.Qt.ElideMiddle)
    dir_lbl.setTextInteractionFlags(C.Qt.TextSelectableByMouse)

    def _refresh_dir_label() -> None:
        full_text = str(current_dir[0])
        dir_lbl.set_elided_text(full_text, prefix="成片保存目录：", tooltip=full_text)

    _refresh_dir_label()
    sc_lay.addWidget(dir_lbl)

    sc_bottom = W.QHBoxLayout()
    sc_bottom.setContentsMargins(0, 0, 0, 0)
    sc_bottom.setSpacing(10)
    summary_lbl = widgets.label("", "muted")
    summary_lbl.setObjectName("library_summary_lbl")
    sc_bottom.addWidget(summary_lbl, 1)

    def _change_output_dir(_checked: bool = False) -> None:
        chosen = W.QFileDialog.getExistingDirectory(
            dlg, "选择新的成片保存目录", str(current_dir[0])
        )
        if not chosen:
            return
        raw_chosen = str(chosen).strip()
        if not raw_chosen or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_chosen):
            _warn(dlg, "更改目录失败", "所选路径包含非法字符，请重新选择有效的文件夹。")
            return
        try:
            cand_path = Path(raw_chosen).expanduser()
            is_valid_dir = cand_path.is_absolute() and cand_path.resolve().is_dir()
        except OSError:
            is_valid_dir = False
        if not is_valid_dir:
            _warn(dlg, "更改目录失败", "所选路径不是有效的已存在文件夹，请重新选择。")
            return
        try:
            win.backend.update_settings({"output_dir": str(cand_path.resolve())})
        except Exception as exc:
            uerr = services.humanize_error(exc)
            _warn(dlg, "更改目录失败", f"{uerr.summary}。{uerr.suggestion}")
            return
        current_dir[0] = win.backend.output_dir()
        _refresh_dir_label()
        _populate()
        win.render()
        if hasattr(win, "set_status"):
            win.set_status("已更新成片保存目录", level="success")

    change_dir_btn = widgets.button("更改目录…", _change_output_dir)
    change_dir_btn.setObjectName("library_change_dir_btn")
    sc_bottom.addWidget(change_dir_btn)

    open_root_btn = widgets.button(
        "打开成片目录",
        lambda _checked=False: _open_local_path(
            win, current_dir[0], "成片目录", dialog_parent=dlg, ensure_dir=True
        ),
    )
    sc_bottom.addWidget(open_root_btn)
    sc_lay.addLayout(sc_bottom)
    body_lay.addWidget(summary_card)

    items_list = W.QListWidget()
    items_list.setObjectName("library_items_list")
    body_lay.addWidget(items_list, 1)

    empty_hint = widgets.label("暂无已生成的成片记录。", "tertiary")
    empty_hint.setAlignment(C.Qt.AlignCenter)
    body_lay.addWidget(empty_hint)

    def _populate() -> None:
        items_list.clear()
        items = win.backend.list_library_items()
        total_bytes = sum(int(i.get("bytes") or 0) for i in items)
        free_text = "未知"
        try:
            probe = current_dir[0] if current_dir[0].exists() else current_dir[0].parent
            if probe.exists():
                free_text = services.format_bytes(shutil.disk_usage(probe).free)
        except OSError:
            free_text = "未知"
        summary_lbl.setText(
            f"成片总数：{len(items)} · 总占用：{services.format_bytes(total_bytes)} · 磁盘剩余：{free_text}"
        )
        empty_hint.setVisible(not items)
        for item in items:
            line = (
                f"[{item['series']}] {item['title']} · {item['camera_label']} · "
                f"{item['grade_label']} · {item['quality_label']} · {item['size_label']}"
            )
            lw_item = W.QListWidgetItem(line)
            lw_item.setData(C.Qt.UserRole, item)
            items_list.addItem(lw_item)
        if items_list.count() > 0:
            items_list.setCurrentRow(0)
        _sync_buttons()

    def _selected_item() -> dict[str, object] | None:
        cur = items_list.currentItem()
        if cur is None:
            return None
        data = cur.data(C.Qt.UserRole)
        return data if isinstance(data, dict) else None

    def _play_selected(_checked: bool = False) -> None:
        item = _selected_item()
        if not item:
            return
        fp = str(item.get("file_path") or "")
        if fp:
            _open_local_path(win, Path(fp), "视频文件", dialog_parent=dlg)

    def _open_selected_folder(_checked: bool = False) -> None:
        item = _selected_item()
        if not item:
            return
        fp = str(item.get("file_path") or "")
        if fp:
            _open_local_path(win, Path(fp).parent, "所在文件夹", dialog_parent=dlg)

    def _recycle_selected(_checked: bool = False) -> None:
        item = _selected_item()
        if not item:
            return
        art_id = str(item.get("artifact_id") or "")
        title = str(item.get("title") or "")
        if not _ask(
            dlg,
            "移入回收站",
            f"确定将「{title}」移入系统回收站吗？",
            confirm_text="移入回收站",
            danger=True,
        ):
            return
        try:
            win.backend.recycle_artifact(art_id)
        except Exception as exc:
            uerr = services.humanize_error(exc)
            _warn(dlg, "移入回收站失败", f"{uerr.summary}。{uerr.suggestion}")
            if hasattr(win, "set_status"):
                win.set_status(f"移入回收站失败：{uerr.summary}", level="error")
            else:
                win.status.setText(f"移入回收站失败：{uerr.summary}")
            return
        if hasattr(win, "set_status"):
            win.set_status(f"已将「{title}」移入回收站", level="success")
        else:
            win.status.setText(f"已将「{title}」移入回收站")
        _populate()
        win.render()

    play_btn = widgets.button("播放视频", _play_selected, "primary")
    folder_btn = widgets.button("打开所在文件夹", _open_selected_folder)
    recycle_btn = widgets.button("移入回收站", _recycle_selected, "danger")
    refresh_btn = widgets.button("刷新", lambda _checked=False: _populate())
    close_btn = widgets.button("关闭", dlg.accept)

    def _sync_buttons(*_args) -> None:
        item = _selected_item()
        has_sel = item is not None
        play_btn.setEnabled(has_sel)
        folder_btn.setEnabled(has_sel)
        recycle_btn.setEnabled(has_sel and not bool(item.get("is_active_job")))

    items_list.currentRowChanged.connect(_sync_buttons)
    items_list.itemDoubleClicked.connect(lambda _item: _play_selected())

    footer_lay.addWidget(play_btn)
    footer_lay.addWidget(folder_btn)
    footer_lay.addWidget(recycle_btn)
    footer_lay.addStretch()
    footer_lay.addWidget(refresh_btn)
    footer_lay.addWidget(close_btn)

    _populate()

    dlg.summary_lbl = summary_lbl  # type: ignore[attr-defined]
    dlg.items_list = items_list  # type: ignore[attr-defined]
    dlg.play_btn = play_btn  # type: ignore[attr-defined]
    dlg.folder_btn = folder_btn  # type: ignore[attr-defined]
    dlg.recycle_btn = recycle_btn  # type: ignore[attr-defined]
    dlg.open_root_btn = open_root_btn  # type: ignore[attr-defined]
    dlg.change_dir_btn = change_dir_btn  # type: ignore[attr-defined]
    dlg.dir_lbl = dir_lbl  # type: ignore[attr-defined]
    return dlg


def library_dialog(win, parent=None) -> bool:
    parent_w = _safe_parent(parent)
    if win.offline:
        _info(parent_w, "成片与存储", "当前为离线预览模式，无法管理真实成片文件。")
        return False
    dlg = build_library_dialog(win, parent_w)
    return _exec_dialog(dlg)


# ── 3. Diagnostics Dialog (cards + collapsed tech drawer) ─────────────────


def build_diagnostics_dialog(win, parent: W.QWidget | None = None) -> W.QDialog:
    dlg = chrome.FramelessDialog(_safe_parent(parent), resizable=True)
    dlg.setAttribute(C.Qt.WidgetAttribute.WA_DeleteOnClose, True)
    dlg.setObjectName("diagnostics_dialog")
    body_lay, footer_lay = widgets.build_dialog_chrome(
        dlg, "环境自检", preset="standard"
    )
    runner = _DialogAsyncRunner(dlg)

    scroll = W.QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(W.QFrame.NoFrame)
    scroll.setHorizontalScrollBarPolicy(C.Qt.ScrollBarAlwaysOff)
    content = W.QWidget()
    content_lay = W.QVBoxLayout(content)
    content_lay.setContentsMargins(0, 0, 4, 16)
    content_lay.setSpacing(12)

    banner = W.QFrame()
    banner.setObjectName("info_banner")
    banner.setSizePolicy(W.QSizePolicy.Expanding, W.QSizePolicy.Minimum)
    b_lay = W.QVBoxLayout(banner)
    b_lay.setContentsMargins(16, 12, 16, 12)
    b_lay.setSpacing(2)
    banner_title = widgets.label("自检结论：正在检测…", "subtitle")
    banner_desc = widgets.label(
        "正在检查账号凭据、FFmpeg、输出目录与本地记录，请稍候…", "muted", wrap=True
    )
    b_lay.addWidget(banner_title)
    b_lay.addWidget(banner_desc)
    content_lay.addWidget(banner)

    cards_host = W.QWidget()
    cards_lay = W.QVBoxLayout(cards_host)
    cards_lay.setContentsMargins(0, 0, 0, 0)
    cards_lay.setSpacing(12)
    content_lay.addWidget(cards_host)

    tech_toggle = W.QPushButton("展开技术详情 ▸")
    tech_toggle.setObjectName("advanced_toggle")
    tech_toggle.setCursor(C.Qt.PointingHandCursor)
    tech_toggle.setEnabled(False)
    content_lay.addWidget(tech_toggle)

    tech_box = W.QPlainTextEdit()
    tech_box.setObjectName("diag_tech_box")
    tech_box.setReadOnly(True)
    tech_box.setLineWrapMode(W.QPlainTextEdit.NoWrap)
    tech_box.setPlainText("")
    # Single-scrollbar hygiene (P1-9): disable inner vertical scrollbar and expand to full
    # document height with no hard cap so long reports remain 100% reachable via outer scroll.
    tech_box.setVerticalScrollBarPolicy(C.Qt.ScrollBarAlwaysOff)
    tech_box.setHorizontalScrollBarPolicy(C.Qt.ScrollBarAsNeeded)
    tech_box.setSizePolicy(W.QSizePolicy.Expanding, W.QSizePolicy.Fixed)
    tech_box.setVisible(False)
    content_lay.addWidget(tech_box)

    content_lay.addStretch()
    scroll.setWidget(content)
    body_lay.addWidget(scroll, 1)

    cards: list[W.QFrame] = []
    bundle_holder: list[str] = [""]

    def _toggle_tech(_checked: bool = False) -> None:
        show = not tech_box.isVisible()
        tech_box.setVisible(show)
        tech_toggle.setText("收起技术详情 ▾" if show else "展开技术详情 ▸")
        if show:
            C.QTimer.singleShot(
                0, lambda: scroll.ensureWidgetVisible(tech_box, 0, 16)
            )

    tech_toggle.clicked.connect(_toggle_tech)

    copy_status_lbl = widgets.FieldFeedbackLabel()
    copy_status_lbl.setObjectName("diag_copy_feedback")
    copy_clear_timer = C.QTimer(dlg)
    copy_clear_timer.setSingleShot(True)
    copy_clear_timer.setInterval(2500)
    copy_clear_timer.timeout.connect(copy_status_lbl.clear_feedback)

    def _copy_report(_checked: bool = False) -> None:
        if _copy_text_to_clipboard(bundle_holder[0]):
            copy_status_lbl.set_feedback("已复制排障报告", "success")
            copy_clear_timer.start()
            if hasattr(win, "set_status"):
                win.set_status("已复制脱敏排障报告到剪贴板", level="success")
            else:
                win.status.setText("已复制脱敏排障报告到剪贴板")
        else:
            copy_status_lbl.set_feedback("剪贴板不可用", "warning")
            copy_clear_timer.start()

    copy_btn = widgets.button("复制排障报告", _copy_report)
    copy_btn.setEnabled(False)

    footer_lay.addWidget(
        widgets.button("打开账号接入…", lambda _checked=False: auth_setup_dialog(win, dlg))
    )
    footer_lay.addWidget(copy_btn)
    footer_lay.addWidget(copy_status_lbl, 1)
    footer_lay.addWidget(widgets.button("关闭", dlg.accept, "primary"))

    dlg.check_cards = cards  # type: ignore[attr-defined]
    dlg.scroll_area = scroll  # type: ignore[attr-defined]
    dlg.tech_toggle = tech_toggle  # type: ignore[attr-defined]
    dlg.tech_box = tech_box  # type: ignore[attr-defined]
    dlg.copy_status_lbl = copy_status_lbl  # type: ignore[attr-defined]
    dlg.copy_btn = copy_btn  # type: ignore[attr-defined]
    dlg.report = None  # type: ignore[attr-defined]
    dlg._async_runner = runner  # type: ignore[attr-defined]
    dlg.is_busy = lambda: runner.busy  # type: ignore[attr-defined]

    def _apply_report(report: object, exc: BaseException | None) -> None:
        while cards_lay.count():
            child = cards_lay.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
        cards.clear()

        if exc is not None or not isinstance(report, dict):
            uerr = services.humanize_error(exc or "diagnostics failed")
            banner.setProperty("accent", "")
            banner.style().unpolish(banner)
            banner.style().polish(banner)
            banner_title.setText("自检结论：检测失败")
            banner_desc.setText(f"{uerr.summary}。{uerr.suggestion}" if uerr.suggestion else uerr.summary)
            bundle_text = uerr.detail or uerr.summary
            bundle_holder[0] = bundle_text
            tech_box.setPlainText(bundle_text)
            block_count = max(6, tech_box.document().blockCount())
            line_h = max(18, tech_box.fontMetrics().lineSpacing())
            tech_box.setFixedHeight(block_count * line_h + 42)
            tech_toggle.setEnabled(True)
            copy_btn.setEnabled(True)
            dlg.report = {"ok": False, "checks": [], "bundle": bundle_text}  # type: ignore[attr-defined]
            return

        try:
            checks = list(report.get("checks") or [])
            bundle = str(report.get("bundle") or "")
            bundle_holder[0] = bundle
            has_fail = any(str(c.get("status") or "").lower() == "fail" for c in checks)
            has_warn = any(str(c.get("status") or "").lower() == "warn" for c in checks)
            # Hide internal technical runtime check ("database") from primary cards when healthy;
            # full technical metrics always remain inside the collapsed technical details & bundle.
            visible_checks = [
                c
                for c in checks
                if str(c.get("key") or "") != "database"
                or str(c.get("status") or "").lower() != "ok"
            ]
            if has_fail:
                verdict = "存在必选问题"
                verdict_desc = "请根据下方提示修复后重新检测。"
            elif has_warn:
                verdict = "受限"
                verdict_desc = "核心功能可运行，但部分选项需要注意。"
            else:
                verdict = "就绪"
                verdict_desc = "静态配置、本地记录读写与最近一次排期状态均正常，可以开始录制。"

            banner.setProperty("accent", "brand" if (not has_fail and not has_warn) else "")
            banner.style().unpolish(banner)
            banner.style().polish(banner)
            banner_title.setText(f"自检结论：{verdict}")
            banner_desc.setText(verdict_desc)

            for item in visible_checks:
                card = _make_check_card(item)
                card.setSizePolicy(W.QSizePolicy.Expanding, W.QSizePolicy.Minimum)
                cards.append(card)
                cards_lay.addWidget(card)

            tech_box.setPlainText(bundle)
            block_count = max(6, tech_box.document().blockCount())
            line_h = max(18, tech_box.fontMetrics().lineSpacing())
            hbar_pad = 18
            tech_box.setFixedHeight(block_count * line_h + hbar_pad + 24)
            dlg.report = report  # type: ignore[attr-defined]
        except Exception as ui_exc:
            uerr = services.humanize_error(ui_exc)
            banner.setProperty("accent", "")
            banner.style().unpolish(banner)
            banner.style().polish(banner)
            banner_title.setText("自检结论：展示结果失败")
            banner_desc.setText(uerr.summary)
            bundle_holder[0] = uerr.detail or uerr.summary
            tech_box.setPlainText(bundle_holder[0])
            block_count = max(6, tech_box.document().blockCount())
            line_h = max(18, tech_box.fontMetrics().lineSpacing())
            tech_box.setFixedHeight(block_count * line_h + 42)
            dlg.report = {"ok": False, "checks": [], "bundle": bundle_holder[0]}  # type: ignore[attr-defined]
        finally:
            tech_toggle.setEnabled(True)
            copy_btn.setEnabled(True)

    run_diag_fn = win.backend.run_diagnostics
    runner.start(lambda: run_diag_fn(probe_write=True), _apply_report)
    return dlg


def diagnostics_dialog(win, parent=None) -> bool:
    parent_w = _safe_parent(parent)
    if win.offline:
        _info(parent_w, "环境自检", "当前为离线预览模式，未执行真实凭据、网络或磁盘探测。")
        return False
    dlg = build_diagnostics_dialog(win, parent_w)
    return _exec_dialog(dlg)


# ── 4. Auth Setup Dialog ──────────────────────────────────────────────────


def build_auth_setup_dialog(win, parent: W.QWidget | None = None) -> W.QDialog:
    dlg = chrome.FramelessDialog(_safe_parent(parent), resizable=True)
    dlg.setAttribute(C.Qt.WidgetAttribute.WA_DeleteOnClose, True)
    dlg.setObjectName("auth_setup_dialog")
    body_lay, footer_lay = widgets.build_dialog_chrome(
        dlg, "账号接入", preset="standard"
    )

    scroll = W.QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(W.QFrame.NoFrame)
    scroll.setHorizontalScrollBarPolicy(C.Qt.ScrollBarAlwaysOff)
    content = W.QWidget()
    c_lay = W.QVBoxLayout(content)
    c_lay.setContentsMargins(0, 0, 4, 8)
    c_lay.setSpacing(10)

    guide_card = W.QFrame()
    guide_card.setObjectName("info_banner")
    guide_card.setProperty("accent", "brand")
    g_lay = W.QVBoxLayout(guide_card)
    g_lay.setContentsMargins(14, 10, 14, 10)
    g_lay.setSpacing(4)
    g_lay.addWidget(widgets.label("三步完成账号接入", "subtitle"))
    g_lay.addWidget(
        widgets.label(
            "1. 点击下方「打开官网登录页」在浏览器完成 NATSLIVE 登录。\n"
            "2. 导入已保存的账号凭据文件，或将凭据内容粘贴到下方点击「自动识别」。\n"
            "3. 点击右下角「保存凭据」，即可同步节目表并开启自动录制。",
            "muted",
            wrap=True,
        )
    )
    c_lay.addWidget(guide_card)

    action_row = W.QHBoxLayout()
    action_row.setSpacing(8)
    login_btn = widgets.button(
        "打开官网登录页",
        lambda _checked=False: G.QDesktopServices.openUrl(
            C.QUrl(services.OFFICIAL_LOGIN_URL)
        ),
    )
    login_btn.setIcon(icons.icon("open_external", 14, color="text-secondary"))
    action_row.addWidget(login_btn)

    paste_edit = W.QPlainTextEdit()
    paste_edit.setObjectName("auth_paste_edit")
    paste_edit.setPlaceholderText("将账号凭据内容粘贴到这里，再点击下方「自动识别」…")
    paste_edit.setMaximumHeight(82)

    refresh_edit = W.QLineEdit()
    refresh_edit.setObjectName("auth_refresh_edit")
    refresh_edit.setEchoMode(W.QLineEdit.Password)
    refresh_row, refresh_toggle_btn = widgets.password_field_row(
        refresh_edit, accessible_label="显示或隐藏刷新凭据"
    )

    api_key_edit = W.QLineEdit()
    api_key_edit.setObjectName("auth_api_key_edit")
    api_key_edit.setEchoMode(W.QLineEdit.Password)
    api_key_row, api_key_toggle_btn = widgets.password_field_row(
        api_key_edit, accessible_label="显示或隐藏接口密钥"
    )

    # Pinned outside scroll area (directly above footer) so errors are never clipped.
    msg_lbl = widgets.FieldFeedbackLabel()
    msg_lbl.setObjectName("auth_msg_lbl")

    def _clear_invalid() -> None:
        widgets.set_field_invalid(refresh_edit, False)
        widgets.set_field_invalid(api_key_edit, False)

    refresh_edit.textChanged.connect(lambda _t: _clear_invalid())
    api_key_edit.textChanged.connect(lambda _t: _clear_invalid())

    manual_toggle = W.QPushButton("手动填写凭据（高级）▸")
    manual_toggle.setObjectName("advanced_toggle")
    manual_toggle.setCursor(C.Qt.PointingHandCursor)

    manual_panel = W.QFrame()
    manual_panel.setObjectName("advanced_panel")
    mp_lay = W.QVBoxLayout(manual_panel)
    mp_lay.setContentsMargins(12, 10, 12, 10)
    mp_lay.setSpacing(8)
    rt_lbl = widgets.label("刷新凭据（Refresh Token）", "muted")
    refresh_edit.setAccessibleName("刷新凭据（Refresh Token）")
    rt_lbl.setBuddy(refresh_edit)
    mp_lay.addWidget(rt_lbl)
    mp_lay.addWidget(refresh_row)
    ak_lbl = widgets.label("接口密钥（API Key）", "muted")
    api_key_edit.setAccessibleName("接口密钥（API Key）")
    ak_lbl.setBuddy(api_key_edit)
    mp_lay.addWidget(ak_lbl)
    mp_lay.addWidget(api_key_row)
    manual_panel.setVisible(False)

    def _set_manual_visible(show: bool) -> None:
        manual_panel.setVisible(show)
        manual_toggle.setText(
            "收起手动填写（高级）▾" if show else "手动填写凭据（高级）▸"
        )
        if show:
            C.QTimer.singleShot(
                0, lambda: scroll.ensureWidgetVisible(manual_panel, 0, 16)
            )

    manual_toggle.clicked.connect(
        lambda _checked=False: _set_manual_visible(not manual_panel.isVisible())
    )

    def _apply_parsed_auth(raw: str) -> bool:
        _clear_invalid()
        try:
            parsed = services.parse_auth_input(raw)
        except Exception as exc:
            uerr = services.humanize_error(exc)
            msg_lbl.set_feedback(f"识别失败：{uerr.summary}", "error", tooltip=uerr.detail)
            paste_edit.setFocus()
            return False
        if isinstance(parsed, tuple) and len(parsed) >= 2:
            rt, ak = parsed[0], parsed[1]
        elif isinstance(parsed, dict):
            rt = str(parsed.get("refresh_token") or "")
            ak = str(parsed.get("api_key") or "")
        else:
            _set_manual_visible(True)
            msg_lbl.set_feedback("未能自动识别凭据格式，请检查粘贴内容或在下方手动填写。", "warning")
            paste_edit.setFocus()
            return False
        if rt:
            refresh_edit.setText(str(rt))
        if ak:
            api_key_edit.setText(str(ak))
        if not rt or not ak:
            _set_manual_visible(True)
            msg_lbl.set_feedback("仅识别到部分凭据，请补全下方空缺项或检查粘贴内容。", "warning")
            return False
        paste_edit.clear()
        msg_lbl.set_feedback("已识别并填入凭据，粘贴区已自动清空；点击「保存凭据」即可。", "success")
        return True

    def _parse_paste(_checked: bool = False) -> None:
        raw = paste_edit.toPlainText().strip()
        if not raw:
            msg_lbl.set_feedback("请先粘贴凭据内容，或点击「导入凭据文件…」。", "warning")
            paste_edit.setFocus()
            return
        _apply_parsed_auth(raw)

    def _wipe_sensitive_fields(*_args: object) -> None:
        try:
            paste_edit.clear()
            refresh_edit.clear()
            api_key_edit.clear()
        except RuntimeError:
            pass

    dlg.finished.connect(_wipe_sensitive_fields)

    def _choose_json_file(_checked: bool = False) -> None:
        chosen, _ = W.QFileDialog.getOpenFileName(
            dlg,
            "选择本地账号凭据文件",
            "",
            "凭据文件 (*.json);;所有文件 (*)",
        )
        if not chosen:
            return
        paste_edit.clear()
        file_path = Path(chosen)
        try:
            if not file_path.is_file():
                msg_lbl.set_feedback("所选路径不是有效文件。", "error")
                return
            if file_path.stat().st_size > 1024 * 1024:
                msg_lbl.set_feedback("所选文件过大（超过 1 MB），请确认选择了正确的凭据文件。", "error")
                return
            content_text = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            msg_lbl.set_feedback("读取文件失败：文件格式无法识别，请确认选择了正确的凭据文件。", "error")
            return
        except Exception as exc:
            uerr = services.humanize_error(exc)
            msg_lbl.set_feedback(f"读取文件失败：{uerr.summary}", "error", tooltip=uerr.detail)
            return
        _apply_parsed_auth(content_text.strip())

    choose_file_btn = widgets.button("导入凭据文件…", _choose_json_file)
    choose_file_btn.setObjectName("auth_choose_file_btn")
    action_row.addWidget(choose_file_btn)
    action_row.addStretch()
    c_lay.addLayout(action_row)

    paste_lbl = widgets.label("或粘贴凭据内容自动识别", "muted")
    paste_edit.setAccessibleName("粘贴账号凭据内容")
    paste_lbl.setBuddy(paste_edit)
    c_lay.addWidget(paste_lbl)
    c_lay.addWidget(paste_edit)

    parse_row = W.QHBoxLayout()
    parse_btn = widgets.button("自动识别", _parse_paste)
    clear_paste_btn = widgets.button("清空", lambda _checked=False: paste_edit.clear(), "subtle")
    parse_row.addWidget(parse_btn)
    parse_row.addWidget(clear_paste_btn)
    parse_row.addStretch()
    c_lay.addLayout(parse_row)

    verify_chk = widgets.SwitchCheckBox("保存前在线检查账号是否有效")
    verify_chk.setChecked(True)
    c_lay.addWidget(verify_chk)

    c_lay.addWidget(manual_toggle)
    c_lay.addWidget(manual_panel)
    c_lay.addStretch()

    scroll.setWidget(content)
    body_lay.addWidget(scroll, 1)
    body_lay.addWidget(msg_lbl)

    runner = _DialogAsyncRunner(dlg)
    auth_committed = False

    def _set_auth_busy(busy: bool, *, verify: bool = True) -> None:
        for w in (
            save_btn,
            choose_file_btn,
            login_btn,
            parse_btn,
            clear_paste_btn,
            refresh_edit,
            api_key_edit,
            paste_edit,
            verify_chk,
        ):
            w.setEnabled(not busy)
        if busy:
            save_btn.setText("验证并保存中…" if verify else "保存中…")
            msg_lbl.set_feedback(
                "正在在线验证并保存账号凭据，请稍候…" if verify else "正在保存账号凭据，请稍候…",
                "info",
            )
        else:
            save_btn.setText("保存凭据")

    def _save(_checked: bool = False) -> None:
        nonlocal auth_committed
        if auth_committed:
            dlg.accept()
            return
        if runner.busy:
            return
        _clear_invalid()
        rt = refresh_edit.text().strip()
        ak = api_key_edit.text().strip()
        if not rt or not ak:
            _set_manual_visible(True)
            if not rt:
                widgets.set_field_invalid(refresh_edit, True)
            if not ak:
                widgets.set_field_invalid(api_key_edit, True)
            if not rt:
                refresh_edit.setFocus()
            else:
                api_key_edit.setFocus()
            msg_lbl.set_feedback(
                "尚未填入完整凭据：请先导入/自动识别凭据文件，或在上方手动补全两项。",
                "error",
            )
            return
        verify_flag = verify_chk.isChecked()
        save_fn = win.backend.save_auth
        _set_auth_busy(True, verify=verify_flag)

        def _on_saved(_res: object, exc: BaseException | None) -> None:
            nonlocal auth_committed
            if exc is not None:
                _set_auth_busy(False)
                if isinstance(exc, services.CredentialError):
                    msg_lbl.set_feedback(services.describe_credential_error(exc), "error")
                elif isinstance(exc, (services.StorageError, OSError)):
                    uerr = services.humanize_error(exc)
                    msg_lbl.set_feedback(
                        f"凭据保存失败：{uerr.summary}", "error", tooltip=uerr.detail
                    )
                else:
                    uerr = services.humanize_error(exc)
                    msg_lbl.set_feedback(f"保存失败：{uerr.summary}", "error", tooltip=uerr.detail)
                return
            auth_committed = True
            _wipe_sensitive_fields()
            try:
                if hasattr(win, "set_status"):
                    win.set_status("账号凭据已安全保存", level="success")
                else:
                    win.status.setText("账号凭据已安全保存")
                win.render()
            except Exception as ui_exc:
                save_btn.setText("关闭")
                save_btn.setEnabled(True)
                uerr = services.humanize_error(ui_exc)
                msg_lbl.set_feedback(
                    f"凭据已保存，但界面刷新失败：{uerr.summary}",
                    "error",
                    tooltip=uerr.detail,
                )
                return
            dlg.accept()

        runner.start(lambda: save_fn(rt, ak, verify=verify_flag), _on_saved)

    footer_lay.addStretch()
    footer_lay.addWidget(widgets.button("取消", dlg.reject))
    save_btn = widgets.button("保存凭据", _save, "primary")
    save_btn.setDefault(True)
    refresh_edit.returnPressed.connect(_save)
    api_key_edit.returnPressed.connect(_save)
    footer_lay.addWidget(save_btn)

    dlg.paste_edit = paste_edit  # type: ignore[attr-defined]
    dlg.choose_file_btn = choose_file_btn  # type: ignore[attr-defined]
    dlg.refresh_edit = refresh_edit  # type: ignore[attr-defined]
    dlg.api_key_edit = api_key_edit  # type: ignore[attr-defined]
    dlg.manual_toggle = manual_toggle  # type: ignore[attr-defined]
    dlg.manual_panel = manual_panel  # type: ignore[attr-defined]
    dlg.refresh_toggle_btn = refresh_toggle_btn  # type: ignore[attr-defined]
    dlg.api_key_toggle_btn = api_key_toggle_btn  # type: ignore[attr-defined]
    dlg.verify_chk = verify_chk  # type: ignore[attr-defined]
    dlg.msg_lbl = msg_lbl  # type: ignore[attr-defined]
    dlg.save_btn = save_btn  # type: ignore[attr-defined]
    dlg.scroll_area = scroll  # type: ignore[attr-defined]
    dlg._async_runner = runner  # type: ignore[attr-defined]
    dlg.is_busy = lambda: runner.busy  # type: ignore[attr-defined]
    return dlg


def auth_setup_dialog(win, parent=None) -> bool:
    parent_w = _safe_parent(parent)
    if win.offline:
        _info(parent_w, "账号接入", "当前为离线预览模式，不会读取或写入真实账号凭据。")
        return False
    dlg = build_auth_setup_dialog(win, parent_w)
    return _exec_dialog(dlg)


# ── 5. Add Episode Dialog ─────────────────────────────────────────────────


def build_add_episode_dialog(win, parent: W.QWidget | None = None) -> W.QDialog:
    dlg = chrome.FramelessDialog(_safe_parent(parent), resizable=False)
    dlg.setAttribute(C.Qt.WidgetAttribute.WA_DeleteOnClose, True)
    dlg.setObjectName("add_episode_dialog")
    body_lay, footer_lay = widgets.build_dialog_chrome(
        dlg, "按场次号添加", preset="compact"
    )

    ref_lbl = widgets.label("节目链接或场次号", "muted")
    body_lay.addWidget(ref_lbl)
    ref_edit = W.QLineEdit()
    ref_edit.setObjectName("add_ep_ref_edit")
    ref_edit.setAccessibleName("节目链接或场次号")
    ref_lbl.setBuddy(ref_edit)
    ref_edit.setPlaceholderText("粘贴 natslive.jp 节目链接或输入场次号")
    body_lay.addWidget(ref_edit)

    form = W.QFormLayout()
    form.setSpacing(10)

    mode_combo = W.QComboBox()
    mode_combo.setObjectName("add_ep_mode_combo")
    mode_combo.setAccessibleName("录制模式")
    for label_text, val in widgets.BOOKING_MODE_OPTIONS:
        mode_combo.addItem(label_text, val)
    form.addRow("录制模式", mode_combo)

    cam_combo = W.QComboBox()
    cam_combo.setObjectName("add_ep_cam_combo")
    cam_combo.setAccessibleName("录制机位")
    for label_text, val in widgets.BOOKING_CAMERA_OPTIONS:
        cam_combo.addItem(label_text, val)
    def_cam = str(win.backend.get_setting("default_camera") or "both").strip().lower()
    dc_idx = cam_combo.findData(def_cam)
    cam_combo.setCurrentIndex(dc_idx if dc_idx >= 0 else 0)
    form.addRow("录制机位", cam_combo)
    body_lay.addLayout(form)

    hint_lbl = widgets.label(
        "提示：若该场次正在直播或已有可录回放，添加后将立即开始录制。",
        "info_hint",
        wrap=True,
    )
    body_lay.addWidget(hint_lbl)

    important_chk = widgets.SwitchCheckBox("标为重要")
    body_lay.addWidget(important_chk)

    msg_lbl = widgets.FieldFeedbackLabel()
    msg_lbl.setObjectName("add_ep_msg_lbl")
    body_lay.addWidget(msg_lbl)
    body_lay.addStretch()

    ref_edit.textChanged.connect(
        lambda _t: (
            widgets.set_field_invalid(ref_edit, False),
            msg_lbl.clear_feedback(),
        )
    )

    runner = _DialogAsyncRunner(dlg)
    add_committed = False

    def _sync_submit_label(_index: int = 0) -> None:
        if add_committed:
            return
        is_vod = str(mode_combo.currentData() or "") == "vod"
        submit_btn.setText("添加并开始补录" if is_vod else "添加并预约")

    def _set_add_busy(busy: bool) -> None:
        for w in (submit_btn, ref_edit, mode_combo, cam_combo, important_chk):
            w.setEnabled(not busy)
        if busy:
            submit_btn.setText("正在解析场次…")
            msg_lbl.set_feedback("正在联网解析场次信息，请稍候…", "info")
        else:
            _sync_submit_label()

    def _submit(_checked: bool = False) -> None:
        nonlocal add_committed
        if add_committed:
            dlg.accept()
            return
        if runner.busy:
            return
        widgets.set_field_invalid(ref_edit, False)
        raw = ref_edit.text().strip()
        if not raw:
            widgets.set_field_invalid(ref_edit, True)
            msg_lbl.set_feedback("请输入节目链接或场次号。", "warning")
            return
        cam_val = str(cam_combo.currentData() or "main")
        cameras = ("main", "secondary") if cam_val == "both" else (cam_val,)
        mode_val = str(mode_combo.currentData() or "auto")
        imp_val = important_chk.isChecked()
        add_fn = win.backend.add_episode_by_ref
        _set_add_busy(True)

        def _on_added(result: object, exc: BaseException | None) -> None:
            nonlocal add_committed
            if exc is not None:
                _set_add_busy(False)
                uerr = services.humanize_error(exc)
                widgets.set_field_invalid(ref_edit, True)
                short_summary = f"添加失败：{uerr.summary}"
                if uerr.suggestion and len(short_summary) + len(uerr.suggestion) <= 130:
                    short_summary = f"{short_summary}。{uerr.suggestion}"
                msg_lbl.set_feedback(short_summary[:140], "error", tooltip=uerr.detail[:500])
                return
            add_committed = True
            try:
                msg_lbl.clear_feedback()
                ep_obj = result.get("episode") if isinstance(result, dict) else None
                eid = str(
                    (result.get("eid") if isinstance(result, dict) else "")
                    or (ep_obj.get("eid") if isinstance(ep_obj, dict) else getattr(ep_obj, "eid", ""))
                    or ""
                ).strip()
                if hasattr(win, "set_status"):
                    win.set_status("已添加场次", level="success")
                else:
                    win.status.setText("已添加场次")
                win.render()
                if eid and hasattr(win, "select_episode"):
                    win.select_episode(eid)
            except Exception as ui_exc:
                submit_btn.setText("关闭")
                submit_btn.setEnabled(True)
                uerr = services.humanize_error(ui_exc)
                msg_lbl.set_feedback(
                    f"场次已添加，但界面刷新失败：{uerr.summary}",
                    "error",
                    tooltip=uerr.detail[:500],
                )
                return
            dlg.accept()

        runner.start(
            lambda: add_fn(raw, cameras=cameras, mode=mode_val, important=imp_val),
            _on_added,
        )

    footer_lay.addStretch()
    footer_lay.addWidget(widgets.button("取消", dlg.reject))
    submit_btn = widgets.button("添加并预约", _submit, "primary")
    submit_btn.setDefault(True)
    ref_edit.returnPressed.connect(_submit)

    mode_combo.currentIndexChanged.connect(_sync_submit_label)
    _sync_submit_label()
    footer_lay.addWidget(submit_btn)

    dlg.ref_edit = ref_edit  # type: ignore[attr-defined]
    dlg.mode_combo = mode_combo  # type: ignore[attr-defined]
    dlg.cam_combo = cam_combo  # type: ignore[attr-defined]
    dlg.hint_lbl = hint_lbl  # type: ignore[attr-defined]
    dlg.important_chk = important_chk  # type: ignore[attr-defined]
    dlg.msg_lbl = msg_lbl  # type: ignore[attr-defined]
    dlg.submit_btn = submit_btn  # type: ignore[attr-defined]
    dlg._async_runner = runner  # type: ignore[attr-defined]
    dlg.is_busy = lambda: runner.busy  # type: ignore[attr-defined]
    return dlg


def add_episode_dialog(win, parent=None) -> bool:
    parent_w = _safe_parent(parent)
    if win.offline:
        _info(parent_w, "按场次号添加", "当前为离线预览模式，无法联网解析外部场次。")
        return False
    dlg = build_add_episode_dialog(win, parent_w)
    return _exec_dialog(dlg)
