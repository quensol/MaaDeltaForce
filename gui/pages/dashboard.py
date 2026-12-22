from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont, QImage, QPixmap
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    ComboBox,
    FluentIcon,
    IconWidget,
    IndeterminateProgressBar,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    StrongBodyLabel,
    SubtitleLabel,
    TextEdit,
    TitleLabel,
    TransparentToolButton,
)

from agent.craft_service import DEPARTMENTS, DEPARTMENT_LABELS
from gui.log_formatter import LogEntry, render_log_html
from gui.state import AppState, BenchState, PREVIEW_REFRESH_PRESETS, normalize_preview_interval_ms
from gui.theme import DEPT_COLORS, DEPT_SUBTITLES, badge_stylesheet, format_seconds, surface_palette


class BenchCard(CardWidget):
    """单个特勤处制造台状态卡片。"""

    def __init__(self, dep: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.dep = dep
        self.setFixedHeight(112)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        accent = DEPT_COLORS.get(dep, "#00C896")

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 11, 14, 11)
        root.setSpacing(6)

        # Header row: color bar + title + status badge
        top = QHBoxLayout()
        top.setSpacing(8)

        dot = QFrame(self)
        dot.setFixedSize(4, 20)
        dot.setStyleSheet(f"background-color: {accent}; border-radius: 2px;")
        top.addWidget(dot)

        title_col = QVBoxLayout()
        title_col.setSpacing(0)
        self.title_lbl = StrongBodyLabel(DEPARTMENT_LABELS[dep], self)
        self.sub_lbl = CaptionLabel(DEPT_SUBTITLES.get(dep, dep), self)
        title_col.addWidget(self.title_lbl)
        title_col.addWidget(self.sub_lbl)
        top.addLayout(title_col)
        top.addStretch(1)

        self.badge_lbl = QLabel("待扫描", self)
        self.badge_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        top.addWidget(self.badge_lbl)
        root.addLayout(top)

        # Main metric row (countdown or status)
        self.timer_lbl = QLabel("--:--:--", self)
        font = QFont("Consolas", 19, QFont.Weight.Bold)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.timer_lbl.setFont(font)
        root.addWidget(self.timer_lbl)

        # Bottom recommendation row
        bot = QHBoxLayout()
        bot.setSpacing(4)
        self.rec_lbl = CaptionLabel("推荐: 未刷新", self)
        self.rec_lbl.setWordWrap(False)
        self.profit_lbl = CaptionLabel("", self)
        self.profit_lbl.setStyleSheet(f"color: {accent}; font-weight: 600;")
        bot.addWidget(self.rec_lbl, 1)
        bot.addWidget(self.profit_lbl)
        root.addLayout(bot)

    def update_state(self, state: BenchState, top_cand: dict | None) -> None:
        pal = surface_palette()
        base_sub = DEPT_SUBTITLES.get(state.dep, state.dep)
        if state.level is not None:
            self.sub_lbl.setText(f"Lv.{state.level} · {base_sub}")
        else:
            self.sub_lbl.setText(base_sub)
        self.sub_lbl.setStyleSheet(f"color: {pal['muted']};")
        self.rec_lbl.setStyleSheet(f"color: {pal['muted']};")
        self.timer_lbl.setStyleSheet(f"color: {'#F8FAFC' if pal['log_bg'] == '#0D1117' else '#0F172A'};")

        if state.status == "unbuilt":
            self.badge_lbl.setText("未建造")
            self.badge_lbl.setStyleSheet(
                badge_stylesheet("rgba(148, 163, 184, 0.14)", "#94A3B8", "rgba(148, 163, 184, 0.28)")
            )
            self.timer_lbl.setText("LV.0")
        elif state.status == "crafting":
            self.badge_lbl.setText("制造中")
            self.badge_lbl.setStyleSheet(
                badge_stylesheet("rgba(16, 185, 129, 0.16)", "#34D399", "rgba(16, 185, 129, 0.35)")
            )
            self.timer_lbl.setText(format_seconds(state.remaining_sec))
        elif state.status == "claiming":
            self.badge_lbl.setText("领取中")
            self.badge_lbl.setStyleSheet(
                badge_stylesheet("rgba(245, 158, 11, 0.22)", "#FBBF24", "rgba(245, 158, 11, 0.50)")
            )
            self.timer_lbl.setText("CLAIM…")
        elif state.status == "starting":
            self.badge_lbl.setText("开造中")
            self.badge_lbl.setStyleSheet(
                badge_stylesheet("rgba(139, 92, 246, 0.20)", "#A78BFA", "rgba(139, 92, 246, 0.45)")
            )
            self.timer_lbl.setText("CRAFT…")
        elif state.status == "idle":
            self.badge_lbl.setText("空闲中")
            self.badge_lbl.setStyleSheet(
                badge_stylesheet("rgba(56, 189, 248, 0.16)", "#38BDF8", "rgba(56, 189, 248, 0.35)")
            )
            self.timer_lbl.setText("IDLE")
        elif state.status == "completed":
            self.badge_lbl.setText("待领取")
            self.badge_lbl.setStyleSheet(
                badge_stylesheet("rgba(245, 158, 11, 0.18)", "#FBBF24", "rgba(245, 158, 11, 0.40)")
            )
            self.timer_lbl.setText("READY")
        elif state.status == "stash_full":
            self.badge_lbl.setText("仓库满")
            self.badge_lbl.setStyleSheet(
                badge_stylesheet("rgba(239, 68, 68, 0.18)", "#F87171", "rgba(239, 68, 68, 0.45)")
            )
            self.timer_lbl.setText("FULL")
        else:
            self.badge_lbl.setText("待扫描")
            self.badge_lbl.setStyleSheet(
                badge_stylesheet("rgba(148, 163, 184, 0.14)", "#94A3B8", "rgba(148, 163, 184, 0.28)")
            )
            self.timer_lbl.setText("--:--:--")

        if top_cand:
            name = str(top_cand.get("game_name", ""))
            short_name = name if len(name) <= 10 else (name[:9] + "…")
            pph = round(float(top_cand.get("profit_per_hour", 0)))
            self.rec_lbl.setText(short_name)
            self.rec_lbl.setToolTip(f"Top1 推荐: {name} (+{pph:,}/h)")
            self.profit_lbl.setText(f"+{pph:,}/h")
        else:
            self.rec_lbl.setText("未刷新行情")
            self.rec_lbl.setToolTip("")
            self.profit_lbl.setText("")


class DashboardPage(ScrollArea):
    """总览与控制主界面。"""

    jump_to_logs = Signal()
    jump_to_settings = Signal()
    jump_to_accounts = Signal()
    toggle_native_overlay_requested = Signal()

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.setObjectName("dashboardPage")
        self.setWidgetResizable(True)
        self.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        container = QWidget(self)
        container.setStyleSheet("background: transparent;")
        self.setWidget(container)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(10)

        # 1. Hero Header Card
        self.hero_card = CardWidget(container)
        hero_layout = QVBoxLayout(self.hero_card)
        hero_layout.setContentsMargins(18, 12, 18, 12)
        hero_layout.setSpacing(8)

        hero_top = QHBoxLayout()
        hero_top.setSpacing(12)

        hero_titles = QVBoxLayout()
        hero_titles.setSpacing(2)
        self.hero_title = SubtitleLabel("特勤处自动化控制台", self.hero_card)
        self.hero_sub = CaptionLabel(
            "MaaFramework + WebView2 后台云游戏自动化 · 实时联机最高时薪制造 · 满仓保护（方案 A）",
            self.hero_card,
        )
        hero_titles.addWidget(self.hero_title)
        hero_titles.addWidget(self.hero_sub)
        hero_top.addLayout(hero_titles, 1)

        badges_col = QHBoxLayout()
        badges_col.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        badges_col.setSpacing(8)
        self.run_badge = QLabel("● 待命", self.hero_card)
        self.run_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.env_badge = QLabel("PROD 生产后台", self.hero_card)
        self.env_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badges_col.addWidget(self.run_badge)
        badges_col.addWidget(self.env_badge)
        hero_top.addLayout(badges_col)
        hero_layout.addLayout(hero_top)

        # Running indicator bar
        self.progress_bar = IndeterminateProgressBar(self.hero_card)
        self.progress_bar.setVisible(False)
        hero_layout.addWidget(self.progress_bar)

        # Primary action buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.btn_loop = PrimaryPushButton(FluentIcon.PLAY, "启动无人值守循环", self.hero_card)
        self.btn_loop.setFixedHeight(34)
        self.btn_once = PushButton(FluentIcon.SYNC, "单次收菜并制造", self.hero_card)
        self.btn_once.setFixedHeight(34)
        self.btn_dry = PushButton(FluentIcon.VIEW, "仅扫描状态", self.hero_card)
        self.btn_dry.setFixedHeight(34)
        self.btn_stop = PushButton(FluentIcon.CLOSE, "停止任务", self.hero_card)
        self.btn_stop.setFixedHeight(34)
        self.btn_stop.setEnabled(False)

        self.lbl_account = CaptionLabel("账号", self.hero_card)
        self.combo_account = ComboBox(self.hero_card)
        self.combo_account.setFixedWidth(134)
        self.btn_manage_accounts = TransparentToolButton(FluentIcon.PEOPLE, self.hero_card)
        self.btn_manage_accounts.setToolTip("管理云游戏多账号（添加小号 / 登录态 / 轮换设置）")
        self.chk_multi_account = CheckBox("多账号轮换", self.hero_card)
        self.chk_multi_account.setToolTip(
            "开启后，点击「启动无人值守循环」将按最早完工时间自动轮换所有已启用的云游戏账号（单开外壳省时长）"
        )
        self.chk_native_wait_exit = CheckBox("等待期关闭游戏", self.hero_card)
        self.chk_native_wait_exit.setToolTip(
            "开启后，无人值守循环进入长等待期间将自动关闭本地游戏省功耗并还原画面配置，完工前自动重启收菜（可在设置页调整阈值）"
        )
        self.btn_native_overlay = PushButton(FluentIcon.PIN, "悬浮日志", self.hero_card)
        self.btn_native_overlay.setFixedHeight(34)
        self.btn_native_overlay.setToolTip(
            "显示或隐藏本地模式顶层悬浮日志窗（对截屏隐藏，任务运行中自动鼠标穿透不挡点击）"
        )

        btn_row.addWidget(self.btn_loop)
        btn_row.addWidget(self.btn_once)
        btn_row.addWidget(self.btn_dry)
        btn_row.addWidget(self.btn_stop)
        btn_row.addSpacing(8)
        btn_row.addWidget(self.lbl_account)
        btn_row.addWidget(self.combo_account)
        btn_row.addWidget(self.btn_manage_accounts)
        btn_row.addWidget(self.chk_multi_account)
        btn_row.addWidget(self.chk_native_wait_exit)
        btn_row.addWidget(self.btn_native_overlay)
        btn_row.addStretch(1)
        hero_layout.addLayout(btn_row)
        layout.addWidget(self.hero_card)

        # 2. Stash Full Warning Banner (hidden when no alert)
        self.alert_card = CardWidget(container)
        self.alert_card.setVisible(False)
        alert_layout = QHBoxLayout(self.alert_card)
        alert_layout.setContentsMargins(18, 12, 18, 12)
        alert_layout.setSpacing(12)
        alert_icon = IconWidget(FluentIcon.INFO, self.alert_card)
        alert_icon.setFixedSize(20, 20)
        self.alert_text = BodyLabel("", self.alert_card)
        self.alert_text.setWordWrap(True)
        self.btn_clear_alert = PushButton("我已清仓，解除告警", self.alert_card)
        alert_layout.addWidget(alert_icon)
        alert_layout.addWidget(self.alert_text, 1)
        alert_layout.addWidget(self.btn_clear_alert)
        layout.addWidget(self.alert_card)

        # 2.5 Native PC Client Status & Admin Banner (hidden in cloud mode)
        self.native_banner = CardWidget(container)
        self.native_banner.setVisible(False)
        nb_layout = QHBoxLayout(self.native_banner)
        nb_layout.setContentsMargins(16, 10, 16, 10)
        nb_layout.setSpacing(10)
        nb_icon = IconWidget(FluentIcon.APPLICATION, self.native_banner)
        nb_icon.setFixedSize(18, 18)
        self.native_status_lbl = BodyLabel("正在检测本地《三角洲行动》客户端状态...", self.native_banner)
        self.native_status_lbl.setWordWrap(True)
        self.btn_native_detect = PushButton(FluentIcon.SYNC, "检测窗口", self.native_banner)
        self.btn_native_admin = PrimaryPushButton(FluentIcon.UP, "以管理员身份重启", self.native_banner)
        nb_layout.addWidget(nb_icon)
        nb_layout.addWidget(self.native_status_lbl, 1)
        nb_layout.addWidget(self.btn_native_detect)
        nb_layout.addWidget(self.btn_native_admin)
        layout.addWidget(self.native_banner)

        # 3. Quick Environment & CloudShell Toolbar Card
        toolbar_card = CardWidget(container)
        tb_layout = QHBoxLayout(toolbar_card)
        tb_layout.setContentsMargins(16, 8, 16, 8)
        tb_layout.setSpacing(10)

        tb_layout.addWidget(CaptionLabel("运行方式", toolbar_card))
        self.combo_run_target = ComboBox(toolbar_card)
        self.combo_run_target.addItems(["后台云游戏", "本地 PC 端"])
        self.combo_run_target.setFixedWidth(128)
        tb_layout.addWidget(self.combo_run_target)

        self.lbl_env = CaptionLabel("运行环境", toolbar_card)
        self.combo_env = ComboBox(toolbar_card)
        self.combo_env.addItems(["prod (生产后台)", "dev (调试 CDP 9229)"])
        self.combo_env.setFixedWidth(165)
        if not self.state.is_release_mode:
            tb_layout.addWidget(self.lbl_env)
            tb_layout.addWidget(self.combo_env)
        else:
            self.lbl_env.hide()
            self.combo_env.hide()

        tb_layout.addWidget(CaptionLabel("规划模式", toolbar_card))
        self.combo_mode = ComboBox(toolbar_card)
        self.combo_mode.addItems(["联机最高时薪", "静态队列 (user_config)"])
        self.combo_mode.setFixedWidth(165)
        tb_layout.addWidget(self.combo_mode)

        tb_layout.addStretch(1)

        self.btn_shell = PushButton(FluentIcon.GLOBE, "启动云游戏外壳", toolbar_card)
        self.btn_enter = PushButton(FluentIcon.HOME, "自动进特勤处", toolbar_card)
        self.btn_exit_cloud = PushButton(FluentIcon.POWER_BUTTON, "退出云游戏", toolbar_card)
        self.btn_snap = PushButton(FluentIcon.CAMERA, "刷新截图", toolbar_card)
        tb_layout.addWidget(self.btn_shell)
        tb_layout.addWidget(self.btn_enter)
        tb_layout.addWidget(self.btn_exit_cloud)
        tb_layout.addWidget(self.btn_snap)
        layout.addWidget(toolbar_card)

        # 4. 4-Bench Live Row (1x4 sleek KPI strip)
        sec_hdr = QHBoxLayout()
        self.bench_sec_title = StrongBodyLabel("特勤处制造台状态", container)
        sec_hdr.addWidget(self.bench_sec_title)
        sec_hdr.addStretch(1)
        self.snapshot_hint = CaptionLabel("行情快照: --", container)
        sec_hdr.addWidget(self.snapshot_hint)
        layout.addLayout(sec_hdr)

        self.bench_row_widget = QWidget(container)
        self.bench_row_widget.setStyleSheet("background: transparent;")
        grid = QGridLayout(self.bench_row_widget)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        self.bench_cards: dict[str, BenchCard] = {}
        for idx, dep in enumerate(DEPARTMENTS):
            card = BenchCard(dep, self.bench_row_widget)
            self.bench_cards[dep] = card
            grid.addWidget(card, 0, idx)
        layout.addWidget(self.bench_row_widget)

        # 5. Bottom Split: Live Screenshot Preview + Mini Log Stream
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(12)

        # Left: Screenshot Preview Card
        self.preview_card = CardWidget(container)
        preview_card = self.preview_card
        pv_layout = QVBoxLayout(preview_card)
        pv_layout.setContentsMargins(14, 10, 14, 12)
        pv_layout.setSpacing(8)

        pv_hdr = QHBoxLayout()
        pv_hdr.setSpacing(8)
        pv_hdr.addWidget(StrongBodyLabel("实时画面预览", preview_card))
        self.preview_meta = CaptionLabel("暂无截图", preview_card)
        pv_hdr.addWidget(self.preview_meta)
        pv_hdr.addStretch(1)

        self.chk_auto_preview = CheckBox("自动刷新", preview_card)
        self.combo_preview_interval = ComboBox(preview_card)
        for _ms, label in PREVIEW_REFRESH_PRESETS:
            self.combo_preview_interval.addItem(label)
        self.combo_preview_interval.setFixedWidth(156)
        self.combo_preview_interval.setToolTip("选择实时画面预览的自动刷新频率")

        self.btn_pv_refresh = TransparentToolButton(FluentIcon.SYNC, preview_card)
        self.btn_pv_refresh.setToolTip("立即抓取当前云游戏画面")

        pv_hdr.addWidget(self.chk_auto_preview)
        pv_hdr.addWidget(self.combo_preview_interval)
        pv_hdr.addWidget(self.btn_pv_refresh)
        pv_layout.addLayout(pv_hdr)

        self.preview_label = QLabel("点击「刷新截图」或运行任务后自动显示最新画面", preview_card)
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setMinimumSize(360, 210)
        self.preview_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        pv_layout.addWidget(self.preview_label, 1)
        bottom_row.addWidget(preview_card, 11)

        # Right: Compact Live Log Card
        log_card = CardWidget(container)
        lg_layout = QVBoxLayout(log_card)
        lg_layout.setContentsMargins(14, 10, 14, 12)
        lg_layout.setSpacing(8)

        lg_hdr = QHBoxLayout()
        lg_hdr.addWidget(StrongBodyLabel("实时运行动态", log_card))
        lg_hdr.addStretch(1)
        self.btn_open_logs = PushButton("完整日志", log_card)
        self.btn_open_logs.setFixedHeight(26)
        lg_hdr.addWidget(self.btn_open_logs)
        lg_layout.addLayout(lg_hdr)

        self.mini_log = TextEdit(log_card)
        self.mini_log.setReadOnly(True)
        self.mini_log.setMinimumHeight(210)
        mini_font = QFont()
        mini_font.setFamilies(["Consolas", "Microsoft YaHei UI", "Segoe UI Emoji"])
        mini_font.setPointSize(9)
        self.mini_log.setFont(mini_font)
        self._mini_log_count = 0
        lg_layout.addWidget(self.mini_log, 1)
        bottom_row.addWidget(log_card, 9)

        layout.addLayout(bottom_row, 1)

        self._last_pixmap_path: str = ""
        self._last_pixmap: QPixmap | None = None

        self._connect_signals()
        self.refresh_theme()
        self._sync_controls_from_settings()
        self._refresh_benches()
        self._refresh_stash_alert(self.state.stash_alert)
        cap = self.state._latest_capture_path()
        if cap.is_file():
            self._update_preview(str(cap))

    def _connect_signals(self) -> None:
        self.btn_loop.clicked.connect(self._on_start_loop)
        self.btn_once.clicked.connect(self._on_start_once)
        self.btn_dry.clicked.connect(self._on_start_dry)
        self.btn_stop.clicked.connect(self.state.stop_maa_task)
        self.btn_shell.clicked.connect(self._on_launch_client_clicked)
        self.btn_enter.clicked.connect(self._on_enter_blacksite_clicked)
        self.btn_exit_cloud.clicked.connect(self._on_exit_client_clicked)
        self.btn_native_detect.clicked.connect(self._on_native_banner_action_clicked)
        self.btn_native_admin.clicked.connect(self.state.relaunch_as_admin)
        self.btn_snap.clicked.connect(self.state.capture_now)
        self.btn_pv_refresh.clicked.connect(self.state.capture_now)
        self.btn_clear_alert.clicked.connect(self.state.clear_stash_alert)
        self.btn_open_logs.clicked.connect(self.jump_to_logs.emit)

        self.combo_run_target.currentIndexChanged.connect(self._on_run_target_changed)
        self.combo_account.currentIndexChanged.connect(self._on_account_combo_changed)
        self.btn_manage_accounts.clicked.connect(self.jump_to_accounts.emit)
        self.combo_env.currentIndexChanged.connect(self._on_env_changed)
        self.combo_mode.currentIndexChanged.connect(self._on_mode_changed)
        self.chk_multi_account.stateChanged.connect(self._on_multi_account_toggled)
        self.chk_native_wait_exit.stateChanged.connect(self._on_native_wait_exit_toggled)
        self.btn_native_overlay.clicked.connect(self.toggle_native_overlay_requested.emit)
        self.chk_auto_preview.stateChanged.connect(self._on_auto_preview_toggled)
        self.combo_preview_interval.currentIndexChanged.connect(self._on_preview_preset_changed)

        self.state.task_state_changed.connect(self._on_task_state_changed)
        self.state.benches_updated.connect(self._refresh_benches)
        self.state.profit_plan_updated.connect(lambda _: self._refresh_benches())
        self.state.stash_alert_updated.connect(self._refresh_stash_alert)
        self.state.native_status_updated.connect(self._refresh_native_banner)
        self.state.native_display_updated.connect(lambda _: self._refresh_native_banner(self.state.native_status))
        self.state.accounts_updated.connect(lambda _accs, _aid: self._sync_account_controls())
        self.state.rotation_account_changed.connect(lambda _aid, _name: self._refresh_benches())
        self.state.screenshot_updated.connect(self._update_preview)
        self.state.screenshot_image_updated.connect(self._update_preview_image)
        self.state.log_entry_received.connect(self._append_mini_log)
        self.state.settings_updated.connect(lambda _: self._sync_controls_from_settings())
        self.state.user_config_updated.connect(lambda _: self._sync_native_wait_exit_checkbox())

    def refresh_theme(self) -> None:
        pal = surface_palette()
        self.hero_sub.setStyleSheet(f"color: {pal['muted']};")
        self.snapshot_hint.setStyleSheet(f"color: {pal['muted']};")
        self.preview_meta.setStyleSheet(f"color: {pal['muted']};")
        self.preview_label.setStyleSheet(
            f"background-color: {pal['subtle_bg']};"
            f"border: 1px solid {pal['subtle_border']};"
            f"border-radius: 8px; color: {pal['muted']};"
        )
        self.mini_log.setStyleSheet(
            f"QTextEdit {{ background-color: {pal['log_bg']}; color: {pal['log_fg']}; "
            f"border: 1px solid {pal['subtle_border']}; border-radius: 8px; padding: 8px; line-height: 1.45; }}"
        )
        self.alert_card.setStyleSheet(
            f"CardWidget {{ background-color: {pal['warn_bg']}; border: 1px solid {pal['warn_border']}; border-radius: 10px; }}"
        )
        self.alert_text.setStyleSheet(f"color: {pal['warn_fg']}; font-weight: 600;")
        self._on_task_state_changed(self.state.is_running, self.state._current_task_label)
        self._refresh_benches()
        self._refresh_native_banner(self.state.native_status)

    def _sync_controls_from_settings(self) -> None:
        env = str(self.state.gui_settings.get("env", "prod"))
        mode = str(self.state.gui_settings.get("plan_mode", "profit"))
        is_native = self.state.is_native_mode

        self.combo_run_target.blockSignals(True)
        self.combo_run_target.setCurrentIndex(1 if is_native else 0)
        self.combo_run_target.blockSignals(False)

        self.combo_env.blockSignals(True)
        self.combo_env.setCurrentIndex(1 if env == "dev" else 0)
        self.combo_env.blockSignals(False)
        if not self.state.is_release_mode:
            self.lbl_env.setVisible(not is_native)
            self.combo_env.setVisible(not is_native)

        self.combo_mode.blockSignals(True)
        self.combo_mode.setCurrentIndex(0 if mode == "profit" else 1)
        self.combo_mode.blockSignals(False)

        self.chk_multi_account.setVisible(not is_native)
        self.lbl_account.setVisible(not is_native)
        self.combo_account.setVisible(not is_native)
        self.btn_manage_accounts.setVisible(not is_native)
        self.chk_native_wait_exit.setVisible(is_native)
        self.btn_native_overlay.setVisible(is_native)
        self._sync_account_controls()
        self._sync_native_wait_exit_checkbox()

        auto_pv = bool(self.state.gui_settings.get("preview_auto_refresh", False))
        pv_ms = normalize_preview_interval_ms(self.state.gui_settings)
        preset_idx = next(
            (i for i, (ms, _) in enumerate(PREVIEW_REFRESH_PRESETS) if ms == pv_ms),
            2,
        )
        self.chk_auto_preview.blockSignals(True)
        self.chk_auto_preview.setChecked(auto_pv)
        self.chk_auto_preview.blockSignals(False)
        self.combo_preview_interval.blockSignals(True)
        self.combo_preview_interval.setCurrentIndex(preset_idx)
        self.combo_preview_interval.setEnabled(auto_pv)
        self.combo_preview_interval.blockSignals(False)

        if is_native:
            self.hero_sub.setText(
                "MaaFramework + 本地 PC 客户端前台自动化 · 实时联机最高时薪制造 · 满仓保护（方案 A）"
            )
            self.btn_shell.setText("启动 / 置前游戏")
            self.btn_shell.setIcon(FluentIcon.APPLICATION)
            self.btn_exit_cloud.setText("退出本地游戏")
            self.btn_pv_refresh.setToolTip("立即抓取当前本地游戏画面")
            admin_txt = "管理员" if self.state.is_admin else "普通权限"
            prefix = f"v{self.state.app_version} · " if self.state.is_release_mode else ""
            self.env_badge.setText(f"{prefix}本地 PC 端 · {admin_txt}")
            if self.state.is_admin:
                self.env_badge.setStyleSheet(
                    badge_stylesheet("rgba(16, 185, 129, 0.16)", "#34D399", "rgba(16, 185, 129, 0.35)")
                )
            else:
                self.env_badge.setStyleSheet(
                    badge_stylesheet("rgba(245, 158, 11, 0.18)", "#FBBF24", "rgba(245, 158, 11, 0.42)")
                )
        else:
            self.hero_sub.setText(
                "MaaFramework + WebView2 后台云游戏自动化 · 实时联机最高时薪制造 · 满仓保护（方案 A）"
            )
            self.btn_shell.setText("启动云游戏外壳")
            self.btn_shell.setIcon(FluentIcon.GLOBE)
            self.btn_exit_cloud.setText("退出云游戏")
            self.btn_pv_refresh.setToolTip("立即抓取当前云游戏画面")
            if self.state.is_release_mode:
                self.env_badge.setText(f"v{self.state.app_version} · 后台云游戏")
                self.env_badge.setStyleSheet(
                    badge_stylesheet("rgba(16, 185, 129, 0.16)", "#34D399", "rgba(16, 185, 129, 0.35)")
                )
            elif env == "dev":
                self.env_badge.setText("DEV · CDP 9229")
                self.env_badge.setStyleSheet(
                    badge_stylesheet("rgba(167, 139, 250, 0.16)", "#C4B5FD", "rgba(167, 139, 250, 0.35)")
                )
            else:
                self.env_badge.setText("PROD · 后台模式")
                self.env_badge.setStyleSheet(
                    badge_stylesheet("rgba(16, 185, 129, 0.16)", "#34D399", "rgba(16, 185, 129, 0.35)")
                )

        self._refresh_native_banner(self.state.native_status)

    def _refresh_native_banner(self, status: dict) -> None:
        is_native = self.state.is_native_mode
        self.native_banner.setVisible(is_native)
        if not is_native:
            return
        pal = surface_palette()
        is_admin = bool(status.get("is_admin", self.state.is_admin))
        found = bool(status.get("window_found", False))
        uipi_bad = bool(status.get("uipi_mismatch", False))
        is_16_9 = status.get("is_16_9", None)
        res = str(status.get("resolution") or "--")
        title = str(status.get("title") or "三角洲行动")

        disp_report = self.state.native_display_report
        disp_needs_fix = bool(disp_report and disp_report.needs_windowed_fix)
        launch_path = str(self.state.gui_settings.get("native_launch_path") or "").strip()

        if not launch_path:
            self.btn_native_detect.setText("一键配置")
            self.btn_native_detect.setIcon(FluentIcon.SETTING)
            self.btn_native_detect.setToolTip("自动探测并保存本机启动器路径，开启自动拉起与低分辨率全屏保护")
        else:
            self.btn_native_detect.setText("检测窗口")
            self.btn_native_detect.setIcon(FluentIcon.SYNC)
            self.btn_native_detect.setToolTip("重新检测本地客户端窗口状态与权限")

        self.btn_native_admin.setVisible(not is_admin)
        if found:
            parts = [f"已检测到本地客户端「{title}」（{res}）"]
            if is_16_9 is False:
                parts.append("⚠️ 非 16:9 比例，建议设为 16:9 窗口化或无边框")
            if disp_needs_fix:
                parts.append("⚠️ 配置文件含低分辨率全屏项（可在设置页备份并切窗口化）")
            if uipi_bad:
                parts.append("⚠️ 游戏以管理员运行，请点击右侧「以管理员身份重启」否则无法点击")
            elif not is_admin:
                parts.append("提示：建议以管理员身份运行，避免游戏拦截键鼠操作")
            else:
                parts.append("管理员权限就绪 · 可直接启动收菜")
            self.native_status_lbl.setText(" ｜ ".join(parts))
        else:
            auto_l = bool(self.state.gui_settings.get("native_auto_launch", False))
            if bool(status.get("launcher_found", False)):
                l_title = str(status.get("launcher_title") or "WeGame")
                l_res = str(status.get("launcher_resolution") or "--")
                hint = f"已检测到启动器窗口「{l_title}」（{l_res}），启动收菜任务时将自动点击「启动」进入游戏"
            elif launch_path and auto_l:
                hint = "未检测到运行中的本地客户端（已配置启动器自动拉起，点击启动任务时将自动打开）"
            elif launch_path:
                hint = "未检测到运行中的本地客户端（可点击「启动 / 置前游戏」拉起启动器）"
            else:
                hint = "未检测到本地《三角洲行动》窗口且尚未配置启动器路径：点击右侧「一键配置」自动探测启动器"
            if disp_needs_fix:
                hint += " ｜ ⚠️ 检测到低分辨率全屏配置（启动前将自动备份并切窗口化）"
            if uipi_bad:
                hint += " ｜ ⚠️ 启动器以管理员运行，请点击右侧「以管理员身份重启」否则无法自动点击"
            elif not is_admin:
                hint += " ｜ 建议点击右侧以管理员身份重启"
            self.native_status_lbl.setText(hint)

        if uipi_bad or is_16_9 is False or disp_needs_fix:
            self.native_banner.setStyleSheet(
                f"CardWidget {{ background-color: {pal['warn_bg']}; border: 1px solid {pal['warn_border']}; border-radius: 10px; }}"
            )
            self.native_status_lbl.setStyleSheet(f"color: {pal['warn_fg']}; font-weight: 600;")
        else:
            self.native_banner.setStyleSheet("")
            self.native_status_lbl.setStyleSheet("")

    def set_native_overlay_visible(self, visible: bool) -> None:
        self.btn_native_overlay.setText("隐藏悬浮窗" if visible else "悬浮日志")

    def _sync_native_wait_exit_checkbox(self) -> None:
        ucfg = self.state.get_user_config()
        checked = bool(ucfg.get("auto_exit_native_on_wait", False))
        self.chk_native_wait_exit.blockSignals(True)
        self.chk_native_wait_exit.setChecked(checked)
        self.chk_native_wait_exit.blockSignals(False)

    def _on_native_wait_exit_toggled(self, _state: int) -> None:
        enabled = bool(self.chk_native_wait_exit.isChecked())
        self.state.save_user_config_fields({"auto_exit_native_on_wait": enabled})
        if enabled:
            launch_path = str(self.state.gui_settings.get("native_launch_path") or "").strip()
            if launch_path and not bool(self.state.gui_settings.get("native_auto_launch", False)):
                self.state.save_gui_settings({"native_auto_launch": True})
            if not launch_path:
                self.state.toast_requested.emit(
                    "warning",
                    "请先一键配置启动器路径",
                    "已开启等待期关闭游戏，但需配置启动器路径后到期才能自动重新拉起游戏",
                )
            else:
                self.state.toast_requested.emit(
                    "success",
                    "已开启等待期关闭游戏",
                    "无人值守循环进入长等待时将自动关闭本地游戏省功耗，并在完工前自动重启收菜",
                )
        else:
            self.state.toast_requested.emit("info", "已关闭等待期关游", "等待期间将保持本地游戏在线")

    def _on_native_banner_action_clicked(self) -> None:
        launch_path = str(self.state.gui_settings.get("native_launch_path") or "").strip()
        if launch_path:
            self.state.refresh_native_status(silent=False)
            return
        ok, msg = self.state.quick_configure_native_client()
        if ok:
            return
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "未自动探测到启动器，请手动选择《三角洲行动》启动器或 WeGame",
            "",
            "可执行文件与快捷方式 (*.exe *.lnk *.bat);;所有文件 (*.*)",
        )
        if file_path:
            self.state.quick_configure_native_client(custom_path=file_path)
        else:
            self.state.toast_requested.emit("info", "需手动配置启动器", msg)
            self.jump_to_settings.emit()

    def _on_run_target_changed(self, idx: int) -> None:
        if idx == 1:
            self.state.save_gui_settings({"controller": "native"})
        else:
            fallback = "cloud" if self.state.is_release_mode else "auto"
            self.state.save_gui_settings({"controller": fallback})

    def _on_launch_client_clicked(self) -> None:
        if self.state.is_native_mode:
            self.state.launch_or_focus_native_client()
        else:
            self.state.launch_cloud_shell()

    def _on_enter_blacksite_clicked(self) -> None:
        if self.state.is_native_mode:
            self.state.start_maa_task("NativeEnterBlackSiteEntry", "自动进入特勤处 (本地PC)")
        else:
            self.state.start_maa_task("EnterBlackSiteEntry", "自动进入特勤处")

    def _on_exit_client_clicked(self) -> None:
        if self.state.is_native_mode:
            self.state.start_maa_task("NativeExitGameEntry", "退出本地游戏")
        else:
            self.state.start_maa_task("ExitCloudGameEntry", "退出云游戏")

    def _on_env_changed(self, idx: int) -> None:
        self.state.save_gui_settings({"env": "dev" if idx == 1 else "prod"})

    def _on_mode_changed(self, idx: int) -> None:
        self.state.save_gui_settings({"plan_mode": "profit" if idx == 0 else "queue"})

    def _on_auto_preview_toggled(self, _state: int) -> None:
        enabled = self.chk_auto_preview.isChecked()
        self.combo_preview_interval.setEnabled(enabled)
        self.state.save_gui_settings({"preview_auto_refresh": enabled})
        if enabled:
            self.state.capture_preview_frame()

    def _on_preview_preset_changed(self, idx: int) -> None:
        if 0 <= idx < len(PREVIEW_REFRESH_PRESETS):
            ms = PREVIEW_REFRESH_PRESETS[idx][0]
            self.state.save_gui_settings({"preview_refresh_interval_ms": ms})

    def _sync_account_controls(self) -> None:
        accounts = list(self.state.accounts)
        active_id = self.state.active_account_id
        self.combo_account.blockSignals(True)
        self.combo_account.clear()
        sel_idx = 0
        for idx, acc in enumerate(accounts):
            self.combo_account.addItem(acc.name, userData=acc.id)
            if acc.id == active_id:
                sel_idx = idx
        if accounts:
            self.combo_account.setCurrentIndex(sel_idx)
        self.combo_account.blockSignals(False)

        enabled_cnt = sum(1 for a in accounts if a.enabled)
        multi_on = bool(self.state.gui_settings.get("cloud_multi_account_rotation", False))
        self.chk_multi_account.blockSignals(True)
        self.chk_multi_account.setChecked(multi_on)
        self.chk_multi_account.setText(f"多账号轮换 ({enabled_cnt})" if len(accounts) > 1 else "多账号轮换")
        self.chk_multi_account.blockSignals(False)
        self._refresh_bench_header()

    def _on_account_combo_changed(self, idx: int) -> None:
        if idx < 0 or idx >= len(self.state.accounts):
            return
        aid = self.state.accounts[idx].id
        if aid != self.state.active_account_id:
            self.state.switch_active_account(aid)

    def _on_multi_account_toggled(self, _state: int) -> None:
        enabled = bool(self.chk_multi_account.isChecked())
        self.state.save_gui_settings({"cloud_multi_account_rotation": enabled})
        if enabled and len(self.state.accounts) <= 1:
            self.state.toast_requested.emit(
                "info",
                "已开启多账号轮换",
                "当前仅有 1 个账号，可点击左侧「账号」页添加更多小号并分别扫码登录",
            )

    def _on_start_loop(self) -> None:
        if (not self.state.is_native_mode) and self.chk_multi_account.isChecked():
            enabled_cnt = sum(1 for a in self.state.accounts if a.enabled)
            self.state.start_maa_task(
                "BlackSiteProfitLoopEntry",
                f"云游戏多账号轮换 ({enabled_cnt} 账号)",
                multi_account=True,
            )
            return
        is_profit = self.state.gui_settings.get("plan_mode", "profit") == "profit"
        task = "BlackSiteProfitLoopEntry" if is_profit else "BlackSiteCraftLoopEntry"
        acc_tag = "" if (self.state.is_native_mode or len(self.state.accounts) <= 1) else f" · {self.state.active_account.name}"
        label = ("联机最高时薪循环挂机" if is_profit else "静态队列循环挂机") + acc_tag
        self.state.start_maa_task(task, label)

    def _on_start_once(self) -> None:
        is_profit = self.state.gui_settings.get("plan_mode", "profit") == "profit"
        task = "BlackSiteProfitCraftEntry" if is_profit else "BlackSiteAutoCraftEntry"
        acc_tag = "" if (self.state.is_native_mode or len(self.state.accounts) <= 1) else f" · {self.state.active_account.name}"
        label = ("单次联机收菜与制造" if is_profit else "单次静态队列制造") + acc_tag
        self.state.start_maa_task(task, label)

    def _on_start_dry(self) -> None:
        is_profit = self.state.gui_settings.get("plan_mode", "profit") == "profit"
        task = "BlackSiteProfitCraftEntry" if is_profit else "BlackSiteAutoCraftEntry"
        self.state.start_maa_task(task, "仅识别状态 (Dry-Run)", dry_run=True)

    def _on_task_state_changed(self, running: bool, label: str) -> None:
        self.progress_bar.setVisible(running)
        self.btn_loop.setEnabled(not running)
        self.btn_once.setEnabled(not running)
        self.btn_dry.setEnabled(not running)
        self.btn_enter.setEnabled(not running)
        self.btn_exit_cloud.setEnabled(not running)
        self.combo_account.setEnabled(not running)
        self.chk_multi_account.setEnabled(not running)
        self.btn_stop.setEnabled(running)

        if running:
            self.run_badge.setText(f"● 运行中 · {label}")
            self.run_badge.setStyleSheet(
                badge_stylesheet("rgba(0, 200, 150, 0.20)", "#34D399", "rgba(0, 200, 150, 0.45)")
            )
        else:
            self.run_badge.setText("● 待命")
            self.run_badge.setStyleSheet(
                badge_stylesheet("rgba(148, 163, 184, 0.16)", "#CBD5E1", "rgba(148, 163, 184, 0.30)")
            )
        self._refresh_bench_header()

    def _refresh_bench_header(self) -> None:
        if self.state.is_native_mode:
            self.bench_sec_title.setText("特勤处制造台状态")
            return
        if self.state.is_running and self.state._running_multi_account and self.state.running_account_id:
            acc = next((a for a in self.state.accounts if a.id == self.state.running_account_id), None)
            name = acc.name if acc else self.state.running_account_id
            self.bench_sec_title.setText(f"特勤处制造台状态 · 轮换执行中：{name}")
        elif len(self.state.accounts) > 1:
            self.bench_sec_title.setText(f"特勤处制造台状态 · 当前账号：{self.state.active_account.name}")
        else:
            self.bench_sec_title.setText("特勤处制造台状态")

    def _refresh_benches(self) -> None:
        self._refresh_bench_header()
        deps_plan = (self.state.profit_plan or {}).get("departments") or {}
        ts = (self.state.profit_plan or {}).get("generated_at_text", "--")
        self.snapshot_hint.setText(f"行情快照: {ts}")
        for dep in DEPARTMENTS:
            cands = deps_plan.get(dep) or []
            top_cand = cands[0] if cands else None
            self.bench_cards[dep].update_state(self.state.benches[dep], top_cand)

    def _refresh_stash_alert(self, alert: dict) -> None:
        blocked = (alert or {}).get("blocked_departments") or {}
        if not blocked:
            self.alert_card.setVisible(False)
            return
        names = "、".join(
            f"{info.get('label', dep)}({info.get('reason', '仓库空间不足')})"
            for dep, info in blocked.items()
        )
        self.alert_text.setText(f"仓库空间不足告警：{names} —— 已安全跳过该部门，其余部门继续运行，请上线清仓。")
        self.alert_card.setVisible(True)

    def _render_pixmap(self, pix: QPixmap, timestamp_text: str) -> None:
        if pix.isNull():
            return
        self._last_pixmap = pix
        target_size = self.preview_label.size()
        if target_size.width() < 200:
            target_size.setWidth(480)
            target_size.setHeight(270)
        scaled = pix.scaled(
            target_size.width() - 8,
            target_size.height() - 8,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.FastTransformation
            if self.state._preview_timer.isActive() and self.state._preview_timer.interval() <= 500
            else Qt.TransformationMode.SmoothTransformation,
        )
        self.preview_label.setPixmap(scaled)
        self.preview_meta.setText(timestamp_text)

    def _update_preview(self, image_path: str) -> None:
        p = Path(image_path)
        if not p.is_file():
            return
        self._last_pixmap_path = image_path
        pix = QPixmap(image_path)
        if pix.isNull():
            return
        mtime = datetime.fromtimestamp(p.stat().st_mtime).strftime("%H:%M:%S")
        self._render_pixmap(pix, f"更新于 {mtime}")

    def _update_preview_image(self, image: QImage) -> None:
        if image is None or image.isNull():
            return
        pix = QPixmap.fromImage(image)
        now_txt = datetime.now().strftime("%H:%M:%S")
        self._render_pixmap(pix, f"实时 {now_txt}")

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._last_pixmap is not None:
            QTimer.singleShot(50, lambda: self._render_pixmap(self._last_pixmap, self.preview_meta.text()))
        elif self._last_pixmap_path:
            QTimer.singleShot(50, lambda: self._update_preview(self._last_pixmap_path))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._last_pixmap is not None:
            self._render_pixmap(self._last_pixmap, self.preview_meta.text())
        elif self._last_pixmap_path:
            self._update_preview(self._last_pixmap_path)

    def _append_mini_log(self, entry: LogEntry) -> None:
        if entry.user_text is None:
            return
        self._mini_log_count += 1
        if self._mini_log_count > 160:
            self.mini_log.clear()
            self._mini_log_count = 1
        self.mini_log.append(render_log_html(entry, use_raw=False))
        bar = self.mini_log.verticalScrollBar()
        bar.setValue(bar.maximum())
