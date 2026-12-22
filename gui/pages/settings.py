from __future__ import annotations

import os

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QApplication, QFileDialog, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    CaptionLabel,
    CardWidget,
    CheckBox,
    ComboBox,
    FluentIcon,
    LineEdit,
    PushButton,
    ScrollArea,
    SettingCardGroup,
    SpinBox,
    StrongBodyLabel,
    SubtitleLabel,
    SwitchButton,
    TitleLabel,
)

from agent.craft_service import PROJECT_ROOT
from agent.native_client import NATIVE_INPUT_OPTIONS, NATIVE_SCREENCAP_OPTIONS
from agent.notify import WEBHOOK_KEYWORD
from gui.state import AppState
from gui.theme import surface_palette


class SettingsRowCard(CardWidget):
    """统一风格的横向设置项卡片。"""

    def __init__(self, title: str, desc: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(48)
        self.h_layout = QHBoxLayout(self)
        self.h_layout.setContentsMargins(16, 7, 16, 7)
        self.h_layout.setSpacing(12)

        left = QVBoxLayout()
        left.setSpacing(1)
        self.title_lbl = StrongBodyLabel(title, self)
        self.desc_lbl = CaptionLabel(desc, self)
        self.desc_lbl.setWordWrap(True)
        left.addWidget(self.title_lbl)
        left.addWidget(self.desc_lbl)
        self.h_layout.addLayout(left, 1)

    def add_control(self, widget: QWidget) -> None:
        self.h_layout.addWidget(widget)

    def refresh_theme(self) -> None:
        pal = surface_palette()
        self.desc_lbl.setStyleSheet(f"color: {pal['muted']};")


class SettingsPage(ScrollArea):
    """自动化参数、满仓通知与界面外观设置页。"""

    theme_changed = Signal(str)  # dark | light | auto
    replay_onboarding_requested = Signal()
    preview_native_overlay_requested = Signal()
    reset_native_overlay_pos_requested = Signal()

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.setObjectName("settingsPage")
        self.setWidgetResizable(True)
        self.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        container = QWidget(self)
        container.setStyleSheet("background: transparent;")
        self.setWidget(container)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(22, 14, 22, 16)
        layout.setSpacing(10)

        layout.addWidget(SubtitleLabel("系统设置", container))
        self._cards: list[SettingsRowCard] = []

        # === Group 1: Automation & Controller ===
        grp_auto = SettingCardGroup("运行方式与通用设置", container)

        if self.state.is_release_mode:
            c_ctrl = SettingsRowCard("运行方式", "推荐使用后台云游戏外壳，不占用键鼠；也可切换为本地 PC 客户端", container)
            self.combo_ctrl = ComboBox(c_ctrl)
            self.combo_ctrl.addItems(["后台云游戏外壳 (推荐)", "本地 PC 客户端"])
            self.combo_ctrl.setFixedWidth(210)
        else:
            c_ctrl = SettingsRowCard("控制器后端", "自动模式：prod 使用 Win32 后台外壳，dev 使用 CDP 远程调试；native 直连本地 PC 客户端", container)
            self.combo_ctrl = ComboBox(c_ctrl)
            self.combo_ctrl.addItems(["自动 (推荐)", "cloud (Win32 后台外壳)", "cdp (远程调试端口)", "native (本地 PC 客户端)"])
            self.combo_ctrl.setFixedWidth(210)
        c_ctrl.add_control(self.combo_ctrl)
        grp_auto.addSettingCard(c_ctrl)
        self._cards.append(c_ctrl)

        self.spin_cdp = SpinBox(container)
        self.spin_cdp.setRange(1024, 65535)
        self.spin_cdp.setFixedWidth(140)
        self.c_cdp: SettingsRowCard | None = None
        if not self.state.is_release_mode:
            c_cdp = SettingsRowCard("DEV 调试端口 (CDP)", "配合 launch_cloud_shell.py --env dev 使用的本地端口", container)
            c_cdp.add_control(self.spin_cdp)
            grp_auto.addSettingCard(c_cdp)
            self._cards.append(c_cdp)
            self.c_cdp = c_cdp
        else:
            self.spin_cdp.hide()

        c_retry = SettingsRowCard("满仓后复检间隔（秒）", "所有可操作制造台均因仓库空间不足暂停时的休眠复检周期", container)
        self.spin_retry = SpinBox(c_retry)
        self.spin_retry.setRange(60, 7200)
        self.spin_retry.setSingleStep(300)
        self.spin_retry.setFixedWidth(140)
        c_retry.add_control(self.spin_retry)
        grp_auto.addSettingCard(c_retry)
        self._cards.append(c_retry)

        self.sw_draw = SwitchButton(container)
        if not self.state.is_release_mode:
            c_draw = SettingsRowCard("保存识别可视化调试图", "开启后将把每次 OCR/模板匹配标注图写入 debug/<env>/vision/", container)
            c_draw.add_control(self.sw_draw)
            grp_auto.addSettingCard(c_draw)
            self._cards.append(c_draw)
        else:
            self.sw_draw.hide()

        layout.addWidget(grp_auto)

        # === Group 1B: Cloud Gaming Settings ===
        self.grp_cloud = SettingCardGroup("云游戏专属设置", container)

        c_auto_exit = SettingsRowCard(
            "等待期间自动退出云游戏（省时长）",
            "收菜制造后若距下次完工 ≥ 10 分钟，自动退出云游戏省时长，并在完工前 2.5 分钟自动重启收菜",
            container,
        )
        self.sw_auto_exit = SwitchButton(c_auto_exit)
        c_auto_exit.add_control(self.sw_auto_exit)
        self.grp_cloud.addSettingCard(c_auto_exit)
        self._cards.append(c_auto_exit)

        c_keep = SettingsRowCard("云游戏保活间隔（秒）", "短时等待或未开启自动退出时定期发送后台悬停，防止云游戏闲置断线", container)
        self.spin_keepalive = SpinBox(c_keep)
        self.spin_keepalive.setRange(30, 1800)
        self.spin_keepalive.setSingleStep(30)
        self.spin_keepalive.setFixedWidth(140)
        c_keep.add_control(self.spin_keepalive)
        self.grp_cloud.addSettingCard(c_keep)
        self._cards.append(c_keep)

        layout.addWidget(self.grp_cloud)

        # === Group 1C: Local PC Client Settings ===
        self.grp_native = SettingCardGroup("本地 PC 客户端设置（国服 · 建议 16:9 窗口化/无边框）", container)

        admin_desc = (
            "当前已获取管理员权限，可正常向本地《三角洲行动》窗口发送点击与按键"
            if self.state.is_admin
            else "国服客户端常以管理员权限运行，普通权限会被 Windows UIPI 拦截点击；建议一键提权重启"
        )
        self.c_native_admin = SettingsRowCard(
            "管理员权限状态（✓ 已就绪）" if self.state.is_admin else "管理员权限状态（需提权）",
            admin_desc,
            container,
        )
        self.btn_relaunch_admin = PushButton(FluentIcon.UP, "以管理员身份重启", self.c_native_admin)
        self.btn_relaunch_admin.setEnabled(not self.state.is_admin)
        if self.state.is_admin:
            self.btn_relaunch_admin.setText("已是管理员")
        self.c_native_admin.add_control(self.btn_relaunch_admin)
        self.grp_native.addSettingCard(self.c_native_admin)
        self._cards.append(self.c_native_admin)

        c_launch_path = SettingsRowCard(
            "本地启动器 / WeGame 路径（可选）",
            "配置 WeGameLauncher\\launcher.exe、delta_force_launcher.exe 或 wegame.exe 后，支持一键启动及等待期关闭后自动唤醒",
            container,
        )
        self.edit_native_path = LineEdit(c_launch_path)
        self.edit_native_path.setPlaceholderText(r"例如：E:\WeGameApps\rail_apps\DeltaForce(2001918)\WeGameLauncher\launcher.exe")
        self.edit_native_path.setMinimumWidth(260)
        self.btn_native_browse = PushButton(FluentIcon.FOLDER, "浏览", c_launch_path)
        self.btn_native_detect = PushButton(FluentIcon.SEARCH, "自动探测", c_launch_path)
        c_launch_path.add_control(self.edit_native_path)
        c_launch_path.add_control(self.btn_native_browse)
        c_launch_path.add_control(self.btn_native_detect)
        self.grp_native.addSettingCard(c_launch_path)
        self._cards.append(c_launch_path)

        c_native_launch = SettingsRowCard(
            "未启动时自动拉起客户端",
            "启动收菜任务时若未检测到本地游戏窗口，自动运行上方启动器路径",
            container,
        )
        self.chk_native_click_launcher = CheckBox("自动点击启动器「启动」", c_native_launch)
        self.sw_native_auto_launch = SwitchButton(c_native_launch)
        c_native_launch.add_control(self.chk_native_click_launcher)
        c_native_launch.add_control(self.sw_native_auto_launch)
        self.grp_native.addSettingCard(c_native_launch)
        self._cards.append(c_native_launch)

        c_native_focus = SettingsRowCard(
            "收菜前自动唤醒并置前游戏窗口",
            "每轮收菜前自动恢复最小化窗口并置前，确保前台点击精准命中",
            container,
        )
        self.sw_native_focus = SwitchButton(c_native_focus)
        c_native_focus.add_control(self.sw_native_focus)
        self.grp_native.addSettingCard(c_native_focus)
        self._cards.append(c_native_focus)

        c_native_overlay = SettingsRowCard(
            "运行悬浮日志窗（前台防遮挡）",
            "本地模式运行任务时在屏幕顶层显示半透明状态与日志；自动对截屏隐藏且默认鼠标穿透，不挡游戏点击",
            container,
        )
        self.chk_native_overlay_ct = CheckBox("运行中穿透", c_native_overlay)
        self.chk_native_overlay_ct.setToolTip("任务运行期间自动开启鼠标穿透，避免拦截前台自动化点击")
        self.btn_native_overlay_preview = PushButton(FluentIcon.VIEW, "显示 / 隐藏", c_native_overlay)
        self.btn_native_overlay_reset = PushButton(FluentIcon.SYNC, "重置位置", c_native_overlay)
        self.sw_native_overlay = SwitchButton(c_native_overlay)
        c_native_overlay.add_control(self.chk_native_overlay_ct)
        c_native_overlay.add_control(self.btn_native_overlay_preview)
        c_native_overlay.add_control(self.btn_native_overlay_reset)
        c_native_overlay.add_control(self.sw_native_overlay)
        self.grp_native.addSettingCard(c_native_overlay)
        self._cards.append(c_native_overlay)

        self.c_native_display_guard = SettingsRowCard(
            "全屏低分辨率自动切窗口化（防切分辨率异常）",
            "启动游戏前检查 UserSystemSettingHD.ini / GameUserSettings.ini，若全屏分辨率小于显示器则备份原配置并改为窗口化",
            container,
        )
        self.btn_native_fix_display = PushButton(FluentIcon.SYNC, "检查并切换", self.c_native_display_guard)
        self.btn_native_restore_display = PushButton(FluentIcon.HISTORY, "恢复原配置", self.c_native_display_guard)
        self.sw_native_fix_display = SwitchButton(self.c_native_display_guard)
        self.c_native_display_guard.add_control(self.btn_native_fix_display)
        self.c_native_display_guard.add_control(self.btn_native_restore_display)
        self.c_native_display_guard.add_control(self.sw_native_fix_display)
        self.grp_native.addSettingCard(self.c_native_display_guard)
        self._cards.append(self.c_native_display_guard)

        c_native_exit = SettingsRowCard(
            "等待期间自动关闭本地游戏（省功耗）",
            "无人值守循环等待时间达到下方阈值时自动关闭游戏释放显卡并还原画面配置，完工前自动重启收菜（需配置启动器路径）",
            container,
        )
        self.sw_native_auto_exit = SwitchButton(c_native_exit)
        c_native_exit.add_control(self.sw_native_auto_exit)
        self.grp_native.addSettingCard(c_native_exit)
        self._cards.append(c_native_exit)

        self.c_native_exit_params = SettingsRowCard(
            "等待期关闭阈值与提前唤醒时间",
            "距下次完工达到「触发阈值（分钟）」时才关闭游戏；完工前「提前唤醒（秒）」自动拉起启动器进游戏",
            container,
        )
        self.spin_native_exit_min = SpinBox(self.c_native_exit_params)
        self.spin_native_exit_min.setRange(1, 240)
        self.spin_native_exit_min.setSingleStep(5)
        self.spin_native_exit_min.setSuffix(" 分钟")
        self.spin_native_exit_min.setFixedWidth(135)
        self.spin_native_wake_lead = SpinBox(self.c_native_exit_params)
        self.spin_native_wake_lead.setRange(60, 600)
        self.spin_native_wake_lead.setSingleStep(30)
        self.spin_native_wake_lead.setSuffix(" 秒")
        self.spin_native_wake_lead.setFixedWidth(125)
        self.c_native_exit_params.add_control(CaptionLabel("触发阈值", self.c_native_exit_params))
        self.c_native_exit_params.add_control(self.spin_native_exit_min)
        self.c_native_exit_params.add_control(CaptionLabel("提前唤醒", self.c_native_exit_params))
        self.c_native_exit_params.add_control(self.spin_native_wake_lead)
        self.grp_native.addSettingCard(self.c_native_exit_params)
        self._cards.append(self.c_native_exit_params)

        c_native_min = SettingsRowCard(
            "等待期间自动最小化游戏窗口",
            "未关闭游戏（或短时等待）时自动最小化游戏不遮挡桌面，下次到期收菜前再自动恢复置前",
            container,
        )
        self.sw_native_minimize = SwitchButton(c_native_min)
        c_native_min.add_control(self.sw_native_minimize)
        self.grp_native.addSettingCard(c_native_min)
        self._cards.append(c_native_min)

        c_native_sc = SettingsRowCard(
            "本地截图后端",
            "自动探测优先使用 FramePool (WGC)，兼容 DX11/DX12；遇黑屏可手动切换 DXGI 或 GDI",
            container,
        )
        self.combo_native_sc = ComboBox(c_native_sc)
        for _k, lbl in NATIVE_SCREENCAP_OPTIONS:
            self.combo_native_sc.addItem(lbl)
        self.combo_native_sc.setFixedWidth(220)
        c_native_sc.add_control(self.combo_native_sc)
        self.grp_native.addSettingCard(c_native_sc)
        self._cards.append(c_native_sc)

        c_native_in = SettingsRowCard(
            "本地键鼠输入后端",
            "默认 Seize 前台接管兼容性最佳；如个别系统异常可尝试 LegacyEvent 或带光标消息模式",
            container,
        )
        self.combo_native_in = ComboBox(c_native_in)
        for _k, lbl in NATIVE_INPUT_OPTIONS:
            self.combo_native_in.addItem(lbl)
        self.combo_native_in.setFixedWidth(220)
        c_native_in.add_control(self.combo_native_in)
        self.grp_native.addSettingCard(c_native_in)
        self._cards.append(c_native_in)

        c_native_keep = SettingsRowCard(
            "本地保活间隔（秒 · 0=关闭）",
            "默认 0（等待期间完全不抢键鼠）；如需防超长挂机掉线可设为 600 秒以上",
            container,
        )
        self.spin_native_keepalive = SpinBox(c_native_keep)
        self.spin_native_keepalive.setRange(0, 3600)
        self.spin_native_keepalive.setSingleStep(60)
        self.spin_native_keepalive.setFixedWidth(140)
        c_native_keep.add_control(self.spin_native_keepalive)
        self.grp_native.addSettingCard(c_native_keep)
        self._cards.append(c_native_keep)

        layout.addWidget(self.grp_native)

        # === Group 2: Stash Alert Notification (Plan A) ===
        grp_notify = SettingCardGroup("满仓告警通知（安全方案 A · 绝不自动售卖）", container)

        c_wh = SettingsRowCard(
            "Webhook 推送地址",
            f"兼容飞书 / 钉钉 / 企业微信 / 通用 JSON Webhook（安全关键词统一填：{WEBHOOK_KEYWORD}）",
            container,
        )
        self.edit_webhook = LineEdit(c_wh)
        self.edit_webhook.setPlaceholderText("https://open.feishu.cn/open-apis/bot/v2/hook/...")
        self.edit_webhook.setMinimumWidth(260)
        self.btn_copy_wh_kw = PushButton(FluentIcon.COPY, "复制关键词", c_wh)
        self.btn_copy_wh_kw.setToolTip(f"复制安全关键词 {WEBHOOK_KEYWORD}，粘贴到钉钉 / 飞书机器人安全设置")
        self.btn_test_wh = PushButton(FluentIcon.SEND, "发送测试", c_wh)
        c_wh.add_control(self.edit_webhook)
        c_wh.add_control(self.btn_copy_wh_kw)
        c_wh.add_control(self.btn_test_wh)
        grp_notify.addSettingCard(c_wh)
        self._cards.append(c_wh)

        layout.addWidget(grp_notify)

        # === Group 3: Appearance, Tray & Update ===
        grp_ui = SettingCardGroup("外观、托盘与软件更新", container)

        c_theme = SettingsRowCard("界面主题模式", "支持 Windows 11 原生深色 / 浅色与跟随系统主题", container)
        self.combo_theme = ComboBox(c_theme)
        self.combo_theme.addItems(["深色模式 (推荐)", "浅色模式", "跟随系统"])
        self.combo_theme.setFixedWidth(180)
        c_theme.add_control(self.combo_theme)
        grp_ui.addSettingCard(c_theme)
        self._cards.append(c_theme)

        c_tray = SettingsRowCard(
            "点击关闭按钮时的行为",
            "可选择每次询问、驻留后台系统托盘或直接退出应用",
            container,
        )
        self.combo_close_action = ComboBox(c_tray)
        self.combo_close_action.addItems(["每次询问 (默认)", "驻留后台托盘", "直接退出应用"])
        self.combo_close_action.setFixedWidth(180)
        c_tray.add_control(self.combo_close_action)
        grp_ui.addSettingCard(c_tray)
        self._cards.append(c_tray)

        c_upd = SettingsRowCard(
            f"软件更新（当前 v{self.state.current_version}）",
            "自动检测 GitHub 新版本；便携版优先下载约 1-2 MB 增量热更包，保留个人配置与云游戏登录态",
            container,
        )
        self.chk_auto_update = CheckBox("启动检查", c_upd)
        self.combo_mirror = ComboBox(c_upd)
        self.combo_mirror.addItems(["自动加速 (推荐)", "GitHub 直连"])
        self.combo_mirror.setFixedWidth(145)
        self.btn_check_update = PushButton(FluentIcon.SYNC, "检查更新", c_upd)
        c_upd.add_control(self.chk_auto_update)
        c_upd.add_control(self.combo_mirror)
        c_upd.add_control(self.btn_check_update)
        grp_ui.addSettingCard(c_upd)
        self._cards.append(c_upd)

        layout.addWidget(grp_ui)

        # Shortcuts + Auto-save status bar
        bot = QHBoxLayout()
        bot.setSpacing(10)
        self.btn_open_root = PushButton(FluentIcon.FOLDER, "打开项目目录", container)
        self.btn_open_caps = PushButton(FluentIcon.PHOTO, "打开截图目录", container)
        self.btn_replay_guide = PushButton(FluentIcon.HELP, "新手引导", container)
        self.autosave_hint = CaptionLabel("所有设置修改后自动保存", container)
        bot.addWidget(self.btn_open_root)
        bot.addWidget(self.btn_open_caps)
        bot.addWidget(self.btn_replay_guide)
        bot.addStretch(1)
        bot.addWidget(self.autosave_hint)
        layout.addLayout(bot)
        layout.addStretch(1)

        self._loading = False
        self._user_cfg_timer = QTimer(self)
        self._user_cfg_timer.setSingleShot(True)
        self._user_cfg_timer.setInterval(400)
        self._user_cfg_timer.timeout.connect(self._flush_user_config)

        self._cdp_timer = QTimer(self)
        self._cdp_timer.setSingleShot(True)
        self._cdp_timer.setInterval(350)
        self._cdp_timer.timeout.connect(self._flush_cdp_port)

        self._native_path_timer = QTimer(self)
        self._native_path_timer.setSingleShot(True)
        self._native_path_timer.setInterval(400)
        self._native_path_timer.timeout.connect(self._flush_native_path)

        self._hint_reset_timer = QTimer(self)
        self._hint_reset_timer.setSingleShot(True)
        self._hint_reset_timer.setInterval(2000)
        self._hint_reset_timer.timeout.connect(self._reset_autosave_hint)

        self._load_values()
        self._connect_signals()
        self.refresh_theme()

    def _sync_mode_visibility(self, ctrl: str) -> None:
        is_native = ctrl == "native"
        self.grp_native.setVisible(is_native)
        self.grp_cloud.setVisible(not is_native)
        if self.c_cdp is not None:
            self.c_cdp.setVisible(not is_native)

    def _load_values(self) -> None:
        self._loading = True
        try:
            gs = self.state.gui_settings
            ucfg = self.state.get_user_config()
            ctrl = str(gs.get("controller", "auto"))

            if self.state.is_release_mode:
                self.combo_ctrl.setCurrentIndex(1 if ctrl == "native" else 0)
            else:
                ctrl_map = {"auto": 0, "cloud": 1, "cdp": 2, "native": 3}
                self.combo_ctrl.setCurrentIndex(ctrl_map.get(ctrl, 0))
            self.spin_cdp.setValue(int(gs.get("cdp_port", 9229)))
            self.sw_draw.setChecked(bool(gs.get("save_draw", False)))

            # Native settings
            self.edit_native_path.setText(str(gs.get("native_launch_path") or ""))
            self.sw_native_auto_launch.setChecked(bool(gs.get("native_auto_launch", False)))
            self.chk_native_click_launcher.setChecked(bool(gs.get("native_auto_click_launcher", True)))
            self.sw_native_focus.setChecked(bool(gs.get("native_focus_before_action", True)))
            self.sw_native_overlay.setChecked(bool(gs.get("native_overlay_enabled", True)))
            self.chk_native_overlay_ct.setChecked(bool(gs.get("native_overlay_click_through", True)))
            self.sw_native_minimize.setChecked(bool(gs.get("native_minimize_on_wait", False)))
            self.sw_native_fix_display.setChecked(bool(gs.get("native_auto_fix_fullscreen_res", True)))
            self._update_display_guard_ui(self.state.native_display_report)
            sc_keys = [k for k, _ in NATIVE_SCREENCAP_OPTIONS]
            in_keys = [k for k, _ in NATIVE_INPUT_OPTIONS]
            sc_val = str(gs.get("native_screencap", "auto"))
            in_val = str(gs.get("native_input", "seize"))
            self.combo_native_sc.setCurrentIndex(sc_keys.index(sc_val) if sc_val in sc_keys else 0)
            self.combo_native_in.setCurrentIndex(in_keys.index(in_val) if in_val in in_keys else 0)

            theme_map = {"dark": 0, "light": 1, "auto": 2}
            self.combo_theme.setCurrentIndex(theme_map.get(str(gs.get("theme", "dark")), 0))
            self._sync_close_action_combo(gs)
            self.chk_auto_update.setChecked(bool(gs.get("auto_check_update", True)))
            self.combo_mirror.setCurrentIndex(1 if str(gs.get("update_mirror_mode", "auto")) == "direct" else 0)

            self.sw_auto_exit.setChecked(bool(ucfg.get("auto_exit_cloud_on_wait", True)))
            self.spin_keepalive.setValue(int(ucfg.get("cloud_keepalive_interval") or 180))
            native_exit_on = bool(ucfg.get("auto_exit_native_on_wait", False))
            self.sw_native_auto_exit.setChecked(native_exit_on)
            min_wait_sec = int(ucfg.get("native_exit_min_wait") or 1200)
            self.spin_native_exit_min.setValue(max(1, min(240, int(round(min_wait_sec / 60.0)))))
            wake_lead_sec = int(ucfg.get("native_wake_lead_seconds") or 180)
            self.spin_native_wake_lead.setValue(max(60, min(600, wake_lead_sec)))
            self._sync_native_exit_param_enabled(native_exit_on)
            self.spin_native_keepalive.setValue(int(ucfg.get("native_keepalive_interval") or 0))
            self.spin_retry.setValue(int(ucfg.get("stash_full_retry_interval") or 1800))
            self.edit_webhook.setText(str(ucfg.get("notify_webhook_url") or ""))
            self._sync_mode_visibility(ctrl)
        finally:
            self._loading = False

    def _connect_signals(self) -> None:
        self.combo_ctrl.currentIndexChanged.connect(self._on_ctrl_changed)
        self.spin_cdp.valueChanged.connect(self._schedule_cdp_save)
        self.sw_draw.checkedChanged.connect(self._on_draw_changed)

        self.btn_relaunch_admin.clicked.connect(self.state.relaunch_as_admin)
        self.edit_native_path.textChanged.connect(self._schedule_native_path_save)
        self.edit_native_path.editingFinished.connect(self._flush_native_path)
        self.btn_native_browse.clicked.connect(self._on_browse_native_path)
        self.btn_native_detect.clicked.connect(self._on_detect_native_path)
        self.sw_native_auto_launch.checkedChanged.connect(self._on_native_toggle_changed)
        self.chk_native_click_launcher.stateChanged.connect(self._on_native_toggle_changed)
        self.sw_native_focus.checkedChanged.connect(self._on_native_toggle_changed)
        self.sw_native_overlay.checkedChanged.connect(self._on_native_overlay_enabled_changed)
        self.chk_native_overlay_ct.stateChanged.connect(self._on_native_toggle_changed)
        self.btn_native_overlay_preview.clicked.connect(self.preview_native_overlay_requested.emit)
        self.btn_native_overlay_reset.clicked.connect(self.reset_native_overlay_pos_requested.emit)
        self.sw_native_minimize.checkedChanged.connect(self._on_native_toggle_changed)
        self.sw_native_fix_display.checkedChanged.connect(self._on_native_toggle_changed)
        self.btn_native_fix_display.clicked.connect(self.state.fix_native_display_to_windowed)
        self.btn_native_restore_display.clicked.connect(self.state.restore_native_display_backup)
        self.state.native_display_updated.connect(self._update_display_guard_ui)
        self.combo_native_sc.currentIndexChanged.connect(self._on_native_backend_changed)
        self.combo_native_in.currentIndexChanged.connect(self._on_native_backend_changed)

        self.sw_auto_exit.checkedChanged.connect(self._flush_user_config)
        self.spin_keepalive.valueChanged.connect(self._schedule_user_cfg_save)
        self.sw_native_auto_exit.checkedChanged.connect(self._on_native_auto_exit_toggled)
        self.spin_native_exit_min.valueChanged.connect(self._schedule_user_cfg_save)
        self.spin_native_wake_lead.valueChanged.connect(self._schedule_user_cfg_save)
        self.spin_native_keepalive.valueChanged.connect(self._schedule_user_cfg_save)
        self.spin_retry.valueChanged.connect(self._schedule_user_cfg_save)
        self.edit_webhook.textChanged.connect(self._schedule_user_cfg_save)
        self.edit_webhook.editingFinished.connect(self._flush_user_config)
        self.btn_copy_wh_kw.clicked.connect(self._on_copy_webhook_keyword)
        self.btn_test_wh.clicked.connect(lambda: self.state.test_webhook(self.edit_webhook.text()))

        self.combo_theme.currentIndexChanged.connect(self._on_theme_selected)
        self.combo_close_action.currentIndexChanged.connect(self._on_close_action_selected)
        self.chk_auto_update.stateChanged.connect(self._on_auto_update_toggled)
        self.combo_mirror.currentIndexChanged.connect(self._on_mirror_selected)
        self.btn_check_update.clicked.connect(self._on_manual_check_update)
        self.state.update_check_finished.connect(self._on_update_check_done)
        self.state.update_check_failed.connect(self._on_update_check_done)
        self.state.settings_updated.connect(self._on_external_settings_updated)
        self.state.user_config_updated.connect(self._on_external_user_config_updated)

        self.btn_open_root.clicked.connect(lambda: os.startfile(str(PROJECT_ROOT)))
        self.btn_open_caps.clicked.connect(self._open_captures_dir)
        self.btn_replay_guide.clicked.connect(self.replay_onboarding_requested.emit)

    def _mark_saved(self) -> None:
        self.autosave_hint.setText("✓ 已自动保存")
        self.autosave_hint.setStyleSheet("color: #34D399; font-weight: 600;")
        self._hint_reset_timer.start()

    def _reset_autosave_hint(self) -> None:
        pal = surface_palette()
        self.autosave_hint.setText("所有设置修改后自动保存")
        self.autosave_hint.setStyleSheet(f"color: {pal['muted']};")

    def _sync_close_action_combo(self, gs: dict) -> None:
        close_map = {"ask": 0, "tray": 1, "exit": 2}
        idx = close_map.get(str(gs.get("close_action", "ask")), 0)
        self.combo_close_action.blockSignals(True)
        self.combo_close_action.setCurrentIndex(idx)
        self.combo_close_action.blockSignals(False)

    def _on_copy_webhook_keyword(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(WEBHOOK_KEYWORD)
        self.state.toast_requested.emit(
            "success",
            "已复制安全关键词",
            f"已复制 {WEBHOOK_KEYWORD}，可直接粘贴到钉钉 / 飞书机器人安全设置",
        )

    def _on_external_settings_updated(self, gs: dict) -> None:
        prev_loading = self._loading
        self._loading = True
        try:
            self._sync_close_action_combo(gs)
            ctrl = str(gs.get("controller", "auto"))
            self.combo_ctrl.blockSignals(True)
            if self.state.is_release_mode:
                self.combo_ctrl.setCurrentIndex(1 if ctrl == "native" else 0)
            else:
                ctrl_map = {"auto": 0, "cloud": 1, "cdp": 2, "native": 3}
                self.combo_ctrl.setCurrentIndex(ctrl_map.get(ctrl, 0))
            self.combo_ctrl.blockSignals(False)

            new_path = str(gs.get("native_launch_path") or "")
            if self.edit_native_path.text() != new_path:
                self.edit_native_path.setText(new_path)
            self.sw_native_auto_launch.setChecked(bool(gs.get("native_auto_launch", False)))
            self.chk_native_click_launcher.setChecked(bool(gs.get("native_auto_click_launcher", True)))
            self.sw_native_overlay.setChecked(bool(gs.get("native_overlay_enabled", True)))
            self.chk_native_overlay_ct.setChecked(bool(gs.get("native_overlay_click_through", True)))
            self.sw_native_fix_display.setChecked(bool(gs.get("native_auto_fix_fullscreen_res", True)))
            self._sync_mode_visibility(ctrl)
        finally:
            self._loading = prev_loading

    def _on_ctrl_changed(self, idx: int) -> None:
        if self._loading:
            return
        if self.state.is_release_mode:
            ctrl = "native" if idx == 1 else "cloud"
        else:
            ctrl = {0: "auto", 1: "cloud", 2: "cdp", 3: "native"}.get(idx, "auto")
        self._sync_mode_visibility(ctrl)
        self.state.save_gui_settings({"controller": ctrl})
        self._mark_saved()

    def _schedule_native_path_save(self, *_args) -> None:
        if self._loading:
            return
        self._native_path_timer.start()

    def _flush_native_path(self) -> None:
        if self._loading:
            return
        self._native_path_timer.stop()
        self.state.save_gui_settings({"native_launch_path": self.edit_native_path.text().strip()})
        self.state.inspect_native_display_config_now()
        self._mark_saved()

    def set_native_overlay_visible(self, visible: bool) -> None:
        self.btn_native_overlay_preview.setText("隐藏悬浮窗" if visible else "显示悬浮窗")

    def _update_display_guard_ui(self, report: object) -> None:
        if report is None:
            self.btn_native_restore_display.setEnabled(False)
            return
        self.c_native_display_guard.desc_lbl.setText(getattr(report, "summary_text", ""))
        self.btn_native_restore_display.setEnabled(bool(getattr(report, "has_backup", False)))

    def _on_browse_native_path(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "选择《三角洲行动》启动器或 WeGame 可执行文件",
            self.edit_native_path.text().strip() or str(PROJECT_ROOT),
            "可执行文件与快捷方式 (*.exe *.lnk *.bat);;所有文件 (*.*)",
        )
        if file_path:
            self.edit_native_path.setText(file_path)
            self._flush_native_path()

    def _on_detect_native_path(self) -> None:
        found = self.state.detect_native_launch_paths()
        if not found:
            self.state.toast_requested.emit(
                "warning",
                "未自动探测到启动器",
                "未能从常见目录与注册表找到官方启动器或 WeGame，请点击「浏览」手动选择",
            )
            return
        best = found[0]
        self.edit_native_path.setText(best["path"])
        self._flush_native_path()
        self.state.toast_requested.emit(
            "success",
            f"已探测到 {best['label']}",
            best["path"],
        )

    def _on_native_overlay_enabled_changed(self, checked: bool) -> None:
        if self._loading:
            return
        updates: dict[str, object] = {"native_overlay_enabled": bool(checked)}
        if not checked:
            updates["native_overlay_visible"] = False
        self.state.save_gui_settings(updates)
        self._mark_saved()

    def _on_native_toggle_changed(self, *_args) -> None:
        if self._loading:
            return
        self.state.save_gui_settings(
            {
                "native_auto_launch": bool(self.sw_native_auto_launch.isChecked()),
                "native_auto_click_launcher": bool(self.chk_native_click_launcher.isChecked()),
                "native_focus_before_action": bool(self.sw_native_focus.isChecked()),
                "native_overlay_enabled": bool(self.sw_native_overlay.isChecked()),
                "native_overlay_click_through": bool(self.chk_native_overlay_ct.isChecked()),
                "native_minimize_on_wait": bool(self.sw_native_minimize.isChecked()),
                "native_auto_fix_fullscreen_res": bool(self.sw_native_fix_display.isChecked()),
            }
        )
        self._mark_saved()

    def _on_native_backend_changed(self, *_args) -> None:
        if self._loading:
            return
        sc_idx = self.combo_native_sc.currentIndex()
        in_idx = self.combo_native_in.currentIndex()
        sc_key = NATIVE_SCREENCAP_OPTIONS[sc_idx][0] if 0 <= sc_idx < len(NATIVE_SCREENCAP_OPTIONS) else "auto"
        in_key = NATIVE_INPUT_OPTIONS[in_idx][0] if 0 <= in_idx < len(NATIVE_INPUT_OPTIONS) else "seize"
        self.state.save_gui_settings({"native_screencap": sc_key, "native_input": in_key})
        self._mark_saved()

    def _sync_native_exit_param_enabled(self, enabled: bool) -> None:
        self.spin_native_exit_min.setEnabled(bool(enabled))
        self.spin_native_wake_lead.setEnabled(bool(enabled))

    def _on_external_user_config_updated(self, updates: dict) -> None:
        prev_loading = self._loading
        self._loading = True
        try:
            if "auto_exit_native_on_wait" in updates:
                val = bool(updates["auto_exit_native_on_wait"])
                self.sw_native_auto_exit.setChecked(val)
                self._sync_native_exit_param_enabled(val)
            if "native_exit_min_wait" in updates:
                mins = max(1, min(240, int(round(int(updates["native_exit_min_wait"]) / 60.0))))
                self.spin_native_exit_min.setValue(mins)
            if "native_wake_lead_seconds" in updates:
                secs = max(60, min(600, int(updates["native_wake_lead_seconds"])))
                self.spin_native_wake_lead.setValue(secs)
        finally:
            self._loading = prev_loading

    def _on_native_auto_exit_toggled(self, checked: bool) -> None:
        if self._loading:
            return
        self._sync_native_exit_param_enabled(checked)
        path_txt = self.edit_native_path.text().strip()
        if checked and not path_txt:
            self.state.toast_requested.emit(
                "warning",
                "请先配置启动器路径",
                "已保存开关，但需配置上方「本地启动器 / WeGame 路径」后才会在等待期自动关闭并到期重启",
            )
        elif checked and not self.sw_native_auto_launch.isChecked():
            self.sw_native_auto_launch.setChecked(True)
            self.state.save_gui_settings({"native_auto_launch": True})
        self._flush_user_config()

    def _schedule_cdp_save(self, _val: int) -> None:
        if self._loading:
            return
        self._cdp_timer.start()

    def _flush_cdp_port(self) -> None:
        if self._loading:
            return
        self.state.save_gui_settings({"cdp_port": int(self.spin_cdp.value())})
        self._mark_saved()

    def _on_draw_changed(self, checked: bool) -> None:
        if self._loading:
            return
        self.state.save_gui_settings({"save_draw": bool(checked)})
        self._mark_saved()

    def _schedule_user_cfg_save(self, *_args) -> None:
        if self._loading:
            return
        self._user_cfg_timer.start()

    def _flush_user_config(self) -> None:
        if self._loading:
            return
        self._user_cfg_timer.stop()
        self.state.save_user_config_fields(
            {
                "auto_exit_cloud_on_wait": bool(self.sw_auto_exit.isChecked()),
                "cloud_keepalive_interval": int(self.spin_keepalive.value()),
                "auto_exit_native_on_wait": bool(self.sw_native_auto_exit.isChecked()),
                "native_exit_min_wait": int(self.spin_native_exit_min.value()) * 60,
                "native_wake_lead_seconds": int(self.spin_native_wake_lead.value()),
                "native_keepalive_interval": int(self.spin_native_keepalive.value()),
                "stash_full_retry_interval": int(self.spin_retry.value()),
                "notify_webhook_url": self.edit_webhook.text().strip(),
            }
        )
        self._mark_saved()

    def _on_close_action_selected(self, idx: int) -> None:
        if self._loading:
            return
        action = {0: "ask", 1: "tray", 2: "exit"}.get(idx, "ask")
        self.state.save_gui_settings({"close_action": action})
        self._mark_saved()

    def _on_auto_update_toggled(self, _state: int) -> None:
        if self._loading:
            return
        self.state.save_gui_settings({"auto_check_update": bool(self.chk_auto_update.isChecked())})
        self._mark_saved()

    def _on_mirror_selected(self, idx: int) -> None:
        if self._loading:
            return
        mode = "direct" if idx == 1 else "auto"
        self.state.save_gui_settings({"update_mirror_mode": mode})
        self._mark_saved()

    def _on_manual_check_update(self) -> None:
        self.btn_check_update.setEnabled(False)
        self.btn_check_update.setText("检查中...")
        self.state.check_for_updates(manual=True)

    def _on_update_check_done(self, *_args) -> None:
        self.btn_check_update.setEnabled(True)
        self.btn_check_update.setText("检查更新")

    def refresh_theme(self) -> None:
        for c in self._cards:
            c.refresh_theme()
        self._reset_autosave_hint()

    def _on_theme_selected(self, idx: int) -> None:
        if self._loading:
            return
        mode = {0: "dark", 1: "light", 2: "auto"}.get(idx, "dark")
        self.state.save_gui_settings({"theme": mode})
        self.theme_changed.emit(mode)
        self._mark_saved()

    def _open_captures_dir(self) -> None:
        env = str(self.state.gui_settings.get("env", "prod"))
        target = PROJECT_ROOT / "captures" / ("dev" if env == "dev" else "")
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))
