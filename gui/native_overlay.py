from __future__ import annotations

from collections import deque

from PySide6.QtCore import QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from agent.craft_service import DEPARTMENTS
from agent.native_client import (
    keep_window_topmost_no_activate,
    set_window_click_through,
    set_window_exclude_from_capture,
)
from gui.log_formatter import LEVEL_COLORS, LogEntry, render_log_html
from gui.state import AppState, BenchState
from gui.theme import format_seconds


_DEPT_SHORT_LABELS: dict[str, str] = {
    "tech": "技",
    "work": "工",
    "medical": "药",
    "armor": "防",
}

_OVERLAY_WIDTH = 404
_OVERLAY_EXPANDED_HEIGHT = 248
_OVERLAY_COMPACT_HEIGHT = 104
_MAX_LOG_ENTRIES = 80


def _clamp_overlay_pos(x: int, y: int, width: int, height: int, screens: list[QRect]) -> QPoint:
    """将保存的悬浮窗坐标校验到当前任意可用屏幕内，支持多显示器并防止失联到屏外。"""
    if not screens:
        return QPoint(max(0, x), max(0, y))
    rect = QRect(x, y, width, height)
    for geo in screens:
        inter = geo.intersected(rect)
        if inter.width() >= min(120, width) and inter.height() >= min(48, height):
            nx = max(geo.left() + 4, min(x, geo.right() - width - 4))
            ny = max(geo.top() + 4, min(y, geo.bottom() - height - 4))
            return QPoint(nx, ny)
    primary = screens[0]
    nx = max(primary.left() + 8, primary.right() - width - 24)
    ny = max(primary.top() + 8, primary.top() + 24)
    return QPoint(nx, ny)


def _format_bench_chip(dep: str, state: BenchState) -> tuple[str, str, str, str]:
    """返回 (chip_text, fg_color, bg_color, border_color)。"""
    prefix = _DEPT_SHORT_LABELS.get(dep, dep[:1])
    if state.status == "unbuilt":
        return (
            f"{prefix} 未建",
            "#94A3B8",
            "rgba(148, 163, 184, 0.10)",
            "rgba(148, 163, 184, 0.22)",
        )
    if state.status == "crafting":
        return (
            f"{prefix} {format_seconds(state.remaining_sec)}",
            "#34D399",
            "rgba(16, 185, 129, 0.14)",
            "rgba(16, 185, 129, 0.34)",
        )
    if state.status == "claiming":
        return (
            f"{prefix} 领取中",
            "#FBBF24",
            "rgba(245, 158, 11, 0.18)",
            "rgba(245, 158, 11, 0.42)",
        )
    if state.status == "starting":
        return (
            f"{prefix} 开造中",
            "#C4B5FD",
            "rgba(139, 92, 246, 0.18)",
            "rgba(139, 92, 246, 0.42)",
        )
    if state.status == "completed":
        return (
            f"{prefix} 待领取",
            "#FBBF24",
            "rgba(245, 158, 11, 0.15)",
            "rgba(245, 158, 11, 0.36)",
        )
    if state.status == "idle":
        return (
            f"{prefix} 空闲",
            "#38BDF8",
            "rgba(56, 189, 248, 0.14)",
            "rgba(56, 189, 248, 0.34)",
        )
    if state.status == "stash_full":
        return (
            f"{prefix} 满仓",
            "#F87171",
            "rgba(239, 68, 68, 0.18)",
            "rgba(239, 68, 68, 0.45)",
        )
    return (
        f"{prefix} --",
        "#94A3B8",
        "rgba(148, 163, 184, 0.10)",
        "rgba(148, 163, 184, 0.24)",
    )


class NativeLogOverlay(QWidget):
    """
    本地 PC 模式专属顶层悬浮日志窗（Tactical HUD）。

    核心防干扰设计：
    1. 使用 SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE) 对 DXGI/WGC/GDI 截屏彻底隐藏，
       实体显示器清晰可见，MaaFramework 识图零遮挡。
    2. 任务运行期间默认原位切换 WS_EX_TRANSPARENT + WS_EX_NOACTIVATE，实现鼠标穿透且绝不抢占游戏焦点。
    3. 独立顶层 Tool 窗口，主界面最小化到系统托盘时仍保持可见，拖动位置自动持久化保存。
    """

    visibility_changed = Signal(bool)

    def __init__(self, state: AppState) -> None:
        super().__init__(None)
        self.state = state
        self._task_running: bool = bool(state.is_running)
        self._task_label: str = str(getattr(state, "_current_task_label", "") or "")
        self._pinned_manually: bool = False
        self._dragging: bool = False
        self._drag_offset: QPoint = QPoint()
        self._capture_excluded: bool = False
        self._click_through_active: bool = False
        self._last_entry_level: str = "info"
        self._log_buffer: deque[LogEntry] = deque(maxlen=_MAX_LOG_ENTRIES)
        self._compact: bool = bool(state.gui_settings.get("native_overlay_compact", False))
        self._opacity_pct: int = self._normalize_opacity(state.gui_settings.get("native_overlay_opacity", 88))
        self._accent_border: QColor = QColor(0, 200, 150, 96)

        self.setObjectName("nativeLogOverlay")
        self.setWindowTitle("MaaDeltaForce 运行悬浮日志")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._build_ui()
        self._apply_compact_mode(self._compact, save=False)

        self._topmost_timer = QTimer(self)
        self._topmost_timer.setInterval(2500)
        self._topmost_timer.timeout.connect(self._keep_topmost)

        self._auto_hide_timer = QTimer(self)
        self._auto_hide_timer.setSingleShot(True)
        self._auto_hide_timer.timeout.connect(self._on_auto_hide_timeout)

        self._connect_signals()
        self._refresh_status_header()
        self._refresh_benches()
        self._refresh_interaction_ui()
        self._restore_position()

    @staticmethod
    def _normalize_opacity(val: object) -> int:
        try:
            n = int(val)  # type: ignore[arg-type]
        except Exception:
            n = 88
        return max(55, min(100, n))

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 9, 12, 9)
        root.setSpacing(6)

        # 1. Header bar
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(6)

        self.dot_lbl = QLabel("●", self)
        self.dot_lbl.setFixedWidth(12)
        self.dot_lbl.setStyleSheet("color: #94A3B8; font-size: 11px; background: transparent;")

        self.title_lbl = QLabel("本地 PC 悬浮日志 · 待命", self)
        self.title_lbl.setStyleSheet(
            "color: #F8FAFC; font-size: 12px; font-weight: 700; background: transparent;"
        )

        self.passthrough_badge = QLabel("穿透防挡", self)
        self.passthrough_badge.setStyleSheet(
            "background-color: rgba(0, 200, 150, 0.18);"
            "color: #34D399;"
            "border: 1px solid rgba(0, 200, 150, 0.40);"
            "border-radius: 7px;"
            "padding: 1px 6px;"
            "font-size: 10px;"
            "font-weight: 600;"
        )
        self.passthrough_badge.setVisible(False)

        self.btn_stop = QPushButton("停止", self)
        self.btn_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stop.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_stop.setFixedHeight(20)
        self.btn_stop.setStyleSheet(
            "QPushButton { background-color: rgba(239, 68, 68, 0.24); color: #FCA5A5; "
            "border: 1px solid rgba(239, 68, 68, 0.50); border-radius: 6px; padding: 0 7px; font-size: 11px; font-weight: 600; }"
            "QPushButton:hover { background-color: rgba(239, 68, 68, 0.42); color: #FFFFFF; }"
        )
        self.btn_stop.setVisible(False)

        btn_ctrl_style = (
            "QPushButton { background-color: rgba(255, 255, 255, 0.08); color: #CBD5E1; "
            "border: 1px solid rgba(255, 255, 255, 0.14); border-radius: 6px; font-size: 12px; font-weight: 700; }"
            "QPushButton:hover { background-color: rgba(255, 255, 255, 0.18); color: #FFFFFF; }"
        )
        self.btn_compact = QPushButton("−", self)
        self.btn_compact.setToolTip("折叠 / 展开日志列表")
        self.btn_compact.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_compact.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_compact.setFixedSize(22, 20)
        self.btn_compact.setStyleSheet(btn_ctrl_style)

        self.btn_close = QPushButton("×", self)
        self.btn_close.setToolTip("隐藏悬浮日志窗")
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_close.setFixedSize(22, 20)
        self.btn_close.setStyleSheet(btn_ctrl_style)

        hdr.addWidget(self.dot_lbl)
        hdr.addWidget(self.title_lbl, 1)
        hdr.addWidget(self.passthrough_badge)
        hdr.addWidget(self.btn_stop)
        hdr.addWidget(self.btn_compact)
        hdr.addWidget(self.btn_close)
        root.addLayout(hdr)

        # 2. 4-bench compact telemetry strip
        bench_row = QHBoxLayout()
        bench_row.setContentsMargins(0, 0, 0, 0)
        bench_row.setSpacing(5)
        self.bench_chips: dict[str, QLabel] = {}
        mono_font = QFont()
        mono_font.setFamilies(["Consolas", "Microsoft YaHei UI"])
        mono_font.setPointSize(9)
        for dep in DEPARTMENTS:
            chip = QLabel(f"{_DEPT_SHORT_LABELS[dep]} --", self)
            chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
            chip.setFont(mono_font)
            chip.setFixedHeight(22)
            self.bench_chips[dep] = chip
            bench_row.addWidget(chip, 1)
        root.addLayout(bench_row)

        # 3. Single-line ticker (visible in compact mode)
        self.latest_line_lbl = QLabel("等待运行日志...", self)
        self.latest_line_lbl.setWordWrap(False)
        self.latest_line_lbl.setFixedHeight(20)
        self.latest_line_lbl.setStyleSheet(
            "color: #E2E8F0; font-size: 11px; background: rgba(255, 255, 255, 0.04);"
            "border-radius: 6px; padding: 1px 8px;"
        )
        self.latest_line_lbl.setVisible(False)
        root.addWidget(self.latest_line_lbl)

        # 4. Multi-line live log feed (visible in expanded mode)
        self.log_view = QTextEdit(self)
        self.log_view.setReadOnly(True)
        self.log_view.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.log_view.setFrameShape(QFrame.Shape.NoFrame)
        self.log_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.log_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        log_font = QFont()
        log_font.setFamilies(["Consolas", "Microsoft YaHei UI", "Segoe UI Emoji"])
        log_font.setPointSize(9)
        self.log_view.setFont(log_font)
        self.log_view.setStyleSheet(
            "QTextEdit { background-color: rgba(8, 12, 18, 0.56); color: #E2E8F0; "
            "border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 8px; padding: 5px 7px; }"
            "QScrollBar:vertical { width: 5px; background: transparent; margin: 2px 0; }"
            "QScrollBar::handle:vertical { background: rgba(148, 163, 184, 0.35); border-radius: 2px; min-height: 20px; }"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; background: none; }"
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: none; }"
        )
        self.log_view.setHtml(
            '<span style="color:#64748B;">等待启动本地收菜任务，运行状态与日志将在此实时滚动提示…</span>'
        )
        root.addWidget(self.log_view, 1)

        # 5. Subtle footer hint
        self.footer_lbl = QLabel("", self)
        self.footer_lbl.setStyleSheet("color: #94A3B8; font-size: 10px; background: transparent;")
        root.addWidget(self.footer_lbl)

    def _connect_signals(self) -> None:
        self.btn_stop.clicked.connect(self.state.stop_maa_task)
        self.btn_compact.clicked.connect(self._toggle_compact_mode)
        self.btn_close.clicked.connect(lambda: self.hide_overlay(persist=True))

        self.state.log_entry_received.connect(self._on_log_entry)
        self.state.task_state_changed.connect(self._on_task_state_changed)
        self.state.benches_updated.connect(self._refresh_benches)
        self.state.settings_updated.connect(self._on_settings_updated)

    # ---------- Public API ----------

    @property
    def is_click_through_active(self) -> bool:
        return self._click_through_active

    @property
    def is_capture_excluded(self) -> bool:
        return self._capture_excluded

    def restore_session_state(self) -> None:
        """应用启动时恢复上次会话保存的悬浮窗开关状态、折叠态与屏幕坐标。"""
        compact = bool(self.state.gui_settings.get("native_overlay_compact", False))
        if compact != self._compact:
            self._apply_compact_mode(compact, save=False)
        self._restore_position()
        want_visible = bool(self.state.gui_settings.get("native_overlay_visible", False))
        if self.state.is_native_mode and want_visible:
            self.show_overlay(manual=True, persist=False)
        else:
            self._pinned_manually = False
            self.visibility_changed.emit(self.isVisible())

    def show_overlay(self, *, manual: bool = False, persist: bool = False) -> None:
        if manual:
            self._pinned_manually = True
        self._auto_hide_timer.stop()
        self._refresh_status_header()
        self._refresh_benches()
        target_pt = self._compute_restored_position()
        self.move(target_pt)
        was_visible = self.isVisible()
        self.show()
        if self.pos() != target_pt:
            self.move(target_pt)
        self._apply_win32_overlay_flags()
        self._refresh_interaction_ui()
        if not self._topmost_timer.isActive():
            self._topmost_timer.start()
        if persist:
            updates: dict[str, object] = {}
            if not bool(self.state.gui_settings.get("native_overlay_visible", False)):
                updates["native_overlay_visible"] = True
            if not bool(self.state.gui_settings.get("native_overlay_enabled", True)):
                updates["native_overlay_enabled"] = True
            if updates:
                self.state.save_gui_settings(updates)
        if not was_visible:
            self.visibility_changed.emit(True)

    def hide_overlay(self, *, persist: bool = False) -> None:
        if persist or not self._task_running:
            self._pinned_manually = False
        self._auto_hide_timer.stop()
        self._topmost_timer.stop()
        was_visible = self.isVisible()
        self.hide()
        if persist and bool(self.state.gui_settings.get("native_overlay_visible", False)):
            self.state.save_gui_settings({"native_overlay_visible": False})
        if was_visible:
            self.visibility_changed.emit(False)

    def toggle_manual_overlay(self) -> bool:
        if self.isVisible():
            self.hide_overlay(persist=True)
            return False
        self.show_overlay(manual=True, persist=True)
        return True

    def reset_position(self) -> None:
        self.state.save_gui_settings({"native_overlay_pos": None})
        self._move_to_default_corner()

    # ---------- Positioning & Win32 flags ----------

    def _available_screen_rects(self) -> list[QRect]:
        rects: list[QRect] = []
        primary = QApplication.primaryScreen()
        if primary is not None:
            rects.append(primary.availableGeometry())
        for scr in QApplication.screens():
            geo = scr.availableGeometry()
            if geo not in rects:
                rects.append(geo)
        return rects

    def _default_corner_pos(self) -> QPoint:
        rects = self._available_screen_rects()
        if not rects:
            return QPoint(40, 40)
        geo = rects[0]
        x = max(geo.left() + 8, geo.right() - self.width() - 24)
        y = max(geo.top() + 8, geo.top() + 24)
        return QPoint(x, y)

    def _move_to_default_corner(self) -> None:
        self.move(self._default_corner_pos())

    def _compute_restored_position(self) -> QPoint:
        saved = self.state.gui_settings.get("native_overlay_pos")
        if isinstance(saved, (list, tuple)) and len(saved) == 2:
            try:
                sx, sy = int(saved[0]), int(saved[1])
                return _clamp_overlay_pos(
                    sx, sy, self.width(), self.height(), self._available_screen_rects()
                )
            except Exception:
                pass
        return self._default_corner_pos()

    def _restore_position(self) -> None:
        self.move(self._compute_restored_position())

    def _should_be_click_through(self) -> bool:
        return bool(self._task_running) and bool(
            self.state.gui_settings.get("native_overlay_click_through", True)
        )

    def _apply_win32_overlay_flags(self) -> None:
        hwnd = int(self.winId())
        want_ct = self._should_be_click_through()
        self._capture_excluded = set_window_exclude_from_capture(hwnd, True)
        set_window_click_through(hwnd, want_ct, no_activate=True)
        self._click_through_active = want_ct

    def _keep_topmost(self) -> None:
        if not self.isVisible():
            self._topmost_timer.stop()
            return
        keep_window_topmost_no_activate(int(self.winId()))

    # ---------- Rendering & Interaction ----------

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        alpha = int(round(255 * (self._opacity_pct / 100.0)))
        bg = QColor(13, 18, 26, alpha)
        path = QPainterPath()
        rect = self.rect().adjusted(1, 1, -1, -1)
        path.addRoundedRect(rect, 12.0, 12.0)
        painter.fillPath(path, bg)
        painter.setPen(QPen(self._accent_border, 1.2))
        painter.drawPath(path)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._apply_win32_overlay_flags()
        self._refresh_interaction_ui()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and not self._click_through_active:
            self._dragging = True
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            target = event.globalPosition().toPoint() - self._drag_offset
            self.move(target)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            pt = _clamp_overlay_pos(
                self.x(), self.y(), self.width(), self.height(), self._available_screen_rects()
            )
            self.move(pt)
            self.state.save_gui_settings({"native_overlay_pos": [int(pt.x()), int(pt.y())]})
            event.accept()
            return
        super().mouseReleaseEvent(event)

    # ---------- State Sync Slots ----------

    def _toggle_compact_mode(self) -> None:
        self._apply_compact_mode(not self._compact, save=True)

    def _apply_compact_mode(self, compact: bool, *, save: bool) -> None:
        self._compact = bool(compact)
        self.log_view.setVisible(not self._compact)
        self.latest_line_lbl.setVisible(self._compact)
        self.btn_compact.setText("+" if self._compact else "−")
        target_h = _OVERLAY_COMPACT_HEIGHT if self._compact else _OVERLAY_EXPANDED_HEIGHT
        self.setFixedSize(_OVERLAY_WIDTH, target_h)
        if save:
            self.state.save_gui_settings({"native_overlay_compact": self._compact})

    def _refresh_status_header(self) -> None:
        running = self._task_running
        label = self._task_label or str(getattr(self.state, "_current_task_label", "") or "").strip()
        if running:
            self.dot_lbl.setStyleSheet("color: #34D399; font-size: 11px; background: transparent;")
            self.title_lbl.setText(f"运行中 · {label or '本地 PC 收菜'}")
            self._accent_border = QColor(0, 200, 150, 118)
        elif self._last_entry_level == "error":
            self.dot_lbl.setStyleSheet("color: #F87171; font-size: 11px; background: transparent;")
            self.title_lbl.setText("任务异常 · 本地 PC 悬浮日志")
            self._accent_border = QColor(248, 113, 113, 150)
        elif self._last_entry_level == "warning":
            self.dot_lbl.setStyleSheet("color: #FBBF24; font-size: 11px; background: transparent;")
            self.title_lbl.setText("运行提示 · 本地 PC 悬浮日志")
            self._accent_border = QColor(251, 191, 36, 130)
        else:
            self.dot_lbl.setStyleSheet("color: #94A3B8; font-size: 11px; background: transparent;")
            self.title_lbl.setText("本地 PC 悬浮日志 · 待命预览")
            self._accent_border = QColor(148, 163, 184, 84)
        self.update()

    def _refresh_interaction_ui(self) -> None:
        ct = self._click_through_active
        running = self._task_running
        self.passthrough_badge.setVisible(ct)
        self.btn_stop.setVisible(running and not ct)
        self.btn_compact.setVisible(not ct)
        self.btn_close.setVisible(not ct)
        if ct:
            prefix = "已对截屏隐藏 · " if self._capture_excluded else ""
            self.footer_lbl.setText(f"{prefix}鼠标穿透中（不挡游戏点击） · 托盘可停止/隐藏")
        else:
            prefix = "已对截屏隐藏 · " if self._capture_excluded else ""
            self.footer_lbl.setText(f"{prefix}拖动任意空白处移位（自动保存） · 运行中自动穿透")

    def _refresh_benches(self) -> None:
        for dep in DEPARTMENTS:
            chip = self.bench_chips.get(dep)
            if chip is None:
                continue
            txt, fg, bg, border = _format_bench_chip(dep, self.state.benches[dep])
            chip.setText(txt)
            chip.setStyleSheet(
                f"color: {fg}; background-color: {bg}; border: 1px solid {border}; "
                "border-radius: 6px; padding: 1px 4px; font-weight: 600;"
            )

    def _on_log_entry(self, entry: LogEntry) -> None:
        if entry is None or entry.user_text is None:
            return
        self._last_entry_level = entry.level
        self._log_buffer.append(entry)
        self._render_log_entries()

        color = LEVEL_COLORS.get(entry.level, "#E2E8F0")
        short_msg = entry.user_text.replace("\n", " ").strip()
        if len(short_msg) > 46:
            short_msg = short_msg[:45] + "…"
        self.latest_line_lbl.setText(f"[{entry.timestamp}] {short_msg}")
        self.latest_line_lbl.setStyleSheet(
            f"color: {color}; font-size: 11px; background: rgba(255, 255, 255, 0.04);"
            "border-radius: 6px; padding: 1px 8px;"
        )
        if not self._task_running and entry.level in ("error", "warning"):
            self._refresh_status_header()
            if self._auto_hide_timer.isActive():
                self._auto_hide_timer.start(15000)

    def _render_log_entries(self) -> None:
        if not self._log_buffer:
            return
        lines = [render_log_html(e, use_raw=False) for e in self._log_buffer]
        self.log_view.setHtml("<br>".join(lines))
        bar = self.log_view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _on_task_state_changed(self, running: bool, label: str) -> None:
        self._task_running = bool(running)
        self._task_label = str(label or "").strip()
        if running:
            self._auto_hide_timer.stop()
            self._last_entry_level = "info"
            if self.state.is_native_mode and bool(
                self.state.gui_settings.get("native_overlay_enabled", True)
            ):
                self.show_overlay(manual=False)
            elif self.isVisible():
                self._apply_win32_overlay_flags()
                self._refresh_status_header()
                self._refresh_interaction_ui()
        else:
            if self.isVisible():
                self._apply_win32_overlay_flags()
                self._refresh_status_header()
                self._refresh_interaction_ui()
                if not self._pinned_manually:
                    delay_ms = 15000 if self._last_entry_level in ("error", "warning") else 8000
                    self._auto_hide_timer.start(delay_ms)

    def _on_auto_hide_timeout(self) -> None:
        if not self._task_running and not self._pinned_manually:
            self.hide_overlay(persist=False)

    def _on_settings_updated(self, gs: dict) -> None:
        self._opacity_pct = self._normalize_opacity(gs.get("native_overlay_opacity", 88))
        if not self.state.is_native_mode:
            if self.isVisible():
                self.hide_overlay(persist=False)
            return
        want_visible = bool(gs.get("native_overlay_visible", False))
        if want_visible and not self.isVisible():
            self.show_overlay(manual=True, persist=False)
            return
        enabled = bool(gs.get("native_overlay_enabled", True))
        if not enabled and not want_visible and not self._pinned_manually and self.isVisible():
            self.hide_overlay(persist=False)
            return
        if self.isVisible():
            self._apply_win32_overlay_flags()
            self._refresh_interaction_ui()
            self.update()
