from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    ComboBox,
    FluentIcon,
    LineEdit,
    MessageBoxBase,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    StrongBodyLabel,
    SubtitleLabel,
    TitleLabel,
)

from agent.accounts import (
    DEFAULT_ACCOUNT_ID,
    CloudAccount,
    has_account_login_cache,
    load_account_bench_summary,
)
from agent.craft_service import DEPARTMENTS
from gui.state import AppState
from gui.theme import badge_stylesheet, format_seconds, surface_palette


_DEPT_SHORT: dict[str, str] = {
    "tech": "技",
    "work": "工",
    "medical": "药",
    "armor": "防",
}
_LEVEL_ITEMS: tuple[tuple[str, str], ...] = (
    ("all", "自动识别"),
    ("1", "上限 Lv.1"),
    ("2", "上限 Lv.2"),
    ("3", "上限 Lv.3"),
)
_MODE_ITEMS: tuple[tuple[str, str], ...] = (
    ("profit", "联机最高时薪"),
    ("queue", "静态队列"),
)


class AccountEditDialog(MessageBoxBase):
    """新增 / 编辑云游戏账号弹窗。"""

    def __init__(
        self,
        *,
        title: str,
        name: str = "",
        profit_level: str = "all",
        plan_mode: str = "profit",
        enabled: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.title_lbl = SubtitleLabel(title, self)
        self.desc_lbl = CaptionLabel(
            "每个账号将分配独立 WebView2 缓存目录与隔离的 4 台倒计时、满仓告警、排除清单与静态队列。",
            self,
        )
        self.desc_lbl.setWordWrap(True)

        self.edit_name = LineEdit(self)
        self.edit_name.setPlaceholderText("例如：小号1 / 微信区小号 / QQ小号")
        self.edit_name.setText(name)

        self.combo_mode = ComboBox(self)
        for _k, lbl in _MODE_ITEMS:
            self.combo_mode.addItem(lbl)
        mode_idx = next((i for i, (k, _) in enumerate(_MODE_ITEMS) if k == plan_mode), 0)
        self.combo_mode.setCurrentIndex(mode_idx)

        self.combo_level = ComboBox(self)
        for _k, lbl in _LEVEL_ITEMS:
            self.combo_level.addItem(lbl)
        lvl_idx = next((i for i, (k, _) in enumerate(_LEVEL_ITEMS) if k == profit_level), 0)
        self.combo_level.setCurrentIndex(lvl_idx)

        self.chk_enabled = CheckBox("参与多账号自动轮换挂机", self)
        self.chk_enabled.setChecked(bool(enabled))

        self.viewLayout.setSpacing(10)
        self.viewLayout.addWidget(self.title_lbl)
        self.viewLayout.addWidget(self.desc_lbl)
        self.viewLayout.addWidget(CaptionLabel("账号备注名称", self))
        self.viewLayout.addWidget(self.edit_name)

        row = QHBoxLayout()
        row.setSpacing(10)
        col1 = QVBoxLayout()
        col1.setSpacing(4)
        col1.addWidget(CaptionLabel("规划模式", self))
        col1.addWidget(self.combo_mode)
        col2 = QVBoxLayout()
        col2.setSpacing(4)
        col2.addWidget(CaptionLabel("制造台等级", self))
        col2.addWidget(self.combo_level)
        row.addLayout(col1, 1)
        row.addLayout(col2, 1)
        self.viewLayout.addLayout(row)
        self.viewLayout.addWidget(self.chk_enabled)

        self.yesButton.setText("确定")
        self.cancelButton.setText("取消")
        self.widget.setMinimumWidth(420)

    def values(self) -> dict[str, object]:
        mode_idx = self.combo_mode.currentIndex()
        lvl_idx = self.combo_level.currentIndex()
        return {
            "name": self.edit_name.text().strip(),
            "plan_mode": _MODE_ITEMS[mode_idx][0] if 0 <= mode_idx < len(_MODE_ITEMS) else "profit",
            "profit_level": _LEVEL_ITEMS[lvl_idx][0] if 0 <= lvl_idx < len(_LEVEL_ITEMS) else "all",
            "enabled": bool(self.chk_enabled.isChecked()),
        }


class DeleteAccountDialog(MessageBoxBase):
    """删除云游戏账号确认弹窗（可选是否一并清理独立浏览器缓存）。"""

    def __init__(self, account_name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.title_lbl = SubtitleLabel(f"删除账号「{account_name}」", self)
        self.desc_lbl = BodyLabel(
            "删除后将移除该账号的队列、排除清单与工作台状态记录（不会影响默认主号和其他账号）。",
            self,
        )
        self.desc_lbl.setWordWrap(True)
        self.chk_delete_cache = CheckBox("同时删除该账号的独立 WebView2 登录缓存（释放磁盘空间）", self)
        self.chk_delete_cache.setChecked(True)

        self.viewLayout.setSpacing(10)
        self.viewLayout.addWidget(self.title_lbl)
        self.viewLayout.addWidget(self.desc_lbl)
        self.viewLayout.addWidget(self.chk_delete_cache)
        self.yesButton.setText("确认删除")
        self.cancelButton.setText("取消")
        self.widget.setMinimumWidth(420)

    def delete_cache(self) -> bool:
        return bool(self.chk_delete_cache.isChecked())


class AccountCard(CardWidget):
    """单个云游戏账号的实时状态与快捷操作卡片。"""

    switch_requested = Signal(str)
    launch_shell_requested = Signal(str)
    edit_requested = Signal(str)
    delete_requested = Signal(str)
    field_changed = Signal(str, dict)

    def __init__(self, account: CloudAccount, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.account = account
        self._loading = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)

        # Row 1: Identity badges + primary actions
        top = QHBoxLayout()
        top.setSpacing(8)

        self.name_lbl = StrongBodyLabel(account.name, self)
        self.id_lbl = CaptionLabel(f"({account.id})", self)
        self.active_badge = QLabel("当前选中", self)
        self.active_badge.setStyleSheet(
            badge_stylesheet("rgba(16, 185, 129, 0.16)", "#34D399", "rgba(16, 185, 129, 0.35)")
        )
        self.running_badge = QLabel("● 轮换执行中", self)
        self.running_badge.setStyleSheet(
            badge_stylesheet("rgba(139, 92, 246, 0.20)", "#C4B5FD", "rgba(139, 92, 246, 0.45)")
        )
        self.cache_badge = QLabel("待首次登录", self)
        self.stash_badge = QLabel("⚠ 有满仓", self)
        self.stash_badge.setStyleSheet(
            badge_stylesheet("rgba(239, 68, 68, 0.18)", "#F87171", "rgba(239, 68, 68, 0.45)")
        )
        self.stash_badge.setVisible(False)

        top.addWidget(self.name_lbl)
        top.addWidget(self.id_lbl)
        top.addWidget(self.active_badge)
        top.addWidget(self.running_badge)
        top.addWidget(self.cache_badge)
        top.addWidget(self.stash_badge)
        top.addStretch(1)

        self.chk_enabled = CheckBox("参与轮换", self)
        self.btn_switch = PushButton(FluentIcon.SYNC, "切换当前", self)
        self.btn_shell = PrimaryPushButton(FluentIcon.GLOBE, "打开外壳登录", self)
        self.btn_edit = PushButton(FluentIcon.EDIT, "重命名", self)
        self.btn_delete = PushButton(FluentIcon.DELETE, "删除", self)
        if account.id == DEFAULT_ACCOUNT_ID:
            self.btn_delete.setVisible(False)

        top.addWidget(self.chk_enabled)
        top.addWidget(self.btn_switch)
        top.addWidget(self.btn_shell)
        top.addWidget(self.btn_edit)
        top.addWidget(self.btn_delete)
        layout.addLayout(top)

        # Row 2: Per-account strategy + live 4-bench telemetry chips
        bot = QHBoxLayout()
        bot.setSpacing(8)

        bot.addWidget(CaptionLabel("规划模式", self))
        self.combo_mode = ComboBox(self)
        for _k, lbl in _MODE_ITEMS:
            self.combo_mode.addItem(lbl)
        self.combo_mode.setFixedWidth(132)
        bot.addWidget(self.combo_mode)

        bot.addWidget(CaptionLabel("制造台等级", self))
        self.combo_level = ComboBox(self)
        for _k, lbl in _LEVEL_ITEMS:
            self.combo_level.addItem(lbl)
        self.combo_level.setFixedWidth(112)
        bot.addWidget(self.combo_level)

        bot.addSpacing(6)

        self.bench_chips: dict[str, QLabel] = {}
        mono_font = QFont()
        mono_font.setFamilies(["Consolas", "Microsoft YaHei UI"])
        mono_font.setPointSize(9)
        for dep in DEPARTMENTS:
            chip = QLabel(f"{_DEPT_SHORT[dep]} --", self)
            chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
            chip.setFont(mono_font)
            chip.setFixedHeight(24)
            chip.setMinimumWidth(86)
            self.bench_chips[dep] = chip
            bot.addWidget(chip)

        bot.addStretch(1)
        layout.addLayout(bot)

        self.chk_enabled.stateChanged.connect(self._on_enabled_changed)
        self.combo_mode.currentIndexChanged.connect(self._on_mode_changed)
        self.combo_level.currentIndexChanged.connect(self._on_level_changed)
        self.btn_switch.clicked.connect(lambda: self.switch_requested.emit(self.account.id))
        self.btn_shell.clicked.connect(lambda: self.launch_shell_requested.emit(self.account.id))
        self.btn_edit.clicked.connect(lambda: self.edit_requested.emit(self.account.id))
        self.btn_delete.clicked.connect(lambda: self.delete_requested.emit(self.account.id))

        self.refresh_theme()

    def refresh_theme(self) -> None:
        pal = surface_palette()
        self.id_lbl.setStyleSheet(f"color: {pal['muted']};")

    def update_view(
        self,
        account: CloudAccount,
        *,
        is_active: bool,
        is_running_acc: bool,
        env_name: str,
    ) -> None:
        self.account = account
        self._loading = True
        try:
            self.name_lbl.setText(account.name)
            self.id_lbl.setText("(默认主号 · 兼容历史缓存)" if account.id == DEFAULT_ACCOUNT_ID else f"({account.id})")
            self.active_badge.setVisible(is_active)
            self.running_badge.setVisible(is_running_acc)
            self.btn_switch.setEnabled(not is_active)
            self.btn_switch.setText("当前账号" if is_active else "切换当前")

            has_cache = has_account_login_cache(account.id, env_name=env_name)
            if has_cache:
                self.cache_badge.setText("已缓存登录态")
                self.cache_badge.setStyleSheet(
                    badge_stylesheet("rgba(56, 189, 248, 0.14)", "#38BDF8", "rgba(56, 189, 248, 0.32)")
                )
                self.btn_shell.setText("打开外壳")
            else:
                self.cache_badge.setText("待首次登录")
                self.cache_badge.setStyleSheet(
                    badge_stylesheet("rgba(245, 158, 11, 0.16)", "#FBBF24", "rgba(245, 158, 11, 0.38)")
                )
                self.btn_shell.setText("打开外壳登录")

            self.chk_enabled.setChecked(bool(account.enabled))
            mode_idx = next((i for i, (k, _) in enumerate(_MODE_ITEMS) if k == account.plan_mode), 0)
            self.combo_mode.setCurrentIndex(mode_idx)
            lvl_idx = next((i for i, (k, _) in enumerate(_LEVEL_ITEMS) if k == account.profit_level), 0)
            self.combo_level.setCurrentIndex(lvl_idx)
        finally:
            self._loading = False

        self.refresh_benches()

    def refresh_benches(self) -> None:
        summary = load_account_bench_summary(self.account.id)
        self.stash_badge.setVisible(bool(summary.get("has_stash_alert")))
        benches = summary.get("benches") or {}
        for dep in DEPARTMENTS:
            chip = self.bench_chips[dep]
            info = benches.get(dep) or {}
            st = str(info.get("status") or "unknown")
            rem = int(info.get("remaining_sec") or 0)
            lv = info.get("level")
            prefix = _DEPT_SHORT[dep]
            lv_prefix = f"{prefix}L{lv}" if isinstance(lv, int) else prefix
            if st == "unbuilt":
                txt = f"{prefix} 未建"
                fg, bg, bd = "#94A3B8", "rgba(148, 163, 184, 0.10)", "rgba(148, 163, 184, 0.22)"
            elif st == "crafting":
                txt = f"{lv_prefix} {format_seconds(rem)}"
                fg, bg, bd = "#34D399", "rgba(16, 185, 129, 0.14)", "rgba(16, 185, 129, 0.35)"
            elif st == "completed":
                txt = f"{lv_prefix} 待领取"
                fg, bg, bd = "#FBBF24", "rgba(245, 158, 11, 0.16)", "rgba(245, 158, 11, 0.38)"
            elif st == "idle":
                txt = f"{lv_prefix} 空闲"
                fg, bg, bd = "#38BDF8", "rgba(56, 189, 248, 0.14)", "rgba(56, 189, 248, 0.35)"
            elif st == "stash_full":
                txt = f"{lv_prefix} 满仓"
                fg, bg, bd = "#F87171", "rgba(239, 68, 68, 0.18)", "rgba(239, 68, 68, 0.45)"
            else:
                txt = f"{lv_prefix} 待扫描"
                fg, bg, bd = "#94A3B8", "rgba(148, 163, 184, 0.12)", "rgba(148, 163, 184, 0.25)"
            chip.setText(txt)
            chip.setStyleSheet(
                f"color: {fg}; background-color: {bg}; border: 1px solid {bd}; "
                "border-radius: 6px; padding: 1px 6px; font-weight: 600;"
            )

    def _on_enabled_changed(self, _state: int) -> None:
        if self._loading:
            return
        self.field_changed.emit(self.account.id, {"enabled": bool(self.chk_enabled.isChecked())})

    def _on_mode_changed(self, idx: int) -> None:
        if self._loading or not (0 <= idx < len(_MODE_ITEMS)):
            return
        self.field_changed.emit(self.account.id, {"plan_mode": _MODE_ITEMS[idx][0]})

    def _on_level_changed(self, idx: int) -> None:
        if self._loading or not (0 <= idx < len(_LEVEL_ITEMS)):
            return
        self.field_changed.emit(self.account.id, {"profit_level": _LEVEL_ITEMS[idx][0]})


class AccountsPage(ScrollArea):
    """云游戏多账号管理、登录态隔离与自动轮换控制页面。"""

    start_multi_rotation_requested = Signal()

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.setObjectName("accountsPage")
        self.setWidgetResizable(True)
        self.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        container = QWidget(self)
        container.setStyleSheet("background: transparent;")
        self.setWidget(container)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(24, 18, 24, 22)
        layout.setSpacing(12)

        # Header
        top = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_col.addWidget(TitleLabel("云游戏多账号管理", container))
        self.sub_lbl = CaptionLabel(
            "独立 WebView2 登录缓存免重登 · 隔离 4 台倒计时 / 满仓告警 / 制造台等级 / 排除清单 / 静态队列",
            container,
        )
        title_col.addWidget(self.sub_lbl)
        top.addLayout(title_col, 1)

        self.btn_add = PushButton(FluentIcon.ADD, "添加账号", container)
        self.btn_start_multi = PrimaryPushButton(FluentIcon.PLAY, "启动多账号轮换挂机", container)
        top.addWidget(self.btn_add)
        top.addWidget(self.btn_start_multi)
        layout.addLayout(top)

        # Hint banner
        self.hint_card = CardWidget(container)
        hint_layout = QHBoxLayout(self.hint_card)
        hint_layout.setContentsMargins(16, 10, 16, 10)
        self.hint_lbl = BodyLabel(
            "使用步骤：① 点击「添加账号」创建小号 → ② 点该账号的「打开外壳登录」扫码登录一次 → "
            "③ 勾选「参与轮换」并点击「启动多账号轮换挂机」。轮换期间严格单开外壳，所有账号都在造时自动关外壳省时长。",
            self.hint_card,
        )
        self.hint_lbl.setWordWrap(True)
        hint_layout.addWidget(self.hint_lbl, 1)
        layout.addWidget(self.hint_card)

        # Native mode notice (hidden in cloud mode)
        self.native_notice_card = CardWidget(container)
        nn_layout = QHBoxLayout(self.native_notice_card)
        nn_layout.setContentsMargins(16, 10, 16, 10)
        self.native_notice_lbl = BodyLabel(
            "当前运行方式为「本地 PC 端」，多账号自动轮换目前仅面向「后台云游戏」模式；切回云游戏后即可一键启动轮换。",
            self.native_notice_card,
        )
        self.native_notice_lbl.setWordWrap(True)
        self.btn_switch_to_cloud = PushButton(FluentIcon.GLOBE, "切换为云游戏模式", self.native_notice_card)
        nn_layout.addWidget(self.native_notice_lbl, 1)
        nn_layout.addWidget(self.btn_switch_to_cloud)
        layout.addWidget(self.native_notice_card)

        # Cards container
        self.cards_container = QWidget(container)
        self.cards_container.setStyleSheet("background: transparent;")
        self.cards_layout = QVBoxLayout(self.cards_container)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setSpacing(10)
        layout.addWidget(self.cards_container)
        layout.addStretch(1)

        self._cards: dict[str, AccountCard] = {}

        # Refresh bench countdowns every second while page is visible
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(1000)
        self._tick_timer.timeout.connect(self._on_tick)
        self._tick_timer.start()

        self._connect_signals()
        self.refresh_theme()
        self._rebuild_cards()
        self._sync_mode_ui()

    def _connect_signals(self) -> None:
        self.btn_add.clicked.connect(self._on_add_clicked)
        self.btn_start_multi.clicked.connect(self.start_multi_rotation_requested.emit)
        self.btn_switch_to_cloud.clicked.connect(self._on_switch_to_cloud)

        self.state.accounts_updated.connect(lambda _accs, _aid: self._rebuild_cards())
        self.state.rotation_account_changed.connect(lambda _aid, _name: self._rebuild_cards())
        self.state.task_state_changed.connect(lambda _r, _l: self._sync_mode_ui())
        self.state.settings_updated.connect(lambda _gs: self._sync_mode_ui())

    def refresh_theme(self) -> None:
        pal = surface_palette()
        self.sub_lbl.setStyleSheet(f"color: {pal['muted']};")
        self.native_notice_card.setStyleSheet(
            f"CardWidget {{ background-color: {pal['warn_bg']}; border: 1px solid {pal['warn_border']}; border-radius: 10px; }}"
        )
        self.native_notice_lbl.setStyleSheet(f"color: {pal['warn_fg']}; font-weight: 600;")
        for card in self._cards.values():
            card.refresh_theme()

    def _sync_mode_ui(self) -> None:
        is_native = self.state.is_native_mode
        self.native_notice_card.setVisible(is_native)
        enabled_cnt = sum(1 for a in self.state.accounts if a.enabled)
        self.btn_start_multi.setEnabled((not is_native) and (not self.state.is_running) and enabled_cnt > 0)
        self.btn_start_multi.setText(f"启动多账号轮换挂机 ({enabled_cnt} 账号)")

    def _rebuild_cards(self) -> None:
        accounts = list(self.state.accounts)
        active_id = self.state.active_account_id
        running_id = self.state.running_account_id if self.state.is_running else ""
        env_name = "prod" if self.state.is_release_mode else str(self.state.gui_settings.get("env", "prod"))

        desired_ids = [a.id for a in accounts]
        if list(self._cards.keys()) != desired_ids:
            while self.cards_layout.count():
                item = self.cards_layout.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()
            self._cards.clear()
            for acc in accounts:
                card = AccountCard(acc, self.cards_container)
                card.switch_requested.connect(self._on_switch_account)
                card.launch_shell_requested.connect(self._on_launch_shell)
                card.edit_requested.connect(self._on_edit_account)
                card.delete_requested.connect(self._on_delete_account)
                card.field_changed.connect(self._on_account_field_changed)
                self._cards[acc.id] = card
                self.cards_layout.addWidget(card)

        for acc in accounts:
            card = self._cards.get(acc.id)
            if card is not None:
                card.update_view(
                    acc,
                    is_active=(acc.id == active_id),
                    is_running_acc=(bool(running_id) and acc.id == running_id),
                    env_name=env_name,
                )
        self._sync_mode_ui()

    def _on_tick(self) -> None:
        if not self.isVisible():
            return
        for card in self._cards.values():
            card.refresh_benches()

    def _on_switch_to_cloud(self) -> None:
        fallback = "cloud" if self.state.is_release_mode else "auto"
        self.state.save_gui_settings({"controller": fallback})

    def _on_add_clicked(self) -> None:
        suggested = f"小号{len(self.state.accounts)}"
        dlg = AccountEditDialog(title="添加云游戏账号", name=suggested, parent=self.window())
        if not dlg.exec():
            return
        vals = dlg.values()
        name = str(vals["name"])
        if not name:
            self.state.toast_requested.emit("warning", "名称不能为空", "请为新账号输入一个便于区分的名称")
            return
        try:
            self.state.create_cloud_account(
                name,
                profit_level=str(vals["profit_level"]),
                plan_mode=str(vals["plan_mode"]),
                enabled=bool(vals["enabled"]),
            )
        except Exception as exc:
            self.state.toast_requested.emit("error", "添加账号失败", str(exc))

    def _on_edit_account(self, account_id: str) -> None:
        acc = next((a for a in self.state.accounts if a.id == account_id), None)
        if acc is None:
            return
        dlg = AccountEditDialog(
            title=f"编辑账号「{acc.name}」",
            name=acc.name,
            profit_level=acc.profit_level,
            plan_mode=acc.plan_mode,
            enabled=acc.enabled,
            parent=self.window(),
        )
        if not dlg.exec():
            return
        vals = dlg.values()
        if not str(vals["name"]):
            self.state.toast_requested.emit("warning", "名称不能为空", "账号名称不能为空")
            return
        try:
            self.state.update_cloud_account(
                account_id,
                name=str(vals["name"]),
                profit_level=str(vals["profit_level"]),
                plan_mode=str(vals["plan_mode"]),
                enabled=bool(vals["enabled"]),
                silent=False,
            )
        except Exception as exc:
            self.state.toast_requested.emit("error", "更新账号失败", str(exc))

    def _on_delete_account(self, account_id: str) -> None:
        if self.state.is_running:
            self.state.toast_requested.emit("warning", "任务运行中", "请先停止当前任务后再删除账号")
            return
        acc = next((a for a in self.state.accounts if a.id == account_id), None)
        if acc is None:
            return
        dlg = DeleteAccountDialog(acc.name, parent=self.window())
        if not dlg.exec():
            return
        try:
            self.state.delete_cloud_account(account_id, delete_cache=dlg.delete_cache())
        except Exception as exc:
            self.state.toast_requested.emit("error", "删除账号失败", str(exc))

    def _on_switch_account(self, account_id: str) -> None:
        if self.state.is_running:
            self.state.toast_requested.emit("warning", "任务运行中", "请先停止当前任务后再切换激活账号")
            return
        self.state.switch_active_account(account_id)

    def _on_launch_shell(self, account_id: str) -> None:
        self.state.launch_cloud_shell(account_id=account_id)

    def _on_account_field_changed(self, account_id: str, updates: dict) -> None:
        try:
            self.state.update_cloud_account(
                account_id,
                enabled=updates.get("enabled"),
                profit_level=updates.get("profit_level"),
                plan_mode=updates.get("plan_mode"),
                silent=True,
            )
        except Exception as exc:
            self.state.toast_requested.emit("error", "保存账号设置失败", str(exc))
