"""Layer-5 business dialogs and async reconciliation coordinators (zero recorder.* imports)."""
from __future__ import annotations

import logging
import math
import queue
import sqlite3
import threading
from pathlib import Path

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

LOG = logging.getLogger(__name__)

from . import icons, services
from .core import (
    DEFAULT_MAX_RUNTIME_S,
    MAX_MAX_RUNTIME_S,
    MIN_MAX_RUNTIME_S,
    PENDING,
    QUALITY_CHOICES,
    normalize_cfg_max_runtime_s,
    validate_quality,
)
from .runtime import AUTH_ERROR_MESSAGES
from .source import lookup_episode
from .widgets import (
    Divider,
    SwitchCheckBox,
    add_password_toggle,
    build_dialog_chrome,
    button,
    label,
)
from .windows import set_startup, startup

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


def valid_runtime_s(raw: object) -> int | None:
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


def select_combo_data(combo: W.QComboBox, value: object) -> None:
    idx = combo.findData(value)
    combo.setCurrentIndex(idx if idx >= 0 else 0)


def populate_quality_combo(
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
        select_combo_data(combo, current_quality)


def fill_runtime_combo(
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


def reconcile_ledger(win, parent=None, on_done=None) -> None:
    parent = parent if isinstance(parent, W.QWidget) else None
    if win.offline and win.runtime is None:
        return
    if getattr(win.p, "recovery_needed", False):
        W.QMessageBox.warning(
            parent or win,
            "需先恢复计划文件",
            "预约计划文件处于损坏待恢复状态，请先点击主窗口「恢复计划文件…」完成备份与重建后再执行账本对账。",
        )
        return
    if win._reconciling:
        return
    media_root = win._ledger_root()
    if media_root is None and not win.offline:
        try:
            cfg = win._load_p1_config()
            if isinstance(cfg, dict) and cfg:
                media_root = services.media_root(cfg)
        except (KeyError, TypeError, ValueError, OSError, RuntimeError):
            media_root = None
    if media_root is None:
        W.QMessageBox.warning(
            parent or win,
            "账本对账不可用",
            "无法确定媒体根目录，请先检查配置或正式启动后再执行账本对账。",
        )
        return
    media_root = Path(media_root).resolve()
    owner = parent or win
    owner_alive = [True]
    if parent is not None:
        if hasattr(parent, "finished"):
            parent.finished.connect(lambda *_a: owner_alive.__setitem__(0, False))
        if hasattr(parent, "destroyed"):
            parent.destroyed.connect(lambda *_a: owner_alive.__setitem__(0, False))
    result_queue: queue.Queue = queue.Queue()
    win._reconciling = True
    win.status.setText("正在执行账本对账与恢复…")
    try:
        W.QApplication.setOverrideCursor(C.Qt.WaitCursor)
    except Exception:
        pass

    def work() -> None:
        try:
            result = services.reconcile_ledger(media_root, full=True)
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
        win._reconciling = False
        win.status.setText("无法启动账本对账线程。")
        msg_parent = owner if (parent is None or owner_alive[0]) else win
        if not win._closed:
            W.QMessageBox.warning(
                msg_parent,
                "账本对账失败",
                f"无法启动后台对账线程：{type(exc).__name__}: {exc}",
            )
        return
    timer = C.QTimer(win)
    timer.setInterval(50)
    win._reconcile_timer = timer

    def finish() -> None:
        timer.stop()
        timer.deleteLater()
        if win._reconcile_timer is timer:
            win._reconcile_timer = None
        if win._reconciling:
            try:
                W.QApplication.restoreOverrideCursor()
            except Exception:
                pass
            win._reconciling = False

    def poll() -> None:
        try:
            kind, payload = result_queue.get_nowait()
        except queue.Empty:
            return
        finish()
        if win._closed:
            return
        msg_parent = owner if (parent is None or owner_alive[0]) else win
        if kind == "error" or not isinstance(payload, dict):
            win.status.setText("账本对账失败。")
            W.QMessageBox.warning(
                msg_parent,
                "账本对账失败",
                f"执行账本对账时出错，部分检查可能未完成，已核验成片文件未被删除。\n{payload}",
            )
            return
        try:
            if any(t.pending_check_run for t in win.p.tasks.values()):
                win.p.reconcile_recovered(media_root, include_review=True)
            win._refresh_ledger(force=True)
            win.render()
            if on_done is not None and (parent is None or owner_alive[0]):
                on_done()
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            win.status.setText("账本对账已完成，但界面刷新出错。")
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
        win.status.setText("账本对账与恢复完成。")
        W.QMessageBox.information(msg_parent, "账本对账完成", "\n".join(lines))

    timer.timeout.connect(poll)
    timer.start()


def add_episode_dialog(win, parent=None) -> None:
    parent = parent if isinstance(parent, W.QWidget) else None
    if win.offline and win.runtime is None:
        return
    if getattr(win.p, "recovery_needed", False):
        W.QMessageBox.warning(
            parent or win,
            "需先恢复计划文件",
            "预约计划文件处于损坏待恢复状态，请先点击主窗口「恢复计划文件…」完成备份与重建后再添加场次。",
        )
        return
    client = getattr(win.runtime, "client", None) if win.runtime is not None else None
    dlg = W.QDialog(parent or win)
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
    ref_edit.returnPressed.connect(lambda: start_lookup(False))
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
            touched = win.p.add_manual_episode(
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
        if win.runtime is not None:
            win.runtime.next_fetch = 0
            sids = getattr(win.runtime, "source_ids", None)
            if isinstance(sids, list) and ep.eid not in sids:
                sids.append(ep.eid)
            ninfo = getattr(win.runtime, "next_info", None)
            if isinstance(ninfo, dict):
                ninfo.pop(ep.eid, None)
        dlg.accept()
        ep_tasks = win.p.episode_tasks(ep.eid)
        target_tab = 1 if any(t.phase in PENDING for _, t in ep_tasks) else 2
        win.switch(target_tab)
        for idx, (k, _values, _note) in enumerate(win.rows):
            if k == ep.eid:
                win.table.setCurrentCell(idx, 1)
                win.select(idx)
                break
        if touched:
            win.status.setText(f"已添加场次 {ep.eid} 到队列。")
        else:
            win.status.setText(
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


def settings_dialog(win) -> None:
    dlg = W.QDialog(win)
    body_lay, footer = build_dialog_chrome(dlg, "设置与关注", min_width=640, min_height=440)
    body_lay.setContentsMargins(0, 0, 0, 0)
    body_lay.setSpacing(0)
    in_recovery = bool(getattr(win.p, "recovery_needed", False))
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
    auto.setEnabled(not win.offline and not in_recovery)
    if not win.offline and not in_recovery:
        try:
            auto.setChecked(startup())
        except OSError:
            auto.setEnabled(False)
    stay = SwitchCheckBox("只要有待录预约就保持唤醒")
    stay.setChecked(win.p.stay)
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
    select_combo_data(theme_combo, getattr(win.p, "ui_theme", "system"))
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
    if not win.offline and (
        win.p.download_threads is None
        or win.p.max_concurrent is None
        or win.p.max_runtime_s is None
    ):
        try:
            cfg = win._load_p1_config()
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
    if win.p.download_threads is not None:
        default_threads = win.p.download_threads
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
    if win.p.max_concurrent is not None:
        default_conc = win.p.max_concurrent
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
    populate_quality_combo(q_combo, win.p.quality or "best", include_global=False)
    select_combo_data(q_combo, win.p.quality or "best")
    q_row.addWidget(q_combo)
    rec_lay.addLayout(q_row)
    rt_row = W.QHBoxLayout()
    rt_row.addWidget(label("单场最长录制时长", "muted"))
    rt_row.addStretch()
    rt_combo = W.QComboBox()
    rt_combo.setObjectName("max_runtime_combo")
    raw_rt = win.p.max_runtime_s
    if raw_rt is None:
        raw_rt = (
            cfg_sup.get("max_runtime_s", DEFAULT_MAX_RUNTIME_S)
            if cfg_sup is not None
            else DEFAULT_MAX_RUNTIME_S
        )
    default_rt = normalize_cfg_max_runtime_s(raw_rt)
    fill_runtime_combo(rt_combo, custom=default_rt, include_none=False)
    select_combo_data(rt_combo, default_rt)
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
    names.addItems(win.p.follows)
    fol_lay.addWidget(names, 1)

    def remove() -> None:
        if names.currentRow() >= 0:
            names.takeItem(names.currentRow())
        rm_btn.setEnabled(names.currentRow() >= 0)

    rm_btn = button("移除选中的关注", remove)
    rm_btn.setIcon(icons.icon("delete", 15, color="text-secondary"))
    rm_btn.setEnabled(names.currentRow() >= 0)
    names.currentRowChanged.connect(lambda row: rm_btn.setEnabled(row >= 0))
    names.itemSelectionChanged.connect(lambda: rm_btn.setEnabled(names.currentRow() >= 0))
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
    storage_btn = button("存储与清理…", lambda: win.storage_dialog(dlg))
    storage_btn.setIcon(icons.icon("folder_open", 15, color="text-secondary"))
    storage_btn.setEnabled(not win.offline and not in_recovery)
    if win.offline:
        storage_btn.setToolTip("离线预览模式不访问或清理真实媒体目录，请正式启动后使用")
    elif in_recovery:
        storage_btn.setToolTip("请先恢复损坏的预约计划文件后再访问存储与清理")
    sto_lay.addWidget(storage_btn, 0, C.Qt.AlignLeft)
    sto_lay.addStretch()
    stack.addWidget(p_sto)

    def save() -> None:
        if getattr(win.p, "recovery_needed", False):
            W.QMessageBox.warning(
                dlg,
                "无法保存设置",
                "预约计划文件处于损坏待恢复状态，请先点击主窗口「恢复计划文件…」后再保存设置。",
            )
            return
        chosen_theme = theme_combo.currentData() or "system"
        try:
            win.p.update_settings(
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
            win._apply_ui_theme(chosen_theme)
            win.render()
            W.QMessageBox.warning(
                dlg,
                "部分保存失败",
                "预约设置已保存，但无法更新本机登录启动项，请检查 Python 路径和系统权限。",
            )
            return
        win._apply_ui_theme(chosen_theme)
        dlg.accept()
        win.render()

    footer.addStretch()
    footer.addWidget(button("取消", dlg.reject))
    save_btn = button("保存设置", save, "primary")
    save_btn.setEnabled(not in_recovery)
    footer.addWidget(save_btn)
    dlg.exec()


def storage_dialog(win, parent=None) -> None:
    parent = parent if isinstance(parent, W.QWidget) else None
    if win.offline:
        W.QMessageBox.information(
            parent or win,
            "离线预览模式",
            "当前为离线预览模式，不访问或清理真实媒体目录；请正式启动后再使用此功能。",
        )
        return
    if getattr(win.p, "recovery_needed", False):
        W.QMessageBox.warning(
            parent or win,
            "需先恢复计划文件",
            "预约计划文件处于损坏待恢复状态，请先点击主窗口「恢复计划文件…」完成备份与重建后再管理存储与回收。",
        )
        return
    try:
        cfg = win._load_p1_config()
        media_root = services.media_root(cfg)
        info = services.inspect_storage(media_root)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        W.QMessageBox.warning(
            parent or win,
            "无法打开存储与清理",
            f"无法读取配置或媒体目录（{type(exc).__name__}），请先检查 recorder/config.toml。",
        )
        return
    dlg = W.QDialog(parent or win)
    lay, footer = build_dialog_chrome(dlg, "存储占用与安全回收", min_width=600, min_height=420)
    dlg_alive = [True]
    dlg.finished.connect(lambda *_a: dlg_alive.__setitem__(0, False))
    dlg.destroyed.connect(lambda *_a: dlg_alive.__setitem__(0, False))
    mb = services.format_bytes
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
        try:
            latest = services.inspect_storage(media_root)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
            LOG.warning("Failed to refresh storage info for %s: %s", media_root, exc)
            W.QMessageBox.warning(
                dlg,
                "刷新存储失败",
                f"无法刷新媒体目录信息（{type(exc).__name__}），请检查磁盘连接与访问权限。",
            )
            return
        info.clear()
        info.update(latest)
        render_storage()

    def open_media_root() -> None:
        if win.offline and win.runtime is None:
            return
        if not media_root.exists():
            W.QMessageBox.warning(
                dlg,
                "媒体目录不存在",
                f"媒体根目录尚未创建或已被移动：{media_root}",
            )
            return
        if G.QDesktopServices.openUrl(C.QUrl.fromLocalFile(str(media_root))) is False:
            LOG.warning("QDesktopServices.openUrl failed for media_root %s", media_root)
            W.QMessageBox.warning(
                dlg,
                "无法打开媒体目录",
                f"系统未能打开目录：{media_root}",
            )

    render_storage()

    def do_reclaim() -> None:
        rids = [item.data(C.Qt.UserRole) for item in lst.selectedItems()]
        if not rids:
            W.QMessageBox.information(
                dlg,
                "未选择项目",
                "请先在上方列表中选中要回收的运行记录，再点击回收。",
            )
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
        try:
            res = services.reclaim_runs(media_root, rids, confirm=True)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
            LOG.warning("Failed to reclaim runs %s: %s", rids, exc)
            W.QMessageBox.warning(
                dlg,
                "回收执行失败",
                f"执行回收时出错（{type(exc).__name__}），请先刷新列表核对当前状态。",
            )
            return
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
    footer.addWidget(button("账本对账与恢复", lambda: win.reconcile_ledger(dlg, on_done=refresh_storage)))
    footer.addWidget(button("刷新列表", refresh_storage))
    footer.addWidget(button("打开媒体根目录", open_media_root))
    footer.addStretch()
    footer.addWidget(button("关闭", dlg.accept, "primary"))
    dlg.exec()


def auth_setup_dialog(win) -> None:
    if win.offline:
        W.QMessageBox.information(
            win,
            "离线预览模式",
            "当前为离线预览模式，不读取或修改真实账号凭据；请正式启动后再使用此功能。",
        )
        return
    cfg = win._load_p1_config()
    auth_path = services.auth_path(cfg)
    securetoken_url = str(
        cfg.get("credential", {}).get(
            "securetoken_url", "https://securetoken.googleapis.com/v1/token"
        )
    )
    cur = services.inspect_auth_file(auth_path)
    dlg = W.QDialog(win)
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
    def _open_official_login() -> None:
        if G.QDesktopServices.openUrl(C.QUrl(services.OFFICIAL_LOGIN_URL)) is False:
            LOG.warning("QDesktopServices.openUrl failed for official login URL")
            hint_lbl.setText(
                f"无法自动打开系统浏览器，请手动访问：{services.OFFICIAL_LOGIN_URL}"
            )

    step1.addWidget(button("打开官方登录页", _open_official_login))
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
            rt, ak = services.parse_auth_file(picked)
        except services.CredentialError as exc:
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
                rt, ak = services.parse_auth_input(raw_json)
            else:
                rt, ak = rt_edit.text(), ak_edit.text()
        except services.CredentialError as exc:
            hint_lbl.setText(f"输入格式无效（{exc.kind.value}），请检查后重试。")
            return
        do_verify = not skip_verify.isChecked()
        force = False
        if not do_verify and services.inspect_auth_file(auth_path)["status"] in (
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
            services.setup_auth_state(
                auth_path,
                securetoken_url,
                refresh_token=rt,
                api_key=ak,
                verify=do_verify,
                force=force,
            )
        except services.CredentialError as exc:
            raw_msg = (exc.args[0] if exc.args and isinstance(exc.args[0], str) else "").lower()
            if any(k in raw_msg for k in ("save failed", "acl failed", "lock busy", "disk_full")):
                msg = services.describe_credential_error(exc)
            else:
                msg = AUTH_ERROR_MESSAGES.get(
                    exc.kind.value, services.describe_credential_error(exc)
                )
            hint_lbl.setText(msg)
            return
        except (services.StorageError, OSError) as exc:
            kind = getattr(exc, "kind", None) or type(exc).__name__
            hint_lbl.setText(f"本地写入凭据失败（{kind}），原有凭据未被修改；请检查磁盘空间与权限后重试。")
            return
        json_box.clear()
        rt_edit.clear()
        ak_edit.clear()
        dlg.accept()
        win._apply_auth_saved()

    footer.addStretch()
    footer.addWidget(button("取消", dlg.reject))
    footer.addWidget(button("验证并保存", save_auth, "primary"))
    dlg.exec()


def doctor_dialog(win) -> None:
    if win.offline:
        W.QMessageBox.information(
            win,
            "离线预览模式",
            "当前为离线预览模式，不探测真实运行环境或写入探测文件；请正式启动后再使用此功能。",
        )
        return
    in_recovery = bool(getattr(win.p, "recovery_needed", False))
    try:
        cfg = win._load_p1_config()
        report = services.run_doctor(cfg, deep=not in_recovery, check_desktop=True)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        W.QMessageBox.warning(
            win,
            "环境自检失败",
            f"无法读取配置或运行自检（{type(exc).__name__}），请检查 recorder/config.toml。",
        )
        return
    summary_map = {
        "ready": "可录（全部必选与可选检查通过）",
        "limited": "受限（必选检查通过，但存在非阻断警告）",
        "blocked": "不可录（存在必选失败项，请按提示修复）",
    }
    dlg = W.QDialog(win)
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

    footer.addWidget(button("打开账号接入…", lambda: (dlg.accept(), win.auth_setup())))
    reconcile_btn = button("账本对账与恢复", lambda: win.reconcile_ledger(dlg))
    if getattr(win.p, "recovery_needed", False):
        reconcile_btn.setEnabled(False)
        reconcile_btn.setToolTip("请先恢复损坏的预约计划文件后再执行账本对账")
    footer.addWidget(reconcile_btn)
    footer.addStretch()
    footer.addWidget(button("关闭", dlg.accept, "primary"))
    dlg.exec()
