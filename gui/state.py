from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QThread, QTimer, Signal
from PySide6.QtGui import QImage
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedSeq

from agent.accounts import (
    DEFAULT_ACCOUNT_ID,
    AccountPaths,
    CloudAccount,
    create_account as create_cloud_account_record,
    delete_account as delete_cloud_account_record,
    get_account_paths,
    load_accounts_registry,
    load_effective_user_config,
    normalize_account_id,
    save_account_department_queue,
    set_active_account as persist_active_account,
    update_account as update_cloud_account_record,
)
from agent.craft_service import (
    DEPARTMENTS,
    DEPARTMENT_LABELS,
    PROJECT_ROOT,
    USER_CONFIG_PATH,
    load_static_config,
    load_user_config,
)
from agent.native_client import (
    NATIVE_GAME_WINDOW_REGEX,
    NativeDisplayConfigReport,
    backup_and_switch_display_to_windowed,
    capture_native_hwnd_bgra,
    check_uipi_mismatch,
    discover_native_launch_paths,
    ensure_window_ready_for_interaction,
    find_launcher_window,
    find_native_game_window,
    get_native_display_backup_meta,
    has_native_display_backup,
    inspect_native_display_config,
    is_process_admin,
    launch_native_client,
    relaunch_gui_as_admin,
    restore_native_display_config,
)
from agent.notify import format_webhook_message, send_webhook_notification
from agent.profit_service import (
    PROFIT_EXCLUDE_PATH,
    PROFIT_PLAN_PATH,
    add_persisted_exclude,
    fetch_best_hourly_plan,
    load_cached_profit_plan,
    load_persisted_excludes,
    sync_plan_to_user_config,
)
from agent.updater import UpdateInfo, check_for_updates, get_current_version
from gui.log_formatter import LogEntry, format_log_entry
from launch_cloud_shell import (
    WEBVIEW2_DOWNLOAD_URL,
    detect_dead_local_system_proxy,
    is_webview2_installed,
)


GUI_SETTINGS_PATH = PROJECT_ROOT / "config" / "gui_settings.json"
STASH_ALERT_PATH = PROJECT_ROOT / "config" / "stash_alert.json"
BENCH_STATE_PATH = PROJECT_ROOT / "config" / "bench_state.json"
RELEASE_MODE_PATH = PROJECT_ROOT / "config" / "release_mode.json"
GUI_SESSION_LOG_PATH = PROJECT_ROOT / "debug" / "gui_session.log"
_GUI_SESSION_ROTATE_BYTES = 2 * 1024 * 1024
_GUI_SESSION_KEEP_BYTES = 1024 * 1024
_RE_LOG_SPAM_SIG = re.compile(r"^\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+\]\[[A-Z]{3}\]\[Px\d+\]\[Tx\d+\]")


def load_release_info() -> tuple[bool, str]:
    """检测是否为正式发布包（存在 config/release_mode.json 且 release=true）。"""
    if not RELEASE_MODE_PATH.is_file():
        return False, "dev"
    try:
        data = json.loads(RELEASE_MODE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("release"):
            return True, str(data.get("version") or "1.0.0")
    except Exception:
        pass
    return False, "dev"

PREVIEW_REFRESH_PRESETS: tuple[tuple[int, str], ...] = (
    (333, "每 1/3 秒（实时）"),
    (1000, "每秒 1 次"),
    (5000, "每 5 秒 1 次"),
    (10000, "每 10 秒 1 次"),
)
_PREVIEW_PRESET_MS_SET = {ms for ms, _ in PREVIEW_REFRESH_PRESETS}


def normalize_preview_interval_ms(gui_settings: dict[str, Any]) -> int:
    """将配置中的预览间隔规范到合法预设毫秒值（兼容旧版秒级 preview_refresh_interval）。"""
    raw_ms = gui_settings.get("preview_refresh_interval_ms")
    if isinstance(raw_ms, (int, float)) and int(raw_ms) in _PREVIEW_PRESET_MS_SET:
        return int(raw_ms)
    raw_sec = gui_settings.get("preview_refresh_interval")
    if isinstance(raw_sec, (int, float)) and raw_sec > 0:
        ms_val = int(round(float(raw_sec) * 1000))
        # 映射到最接近的预设项
        return min((ms for ms, _ in PREVIEW_REFRESH_PRESETS), key=lambda p: abs(p - ms_val))
    return 5000


DEFAULT_GUI_SETTINGS: dict[str, Any] = {
    "env": "prod",
    "controller": "auto",
    "cdp_port": 9229,
    "plan_mode": "profit",
    "profit_level": "all",
    "save_draw": False,
    "theme": "dark",
    "accent_color": "#00C896",
    "close_action": "ask",  # ask | tray | exit
    "preview_auto_refresh": False,
    "preview_refresh_interval_ms": 5000,
    "auto_check_update": True,
    "update_mirror_mode": "auto",  # auto | direct | custom
    "update_mirror_url": "",
    "onboarding_completed": False,
    # 本地 PC 客户端专属配置
    "native_screencap": "auto",
    "native_input": "seize",
    "native_launch_path": "",
    "native_auto_launch": False,
    "native_auto_click_launcher": True,
    "native_focus_before_action": True,
    "native_minimize_on_wait": False,
    "native_auto_fix_fullscreen_res": True,
    "native_window_regex": NATIVE_GAME_WINDOW_REGEX,
    "native_overlay_enabled": True,
    "native_overlay_visible": False,
    "native_overlay_click_through": True,
    "native_overlay_opacity": 88,
    "native_overlay_pos": None,
    "native_overlay_compact": False,
    # 云游戏多账号轮换开关
    "cloud_multi_account_rotation": False,
}


@dataclass
class BenchState:
    dep: str
    status: str = "unknown"  # unknown | crafting | idle | completed | stash_full | unbuilt
    remaining_sec: int = 0
    finish_ts: float = 0.0
    item_name: str = ""
    note: str = ""
    level: int | None = None


class CloudShellLaunchWorker(QThread):
    """异步启动云游戏外壳并校验窗口是否真正拉起，避免进程闪退/缺 WebView2 时误报“已启动”。"""

    succeeded = Signal(int, str)  # hwnd, warning_msg
    failed = Signal(str)

    def __init__(
        self,
        env_name: str,
        account_id: str = DEFAULT_ACCOUNT_ID,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.env_name = env_name
        self.account_id = normalize_account_id(account_id)

    def run(self) -> None:
        if not is_webview2_installed():
            self.failed.emit(
                "未检测到 Microsoft Edge WebView2 Runtime，云游戏外壳无法启动。"
                f"请先下载安装：{WEBVIEW2_DOWNLOAD_URL}"
            )
            return

        dead_proxy = detect_dead_local_system_proxy()
        warn_msg = (
            f"检测到本机残留失效系统代理 ({dead_proxy})，已自动为云游戏外壳绕过失效代理防白屏"
            if dead_proxy
            else ""
        )

        # 若目标窗口已存在，直接复用并置前
        existing_hwnd = _find_preview_hwnd(self.env_name, "cloud", account_id=self.account_id)
        if existing_hwnd:
            try:
                user32 = ctypes.windll.user32
                if user32.IsIconic(existing_hwnd):
                    user32.ShowWindow(existing_hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(existing_hwnd)
            except Exception:
                pass
            self.succeeded.emit(existing_hwnd, warn_msg)
            return

        cmd = [
            _resolve_python_exe(),
            "-X",
            "utf8",
            str(PROJECT_ROOT / "launch_cloud_shell.py"),
            "--env",
            self.env_name,
            "--account",
            self.account_id,
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(PROJECT_ROOT),
                env=_utf8_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            self.failed.emit(f"无法启动外壳进程: {exc}")
            return

        deadline = time.time() + 10.0
        while time.time() < deadline:
            hwnd = _find_preview_hwnd(self.env_name, "cloud", account_id=self.account_id)
            if hwnd:
                self.succeeded.emit(hwnd, warn_msg)
                return
            rc = proc.poll()
            if rc is not None and rc != 0:
                out_raw = b""
                try:
                    if proc.stdout:
                        out_raw = proc.stdout.read() or b""
                except Exception:
                    pass
                detail = _decode_bytes_line(out_raw).strip()
                self.failed.emit(detail or f"云游戏外壳异常退出 (exit={rc})，请检查是否被杀毒软件拦截或缺少 WebView2 Runtime。")
                return
            time.sleep(0.25)

        self.failed.emit(
            "已执行启动命令但 10 秒内未检测到云游戏外壳窗口，请检查 cloud-shell/maaend-cloud.exe "
            "是否被杀毒软件拦截，或确认已安装 Microsoft Edge WebView2 Runtime。"
        )


class ProfitFetchWorker(QThread):
    finished_plan = Signal(dict)
    failed = Signal(str)

    def __init__(
        self,
        level: str = "all",
        top_n: int = 15,
        account_id: str = DEFAULT_ACCOUNT_ID,
        department_levels: dict[str, int | str] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.level = level
        self.top_n = top_n
        self.account_id = normalize_account_id(account_id)
        self.department_levels = dict(department_levels) if department_levels else None

    def run(self) -> None:
        try:
            acc_paths = get_account_paths(self.account_id)
            plan = fetch_best_hourly_plan(
                level=self.level,
                department_levels=self.department_levels,
                top_n=self.top_n,
                save_path=acc_paths.profit_plan_path,
                exclude_path=acc_paths.profit_exclude_path,
            )
            self.finished_plan.emit(plan)
        except Exception as exc:
            self.failed.emit(str(exc))


def _resolve_python_exe() -> str:
    """即使 GUI 通过 pythonw.exe 启动，子进程也优先使用带标准输出管道的 python.exe。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        cand = exe.with_name("python.exe")
        if cand.is_file():
            return str(cand)
    return str(exe)


def _decode_bytes_line(raw: bytes) -> str:
    """优先按 UTF-8 解码，若遇到 Windows 原生 GBK/GB18030 输出则自动回退。"""
    raw = raw.rstrip(b"\r\n")
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _utf8_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


def _find_preview_hwnd(
    env_name: str,
    controller: str,
    *,
    account_id: str = DEFAULT_ACCOUNT_ID,
) -> int:
    """使用 Win32 EnumWindows 极速定位当前目标云游戏/本地客户端窗口句柄。"""
    user32 = ctypes.windll.user32
    if controller == "native":
        cls_pat = re.compile(r"^UnrealWindow$")
        title_pat = re.compile(r"三角洲行动")
    else:
        cls_pat = re.compile(r"^MaaEnd\.CloudShell$")
        acc_paths = get_account_paths(account_id, env_name=env_name)
        title_pat = re.compile(acc_paths.shell_window_regex)

    found = 0
    enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        nonlocal found
        if not user32.IsWindowVisible(hwnd):
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        title_buf = ctypes.create_unicode_buffer(512)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        user32.GetWindowTextW(hwnd, title_buf, 512)
        if cls_pat.search(cls_buf.value) and title_pat.search(title_buf.value):
            found = int(hwnd)
            return False
        return True

    user32.EnumWindows(enum_proc_t(_cb), 0)
    return found


def _capture_hwnd_to_qimage(hwnd: int) -> QImage | None:
    """使用 Win32 PrintWindow(PW_RENDERFULLCONTENT) 毫秒级后台内存抓帧（零子进程、零写盘、无 GDI 泄漏）。"""
    if not hwnd:
        return None
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    if user32.IsIconic(hwnd):
        return None

    rect = wintypes.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    w = int(rect.right - rect.left)
    h = int(rect.bottom - rect.top)
    if w < 64 or h < 64:
        return None

    hwnd_dc = user32.GetDC(hwnd)
    if not hwnd_dc:
        return None
    mem_dc = 0
    bmp = 0
    old_obj = 0
    try:
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        if not mem_dc:
            return None
        bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
        if not bmp:
            return None
        old_obj = gdi32.SelectObject(mem_dc, bmp)

        # PW_CLIENTONLY (1) | PW_RENDERFULLCONTENT (2) = 3；兼容 WebView2 硬件合成内容
        ok = user32.PrintWindow(hwnd, mem_dc, 3)
        if not ok:
            ok = user32.PrintWindow(hwnd, mem_dc, 2)
        if not ok:
            return None

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # 顶向下扫描，避免图像倒置
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        lines = gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        if lines != h:
            return None

        # .copy() 深拷贝脱离临时 buffer 生命周期，确保跨线程安全传递到主线程 UI
        img = QImage(buf.raw, w, h, w * 4, QImage.Format.Format_RGB32).copy()
        return img if not img.isNull() else None
    finally:
        if old_obj and mem_dc:
            gdi32.SelectObject(mem_dc, old_obj)
        if bmp:
            gdi32.DeleteObject(bmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        if hwnd_dc:
            user32.ReleaseDC(hwnd, hwnd_dc)


class FastPreviewWorker(QThread):
    """用于自动实时预览的进程内极速内存抓帧线程（支持 3 FPS / 333ms 实时更新且零磁盘写入）。"""

    frame_ready = Signal(object)  # QImage
    failed = Signal(str)

    def __init__(
        self,
        env_name: str,
        controller: str,
        native_window_regex: str = NATIVE_GAME_WINDOW_REGEX,
        account_id: str = DEFAULT_ACCOUNT_ID,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.env_name = env_name
        self.controller = controller
        self.native_window_regex = native_window_regex or NATIVE_GAME_WINDOW_REGEX
        self.account_id = normalize_account_id(account_id)

    def run(self) -> None:
        try:
            if self.controller == "native":
                win = find_native_game_window(window_regex=self.native_window_regex)
                if win is None:
                    self.failed.emit("未检测到本地游戏窗口")
                    return
                captured = capture_native_hwnd_bgra(win.hwnd)
                if captured is None:
                    self.failed.emit("本地窗口抓帧失败（可能已最小化）")
                    return
                w, h, raw = captured
                img = QImage(raw, w, h, w * 4, QImage.Format.Format_RGB32).copy()
                if img.isNull():
                    self.failed.emit("本地窗口抓帧为空")
                    return
                self.frame_ready.emit(img)
                return

            hwnd = _find_preview_hwnd(self.env_name, self.controller, account_id=self.account_id)
            if not hwnd:
                self.failed.emit("未检测到目标窗口")
                return
            img = _capture_hwnd_to_qimage(hwnd)
            if img is None:
                self.failed.emit("后台抓帧失败")
                return
            self.frame_ready.emit(img)
        except Exception as exc:
            self.failed.emit(str(exc))


class CaptureWorker(QThread):
    captured = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        env_name: str,
        controller: str,
        cdp_port: int,
        native_screencap: str = "auto",
        native_window_regex: str = NATIVE_GAME_WINDOW_REGEX,
        account_id: str = DEFAULT_ACCOUNT_ID,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.env_name = env_name
        self.controller = controller
        self.cdp_port = cdp_port
        self.native_screencap = native_screencap
        self.native_window_regex = native_window_regex or NATIVE_GAME_WINDOW_REGEX
        self.account_id = normalize_account_id(account_id)

    def run(self) -> None:
        try:
            cmd = [
                _resolve_python_exe(),
                "-X",
                "utf8",
                str(PROJECT_ROOT / "capture_screen.py"),
                "gui_snap",
                "--env",
                self.env_name,
                "--account",
                self.account_id,
                "--no-ocr",
            ]
            if self.controller != "auto":
                cmd.extend(["--controller", self.controller])
            if self.cdp_port:
                cmd.extend(["--cdp-port", str(self.cdp_port)])
            if self.controller == "native":
                cmd.extend(["--native-screencap", self.native_screencap])
                cmd.extend(["--native-window-regex", self.native_window_regex])
            proc = subprocess.run(
                cmd,
                cwd=str(PROJECT_ROOT),
                env=_utf8_subprocess_env(),
                capture_output=True,
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0:
                raw_err = proc.stderr or proc.stdout or b""
                lines = [_decode_bytes_line(l) for l in raw_err.splitlines() if l.strip()]
                self.failed.emit(lines[-1] if lines else f"截图失败 (exit={proc.returncode})")
                return
            latest = self._latest_path()
            if latest.is_file():
                self.captured.emit(str(latest))
            else:
                self.failed.emit("未生成最新截图文件")
        except Exception as exc:
            self.failed.emit(str(exc))

    def _latest_path(self) -> Path:
        return get_account_paths(self.account_id, env_name=self.env_name).capture_latest_path


class WebhookTestWorker(QThread):
    done = Signal(bool, str)

    def __init__(self, webhook_url: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.webhook_url = webhook_url.strip()

    def run(self) -> None:
        if not self.webhook_url:
            self.done.emit(False, "请先填写 Webhook 地址")
            return
        msg = format_webhook_message(
            "测试通知",
            f"告警 Webhook 连通正常 ({datetime.now().strftime('%H:%M:%S')})",
        )
        ok, detail = send_webhook_notification(
            self.webhook_url,
            title="MaaDeltaForce 测试通知",
            message=msg,
            timeout=8.0,
        )
        if ok:
            self.done.emit(True, "测试通知发送成功")
        else:
            self.done.emit(False, detail)


class UpdateCheckWorker(QThread):
    found_info = Signal(object, bool)  # UpdateInfo, manual
    failed = Signal(str, bool)  # error, manual

    def __init__(
        self,
        manual: bool = False,
        mirror_mode: str = "auto",
        custom_mirror: str = "",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.manual = manual
        self.mirror_mode = mirror_mode
        self.custom_mirror = custom_mirror

    def run(self) -> None:
        try:
            info = check_for_updates(
                mirror_mode=self.mirror_mode,
                custom_mirror=self.custom_mirror,
            )
            self.found_info.emit(info, self.manual)
        except Exception as exc:
            self.failed.emit(str(exc), self.manual)


class AppState(QObject):
    """全局业务状态与进程编排中心。"""

    log_received = Signal(str)
    log_entry_received = Signal(object)  # LogEntry
    task_state_changed = Signal(bool, str)  # running, task_label
    benches_updated = Signal()
    profit_plan_updated = Signal(dict)
    excludes_updated = Signal(dict)
    stash_alert_updated = Signal(dict)
    screenshot_updated = Signal(str)
    screenshot_image_updated = Signal(object)  # QImage (实时内存预览帧，零写盘)
    settings_updated = Signal(dict)
    user_config_updated = Signal(dict)
    toast_requested = Signal(str, str, str)  # level(info|success|warning|error), title, content
    update_check_finished = Signal(object, bool)  # UpdateInfo, manual
    update_check_failed = Signal(str, bool)  # err, manual
    native_status_updated = Signal(dict)
    native_display_updated = Signal(object)  # NativeDisplayConfigReport
    relaunch_admin_requested = Signal()
    accounts_updated = Signal(list, str)  # list[CloudAccount], active_account_id
    rotation_account_changed = Signal(str, str)  # account_id, account_name

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.is_release_mode, self.app_version = load_release_info()
        self.current_version: str = get_current_version()
        self.latest_update_info: UpdateInfo | None = None
        self._update_checking: bool = False
        self.static_cfg = load_static_config()
        self.gui_settings = self._load_gui_settings()
        self.active_account_id, self.accounts = load_accounts_registry()
        self.running_account_id: str = ""
        self._running_multi_account: bool = False
        if not self.is_native_mode:
            act = self.active_account
            self.gui_settings["profit_level"] = act.profit_level
            self.gui_settings["plan_mode"] = act.plan_mode
        init_paths = self.current_account_paths()
        self.profit_plan: dict[str, Any] = load_cached_profit_plan(path=init_paths.profit_plan_path) or {}
        self.excludes: dict[str, dict[str, Any]] = load_persisted_excludes(path=init_paths.profit_exclude_path)
        self.stash_alert: dict[str, Any] = self._load_stash_alert()
        self.benches: dict[str, BenchState] = {dep: BenchState(dep=dep) for dep in DEPARTMENTS}
        self.native_status: dict[str, Any] = {}
        self.native_display_report: NativeDisplayConfigReport | None = None
        self._native_probe_tick: int = 0
        self._saw_game_running_with_backup: bool = False
        self._game_exit_restore_countdown: int = 0
        self._exit_display_cleanup_done: bool = False

        self._runner_proc: QProcess | None = None
        self._current_task_label: str = ""
        self._stdout_buf: bytes = b""
        self._last_capture_mtime: float = 0.0
        self._last_alert_mtime: float = 0.0
        self._last_bench_mtime: float = 0.0
        self._capture_in_flight: bool = False
        self._cloud_sleeping_until: str = ""
        self._window_visible: bool = True
        self._workers: list[QThread] = []
        self._raw_log_history: list[str] = []
        self._last_log_spam_sig: str = ""
        self._log_spam_repeat_count: int = 0
        self._append_session_log_file(f"\n--- GUI 会话启动 ({datetime.now().strftime('%Y-%m-%d %H:%M:%S')}) ---")

        self._load_bench_state()
        self.log_received.connect(self._on_raw_log_received)

        # 1 秒心跳：驱动制造倒计时递减 + 监听截图/满仓告警文件更新
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(1000)
        self._tick_timer.timeout.connect(self._on_second_tick)
        self._tick_timer.start()

        # 实时画面预览自动刷新定时器（可选，最小化到托盘时自动暂停）
        self._preview_timer = QTimer(self)
        self._preview_timer.timeout.connect(self._on_preview_timer_tick)
        self._sync_preview_timer()

        self._poll_files(force=True)
        self._auto_restore_stale_display_backup_on_startup()
        self.refresh_native_status(silent=True)
        self.inspect_native_display_config_now()

    @property
    def is_native_mode(self) -> bool:
        return str(self.gui_settings.get("controller", "auto")) == "native"

    @property
    def is_admin(self) -> bool:
        return is_process_admin()

    @property
    def active_account(self) -> CloudAccount:
        for acc in self.accounts:
            if acc.id == self.active_account_id:
                return acc
        return self.accounts[0]

    def effective_account_id(self) -> str:
        """本地 PC 模式固定使用 default 路径；云游戏模式使用当前激活账号 ID。"""
        if self.is_native_mode:
            return DEFAULT_ACCOUNT_ID
        return normalize_account_id(self.active_account_id)

    def current_account_paths(self, account_id: str | None = None) -> AccountPaths:
        aid = self.effective_account_id() if account_id is None else normalize_account_id(account_id)
        env = "prod" if self.is_release_mode else str(self.gui_settings.get("env", "prod"))
        acc_name = next((a.name for a in self.accounts if a.id == aid), None)
        return get_account_paths(aid, env_name=env, account_name=acc_name)

    def reload_accounts(self) -> None:
        self.active_account_id, self.accounts = load_accounts_registry()
        self.accounts_updated.emit(list(self.accounts), self.active_account_id)

    def _reload_active_account_runtime_data(self) -> None:
        paths = self.current_account_paths()
        self.benches = {dep: BenchState(dep=dep) for dep in DEPARTMENTS}
        self._last_bench_mtime = 0.0
        self._last_alert_mtime = 0.0
        self._last_capture_mtime = 0.0
        self._load_bench_state()
        self.stash_alert = self._load_stash_alert()
        blocked = self.stash_alert.get("blocked_departments") or {}
        for dep in blocked:
            if dep in self.benches:
                self.benches[dep].status = "stash_full"
                self.benches[dep].note = str(blocked[dep].get("reason") or "仓库空间不足")
        self.excludes = load_persisted_excludes(path=paths.profit_exclude_path)
        self.profit_plan = load_cached_profit_plan(path=paths.profit_plan_path) or {}
        self.benches_updated.emit()
        self.stash_alert_updated.emit(self.stash_alert)
        self.excludes_updated.emit(self.excludes)
        self.profit_plan_updated.emit(self.profit_plan)
        self.user_config_updated.emit({"_account_switched": paths.account_id})
        cap = self._latest_capture_path()
        if cap.is_file():
            self._last_capture_mtime = cap.stat().st_mtime
            self.screenshot_updated.emit(str(cap))

    def switch_active_account(self, account_id: str, *, silent: bool = False) -> CloudAccount:
        target = persist_active_account(account_id)
        self.active_account_id, self.accounts = load_accounts_registry()
        if not self.is_native_mode:
            self.gui_settings["plan_mode"] = target.plan_mode
            self.gui_settings["profit_level"] = target.profit_level
            GUI_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            GUI_SETTINGS_PATH.write_text(
                json.dumps(self.gui_settings, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self.settings_updated.emit(dict(self.gui_settings))
        self.accounts_updated.emit(list(self.accounts), self.active_account_id)
        self._reload_active_account_runtime_data()
        if not silent:
            self.log_received.emit(f"[GUI] 已切换当前云游戏账号为【{target.name}】({target.id})")
            self.toast_requested.emit(
                "info",
                f"已切换账号：{target.name}",
                f"规划模式: {'联机最高时薪' if target.plan_mode == 'profit' else '静态队列'} · 等级: {target.profit_level}",
            )
        return target

    def create_cloud_account(
        self,
        name: str,
        *,
        profit_level: str = "all",
        plan_mode: str = "profit",
        enabled: bool = True,
    ) -> CloudAccount:
        acc = create_cloud_account_record(
            name,
            profit_level=profit_level,
            plan_mode=plan_mode,
            enabled=enabled,
        )
        self.active_account_id, self.accounts = load_accounts_registry()
        self.accounts_updated.emit(list(self.accounts), self.active_account_id)
        self.log_received.emit(f"[GUI] 已新增云游戏账号【{acc.name}】({acc.id})，已创建独立浏览器缓存目录")
        self.toast_requested.emit(
            "success",
            f"已添加账号：{acc.name}",
            "请点击该账号的「打开外壳登录」扫码登录一次，后续切换免重登",
        )
        return acc

    def update_cloud_account(
        self,
        account_id: str,
        *,
        name: str | None = None,
        enabled: bool | None = None,
        profit_level: str | None = None,
        plan_mode: str | None = None,
        silent: bool = True,
    ) -> CloudAccount:
        acc = update_cloud_account_record(
            account_id,
            name=name,
            enabled=enabled,
            profit_level=profit_level,
            plan_mode=plan_mode,
        )
        self.active_account_id, self.accounts = load_accounts_registry()
        if acc.id == self.active_account_id and not self.is_native_mode:
            changed_gs: dict[str, Any] = {}
            if profit_level is not None and self.gui_settings.get("profit_level") != acc.profit_level:
                changed_gs["profit_level"] = acc.profit_level
            if plan_mode is not None and self.gui_settings.get("plan_mode") != acc.plan_mode:
                changed_gs["plan_mode"] = acc.plan_mode
            if changed_gs:
                self.gui_settings.update(changed_gs)
                GUI_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
                GUI_SETTINGS_PATH.write_text(
                    json.dumps(self.gui_settings, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                self.settings_updated.emit(dict(self.gui_settings))
        self.accounts_updated.emit(list(self.accounts), self.active_account_id)
        if not silent:
            self.toast_requested.emit("success", "账号设置已保存", f"已更新账号【{acc.name}】配置")
        return acc

    def delete_cloud_account(self, account_id: str, *, delete_cache: bool = True) -> bool:
        target = next((a for a in self.accounts if a.id == account_id), None)
        was_active = account_id == self.active_account_id
        ok = delete_cloud_account_record(account_id, delete_cache=delete_cache)
        if not ok:
            return False
        self.active_account_id, self.accounts = load_accounts_registry()
        self.accounts_updated.emit(list(self.accounts), self.active_account_id)
        if was_active:
            self._reload_active_account_runtime_data()
        label = target.name if target else account_id
        self.log_received.emit(f"[GUI] 已删除云游戏账号【{label}】")
        self.toast_requested.emit("info", "已删除账号", f"已移除账号【{label}】" + ("及独立缓存" if delete_cache else ""))
        return True

    def refresh_native_status(self, *, silent: bool = True) -> dict[str, Any]:
        win_regex = str(self.gui_settings.get("native_window_regex") or NATIVE_GAME_WINDOW_REGEX)
        launch_path = str(self.gui_settings.get("native_launch_path") or "").strip()
        win = find_native_game_window(window_regex=win_regex)
        admin = is_process_admin()
        if win is None:
            launcher_win = find_launcher_window(launch_path)
            uipi_bad, uipi_msg = check_uipi_mismatch(launcher_win) if launcher_win is not None else (False, "")
            status = {
                "is_admin": admin,
                "window_found": False,
                "launcher_found": launcher_win is not None,
                "launcher_title": launcher_win.title if launcher_win is not None else "",
                "launcher_resolution": launcher_win.resolution_text if launcher_win is not None else "--",
                "hwnd": 0,
                "title": "",
                "resolution": "--",
                "is_16_9": None,
                "is_minimized": False,
                "uipi_mismatch": uipi_bad,
                "uipi_message": uipi_msg,
            }
        else:
            uipi_bad, uipi_msg = check_uipi_mismatch(win)
            status = {
                "is_admin": admin,
                "window_found": True,
                "launcher_found": False,
                "launcher_title": "",
                "launcher_resolution": "--",
                "hwnd": win.hwnd,
                "title": win.title,
                "resolution": win.resolution_text,
                "is_16_9": win.is_16_9,
                "is_minimized": win.is_minimized,
                "uipi_mismatch": uipi_bad,
                "uipi_message": uipi_msg,
            }
        self.native_status = status
        self.native_status_updated.emit(dict(status))
        if not silent:
            if not status["window_found"] and status.get("launcher_found"):
                if status["uipi_mismatch"]:
                    self.toast_requested.emit("warning", "已检测到 WeGame/启动器，但需管理员权限", status["uipi_message"])
                else:
                    self.toast_requested.emit(
                        "info",
                        "已检测到启动器 / WeGame 窗口",
                        f"{status['launcher_title']} ({status['launcher_resolution']})，启动收菜任务时将自动点击「启动」进入游戏",
                    )
            elif not status["window_found"]:
                self.toast_requested.emit(
                    "warning",
                    "未检测到本地客户端窗口",
                    "请先启动《三角洲行动》进入游戏，或在「设置」中配置启动器路径",
                )
            elif status["uipi_mismatch"]:
                self.toast_requested.emit("warning", "需要管理员权限", status["uipi_message"])
            elif status["is_16_9"] is False:
                self.toast_requested.emit(
                    "warning",
                    "分辨率非 16:9",
                    f"当前窗口客户区为 {status['resolution']}，建议设为 16:9 窗口化或无边框以保证识别精准",
                )
            else:
                self.toast_requested.emit(
                    "success",
                    "已检测到本地客户端",
                    f"窗口: {status['title']} | 分辨率: {status['resolution']}",
                )
        return status

    def launch_or_focus_native_client(self) -> None:
        win_regex = str(self.gui_settings.get("native_window_regex") or NATIVE_GAME_WINDOW_REGEX)
        win = find_native_game_window(window_regex=win_regex)
        if win is not None:
            ensure_window_ready_for_interaction(win.hwnd, bring_to_front=True)
            status = self.refresh_native_status(silent=True)
            if status.get("uipi_mismatch"):
                self.toast_requested.emit("warning", "已定位本地窗口，但需管理员权限", status["uipi_message"])
            elif status.get("is_16_9") is False:
                self.toast_requested.emit(
                    "warning",
                    "已置前本地客户端（非 16:9）",
                    f"当前分辨率 {status['resolution']}，建议在游戏内调整为 16:9 窗口化或无边框",
                )
            else:
                self.toast_requested.emit(
                    "success",
                    "已置前本地客户端",
                    f"{status['title']} ({status['resolution']})",
                )
            self.log_received.emit(f"[GUI] 已置前本地游戏窗口: {status['title']} ({status['resolution']})")
            return

        launch_path = str(self.gui_settings.get("native_launch_path") or "").strip()
        hidden_launcher = find_launcher_window(launch_path, include_hidden_tray=True)
        if hidden_launcher is not None:
            if bool(self.gui_settings.get("native_auto_fix_fullscreen_res", True)):
                changed, fix_msg, report = backup_and_switch_display_to_windowed(
                    launch_path,
                    allow_while_running=False,
                    trigger="manual_launch",
                )
                self.native_display_report = report
                self.native_display_updated.emit(report)
                if changed:
                    self._saw_game_running_with_backup = False
                    self._game_exit_restore_countdown = 0
                    self.log_received.emit(f"[GUI] {fix_msg}")
            ensure_window_ready_for_interaction(hidden_launcher.hwnd, bring_to_front=True)
            self.refresh_native_status(silent=True)
            self.log_received.emit(f"[GUI] 已唤醒 WeGame/启动器窗口: {hidden_launcher.title} ({hidden_launcher.resolution_text})")
            self.toast_requested.emit(
                "success",
                "已唤醒启动器窗口",
                f"{hidden_launcher.title} ({hidden_launcher.resolution_text})，可直接点击启动或启动收菜任务",
            )
            return
        if not launch_path:
            detected = discover_native_launch_paths()
            if detected:
                first = detected[0]
                self.toast_requested.emit(
                    "info",
                    "未配置启动器路径",
                    f"检测到本机存在 {first['label']}，请前往「设置 → 本地 PC 客户端设置」一键自动探测并保存",
                )
            else:
                self.toast_requested.emit(
                    "warning",
                    "未检测到运行中的本地游戏",
                    "请先手动启动《三角洲行动》，或在「设置」中配置官方启动器 / WeGame 路径",
                )
            return

        if bool(self.gui_settings.get("native_auto_fix_fullscreen_res", True)):
            changed, fix_msg, report = backup_and_switch_display_to_windowed(
                launch_path,
                allow_while_running=False,
                trigger="manual_launch",
            )
            self.native_display_report = report
            self.native_display_updated.emit(report)
            if changed:
                self._saw_game_running_with_backup = False
                self._game_exit_restore_countdown = 0
                self.log_received.emit(f"[GUI] {fix_msg}")
                self.toast_requested.emit("info", "已自动切为窗口化", fix_msg)

        ok, msg = launch_native_client(launch_path)
        if ok:
            self.log_received.emit(f"[GUI] {msg}")
            self.toast_requested.emit("success", "正在启动本地客户端", f"{msg}，进入游戏大厅后即可点击收菜")
        else:
            self.log_received.emit(f"[GUI] ❌ {msg}")
            self.toast_requested.emit("error", "启动本地客户端失败", msg)

    def inspect_native_display_config_now(self) -> NativeDisplayConfigReport:
        launch_path = str(self.gui_settings.get("native_launch_path") or "").strip()
        report = inspect_native_display_config(launch_path)
        self.native_display_report = report
        self.native_display_updated.emit(report)
        return report

    def fix_native_display_to_windowed(self) -> NativeDisplayConfigReport:
        launch_path = str(self.gui_settings.get("native_launch_path") or "").strip()
        changed, msg, report = backup_and_switch_display_to_windowed(
            launch_path,
            allow_while_running=False,
            trigger="manual",
        )
        self.native_display_report = report
        self.native_display_updated.emit(report)
        if changed:
            self._saw_game_running_with_backup = False
            self._game_exit_restore_countdown = 0
            self.log_received.emit(f"[GUI] {msg}")
            self.toast_requested.emit("success", "已备份并切换为窗口化", msg)
        elif report.needs_windowed_fix:
            self.log_received.emit(f"[GUI] ⚠️ {msg}")
            self.toast_requested.emit("warning", "暂未修改画面配置", msg)
        else:
            self.toast_requested.emit("info", "画面配置检查完成", msg)
        return report

    def restore_native_display_backup(self) -> None:
        ok, msg = restore_native_display_config(allow_while_running=False)
        self.inspect_native_display_config_now()
        if ok:
            self._saw_game_running_with_backup = False
            self._game_exit_restore_countdown = 0
            self.log_received.emit(f"[GUI] {msg}")
            self.toast_requested.emit("success", "已恢复原画面配置", msg)
        else:
            self.toast_requested.emit("warning", "无法恢复原配置", msg)

    def _auto_restore_stale_display_backup_on_startup(self) -> None:
        """启动 GUI 时若存在上次未恢复的画面配置备份且游戏当前未运行，自动还原原始画面配置。"""
        if not has_native_display_backup():
            return
        if find_native_game_window() is not None:
            self._saw_game_running_with_backup = True
            return
        ok, msg = restore_native_display_config(allow_while_running=False)
        if ok:
            self.log_received.emit(f"[GUI] 检测到上次未恢复的画面配置备份，已自动还原：{msg}")

    def cleanup_display_backup_on_exit(self) -> None:
        """
        用户主动关闭退出 GUI 时自动恢复原始画面配置：
        - 游戏已关闭：立即同步恢复原 INI 文件；
        - 游戏仍在运行：拉起零窗口一次性守候进程，等游戏进程退出落盘后自动恢复。
        """
        if self._exit_display_cleanup_done:
            return
        self._exit_display_cleanup_done = True
        if not has_native_display_backup():
            return
        win = find_native_game_window()
        if win is None:
            ok, msg = restore_native_display_config(allow_while_running=False)
            if ok:
                self._append_session_log_file(f"[{datetime.now().strftime('%H:%M:%S')}] [GUI] 退出前已自动恢复原始画面配置：{msg}")
            return
        # 游戏仍在运行：启动分离守候进程等待游戏退出后再恢复（防止被游戏关闭时覆盖）
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            subprocess.Popen(
                [
                    _resolve_python_exe(),
                    "-X",
                    "utf8",
                    str(PROJECT_ROOT / "maa_runner.py"),
                    "--wait-restore-native-display",
                    str(int(win.pid)),
                ],
                cwd=str(PROJECT_ROOT),
                env=_utf8_subprocess_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            self._append_session_log_file(
                f"[{datetime.now().strftime('%H:%M:%S')}] [GUI] 关闭 GUI 时游戏仍在运行 (PID={win.pid})，已启动后台守候进程，游戏退出后将自动恢复原始画面配置"
            )
        except Exception:
            pass

    def detect_native_launch_paths(self) -> list[dict[str, str]]:
        return discover_native_launch_paths()

    def quick_configure_native_client(self, *, custom_path: str = "") -> tuple[bool, str]:
        """一键探测并保存本地启动器路径，同时开启自动拉起、自动点启动与低分辨率全屏保护。"""
        chosen_path = str(custom_path or "").strip()
        chosen_label = "本地启动器"
        if not chosen_path:
            found = discover_native_launch_paths()
            if not found:
                return False, "未能自动探测到启动器，请手动选择启动器或 WeGame 路径"
            chosen_path = found[0]["path"]
            chosen_label = found[0]["label"]

        self.save_gui_settings(
            {
                "native_launch_path": chosen_path,
                "native_auto_launch": True,
                "native_auto_click_launcher": True,
                "native_auto_fix_fullscreen_res": True,
            }
        )
        self.inspect_native_display_config_now()
        self.refresh_native_status(silent=True)
        self.log_received.emit(f"[GUI] 一键配置完成：已设置 {chosen_label} ({chosen_path}) 并开启自动拉起与低分辨率全屏保护")
        self.toast_requested.emit(
            "success",
            "一键配置完成",
            f"已配置 {chosen_label}（{Path(chosen_path).name}）并开启自动拉起与全屏切窗口保护",
        )
        return True, chosen_path

    def relaunch_as_admin(self) -> bool:
        ok, msg = relaunch_gui_as_admin(PROJECT_ROOT)
        if ok:
            if not is_process_admin():
                self.log_received.emit(f"[GUI] {msg}")
                self.relaunch_admin_requested.emit()
            else:
                self.toast_requested.emit("info", "管理员权限", msg)
            return True
        self.toast_requested.emit("warning", "提权重启未完成", msg)
        return False

    # ---------- 设置与配置读写 ----------

    def _load_gui_settings(self) -> dict[str, Any]:
        merged = dict(DEFAULT_GUI_SETTINGS)
        if GUI_SETTINGS_PATH.is_file():
            try:
                data = json.loads(GUI_SETTINGS_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    merged.update(data)
            except Exception:
                pass
        if self.is_release_mode:
            merged["env"] = "prod"
            merged["save_draw"] = False
            if merged.get("controller") == "cdp":
                merged["controller"] = "auto"
        return merged

    def save_gui_settings(self, updates: dict[str, Any]) -> None:
        was_native = self.is_native_mode
        self.gui_settings.update(updates)
        if self.is_release_mode:
            self.gui_settings["env"] = "prod"
            self.gui_settings["save_draw"] = False
            if self.gui_settings.get("controller") == "cdp":
                self.gui_settings["controller"] = "auto"
        # 云游戏模式下修改规划模式或制造台等级时，同步写回当前激活账号的独立属性
        if not self.is_native_mode and ("plan_mode" in updates or "profit_level" in updates):
            try:
                update_cloud_account_record(
                    self.active_account_id,
                    plan_mode=str(self.gui_settings.get("plan_mode", "profit")) if "plan_mode" in updates else None,
                    profit_level=str(self.gui_settings.get("profit_level", "all")) if "profit_level" in updates else None,
                )
                self.active_account_id, self.accounts = load_accounts_registry()
                self.accounts_updated.emit(list(self.accounts), self.active_account_id)
            except Exception:
                pass
        GUI_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        GUI_SETTINGS_PATH.write_text(
            json.dumps(self.gui_settings, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.settings_updated.emit(dict(self.gui_settings))
        self._sync_preview_timer()
        if was_native != self.is_native_mode:
            self._reload_active_account_runtime_data()
        else:
            self._poll_files(force=True)
        if self.is_native_mode:
            self.refresh_native_status(silent=True)

    def get_user_config(self) -> dict[str, Any]:
        aid = self.effective_account_id()
        if aid == DEFAULT_ACCOUNT_ID:
            return load_user_config()
        return load_effective_user_config(aid, global_path=USER_CONFIG_PATH)

    def save_user_config_fields(self, updates: dict[str, Any]) -> None:
        ryaml = YAML()
        ryaml.indent(mapping=2, sequence=4, offset=2)
        ryaml.preserve_quotes = True
        ryaml.width = 120
        with USER_CONFIG_PATH.open("r", encoding="utf-8") as f:
            ucfg = ryaml.load(f) or {}
        for k, v in updates.items():
            ucfg[k] = v
        with USER_CONFIG_PATH.open("w", encoding="utf-8") as f:
            ryaml.dump(ucfg, f)
        self.user_config_updated.emit(dict(updates))

    def save_department_queue(self, dep: str, entries: list[tuple[str, int]]) -> None:
        aid = self.effective_account_id()
        if aid == DEFAULT_ACCOUNT_ID:
            ryaml = YAML()
            ryaml.indent(mapping=2, sequence=4, offset=2)
            ryaml.preserve_quotes = True
            ryaml.width = 120
            with USER_CONFIG_PATH.open("r", encoding="utf-8") as f:
                ucfg = ryaml.load(f) or {}
            if not entries:
                ucfg[dep] = None
            else:
                seq = CommentedSeq()
                for name, qty in entries:
                    row = CommentedSeq([str(name), int(qty)])
                    row.fa.set_flow_style()
                    seq.append(row)
                ucfg[dep] = seq
            with USER_CONFIG_PATH.open("w", encoding="utf-8") as f:
                ryaml.dump(ucfg, f)
            acc_label = ""
        else:
            save_account_department_queue(aid, dep, entries)
            acc_label = f"（{self.active_account.name}）"
        self.user_config_updated.emit({dep: list(entries)})
        self.toast_requested.emit(
            "success",
            "队列已保存",
            f"{DEPARTMENT_LABELS[dep]} 静态制造队列{acc_label}已保存",
        )

    # ---------- 收益与排除管理 ----------

    def refresh_profit_plan(self, level: str | None = None, top_n: int = 15) -> None:
        aid = self.effective_account_id()
        lvl = level or str(self.gui_settings.get("profit_level", "all"))
        dept_levels: dict[str, int | str] | None = None
        if str(lvl).lower() == "all":
            known = {dep: int(b.level) for dep, b in self.benches.items() if b.level is not None}
            if known:
                dept_levels = known
        worker = ProfitFetchWorker(
            level=lvl,
            top_n=top_n,
            account_id=aid,
            department_levels=dept_levels,
            parent=self,
        )
        self._track_worker(worker)

        def on_ok(plan: dict[str, Any]) -> None:
            if aid != self.effective_account_id():
                return
            paths = self.current_account_paths(aid)
            self.profit_plan = plan
            self.excludes = load_persisted_excludes(path=paths.profit_exclude_path)
            self.profit_plan_updated.emit(plan)
            self.excludes_updated.emit(self.excludes)
            self.benches_updated.emit()
            self.toast_requested.emit(
                "success",
                "行情已更新",
                f"已获取最新 moligod 特勤处收益快照 ({plan.get('generated_at_text', '--')})",
            )

        def on_err(err: str) -> None:
            self.toast_requested.emit("error", "拉取收益失败", err)

        worker.finished_plan.connect(on_ok)
        worker.failed.connect(on_err)
        worker.start()

    def sync_top1_to_queue(self) -> None:
        if not self.profit_plan:
            self.toast_requested.emit("warning", "暂无行情数据", "请先点击刷新行情")
            return
        try:
            paths = self.current_account_paths()
            target_yaml = USER_CONFIG_PATH if paths.account_id == DEFAULT_ACCOUNT_ID else paths.user_config_path
            sync_plan_to_user_config(self.profit_plan, path=target_yaml)
            self.user_config_updated.emit({"_queue_synced": paths.account_id})
            suffix = "" if paths.account_id == DEFAULT_ACCOUNT_ID else f"（{self.active_account.name}）"
            self.toast_requested.emit("success", "已同步到静态队列", f"已将各部门每小时利润第 1 名写入静态队列{suffix}")
        except Exception as exc:
            self.toast_requested.emit("error", "同步失败", str(exc))

    def add_exclude_item(self, item_name: str, dep: str = "", reason: str = "手动排除") -> None:
        paths = self.current_account_paths()
        add_persisted_exclude(item_name, dep=dep, reason=reason, path=paths.profit_exclude_path)
        self.excludes = load_persisted_excludes(path=paths.profit_exclude_path)
        self.excludes_updated.emit(self.excludes)
        self.toast_requested.emit("info", "已加入排除列表", f"后续联机利润规划将自动跳过 {item_name}")

    def remove_exclude_item(self, item_name: str) -> None:
        paths = self.current_account_paths()
        items = load_persisted_excludes(path=paths.profit_exclude_path)
        if item_name in items:
            del items[item_name]
            payload = {
                "description": "自动记录的存在制造门槛/未解锁/人工排除的特勤处物品，联机获取收益方案时自动跳过。",
                "items": items,
            }
            paths.profit_exclude_path.parent.mkdir(parents=True, exist_ok=True)
            paths.profit_exclude_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            self.excludes = items
            self.excludes_updated.emit(self.excludes)
            self.toast_requested.emit("success", "已移出排除列表", f"已恢复 {item_name}，可重新刷新行情生效")

    # ---------- 满仓告警 ----------

    def _load_stash_alert(self) -> dict[str, Any]:
        alert_path = self.current_account_paths().stash_alert_path
        if not alert_path.is_file():
            return {}
        try:
            data = json.loads(alert_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def clear_stash_alert(self) -> None:
        alert_path = self.current_account_paths().stash_alert_path
        if alert_path.is_file():
            alert_path.unlink(missing_ok=True)
        self.stash_alert = {}
        self._last_alert_mtime = 0.0
        for b in self.benches.values():
            if b.status == "stash_full":
                b.status = "completed"
        self.stash_alert_updated.emit({})
        self.benches_updated.emit()
        self.toast_requested.emit("success", "已清除满仓告警", "清理仓库后可点击单次收菜继续领取")

    # ---------- 云游戏外壳与截图 ----------

    def launch_cloud_shell(self, env_name: str | None = None, *, account_id: str | None = None) -> None:
        env = "prod" if self.is_release_mode else (env_name or str(self.gui_settings.get("env", "prod")))
        aid = self.effective_account_id() if account_id is None else normalize_account_id(account_id)
        acc_name = next((a.name for a in self.accounts if a.id == aid), aid)
        acc_tag = "" if aid == DEFAULT_ACCOUNT_ID else f"【{acc_name}】"
        tag = "" if self.is_release_mode else f" ({env.upper()})"
        self.log_received.emit(f"[GUI] 正在启动云游戏外壳{acc_tag}{tag}...")
        worker = CloudShellLaunchWorker(env, account_id=aid, parent=self)
        self._track_worker(worker)

        def on_ok(_hwnd: int, warn_msg: str) -> None:
            if warn_msg:
                self.log_received.emit(f"[GUI] ⚠️ {warn_msg}")
            self.log_received.emit(f"[GUI] 已启动云游戏外壳{acc_tag}{tag}")
            self.accounts_updated.emit(list(self.accounts), self.active_account_id)
            self.toast_requested.emit(
                "success",
                f"已启动云游戏外壳{acc_tag}{tag}",
                warn_msg or "浏览器窗口已就绪，如已登录可直接点击自动进特勤处或启动挂机",
            )

        def on_err(err: str) -> None:
            self.log_received.emit(f"[GUI] ❌ 启动云游戏外壳{acc_tag}失败: {err}")
            self.toast_requested.emit("error", f"启动云游戏外壳{acc_tag}失败", err)

        worker.succeeded.connect(on_ok)
        worker.failed.connect(on_err)
        worker.start()

    def set_window_visible(self, visible: bool) -> None:
        self._window_visible = bool(visible)
        self._sync_preview_timer()

    def _sync_preview_timer(self) -> None:
        enabled = bool(self.gui_settings.get("preview_auto_refresh", False))
        interval_ms = normalize_preview_interval_ms(self.gui_settings)
        self._preview_timer.setInterval(interval_ms)
        if enabled and self._window_visible:
            if not self._preview_timer.isActive():
                self._preview_timer.start()
        else:
            if self._preview_timer.isActive():
                self._preview_timer.stop()

    def _on_preview_timer_tick(self) -> None:
        if not self._window_visible or self._capture_in_flight:
            return
        self.capture_preview_frame()

    def _display_account_id(self) -> str:
        if self.is_native_mode:
            return DEFAULT_ACCOUNT_ID
        if self.is_running and self.running_account_id:
            return normalize_account_id(self.running_account_id)
        return self.effective_account_id()

    def capture_preview_frame(self) -> None:
        """极速内存抓帧，专为自动刷新预览设计（支持 1/3 秒实时刷新，不写盘、不启子进程）。"""
        if self._capture_in_flight:
            return
        self._capture_in_flight = True
        env = str(self.gui_settings.get("env", "prod"))
        ctrl = str(self.gui_settings.get("controller", "auto"))
        win_regex = str(self.gui_settings.get("native_window_regex") or NATIVE_GAME_WINDOW_REGEX)
        aid = self._display_account_id()
        worker = FastPreviewWorker(env, ctrl, native_window_regex=win_regex, account_id=aid, parent=self)
        self._track_worker(worker)

        def on_frame(img: QImage) -> None:
            self._capture_in_flight = False
            self.screenshot_image_updated.emit(img)

        def on_err(_err: str) -> None:
            self._capture_in_flight = False

        worker.frame_ready.connect(on_frame)
        worker.failed.connect(on_err)
        worker.start()

    def capture_now(self, *, silent: bool = False) -> None:
        if self._capture_in_flight:
            return
        self._capture_in_flight = True
        env = str(self.gui_settings.get("env", "prod"))
        ctrl = str(self.gui_settings.get("controller", "auto"))
        port = int(self.gui_settings.get("cdp_port", 9229))
        sc_mode = str(self.gui_settings.get("native_screencap", "auto"))
        win_regex = str(self.gui_settings.get("native_window_regex") or NATIVE_GAME_WINDOW_REGEX)
        aid = self._display_account_id()
        worker = CaptureWorker(
            env,
            ctrl,
            port,
            native_screencap=sc_mode,
            native_window_regex=win_regex,
            account_id=aid,
            parent=self,
        )
        self._track_worker(worker)

        def on_ok(path: str) -> None:
            self._capture_in_flight = False
            self.screenshot_updated.emit(path)
            if not silent:
                self.log_received.emit(f"[GUI] 已刷新实时截图: {path}")

        def on_err(err: str) -> None:
            self._capture_in_flight = False
            if not silent:
                if self.is_running and self._cloud_sleeping_until and "未找到目标窗口" in err:
                    if self.is_native_mode:
                        msg = f"当前处于省功耗休眠中，本地游戏已自动关闭，将在 {self._cloud_sleeping_until} 自动启动"
                        self.toast_requested.emit("info", "本地客户端休眠中", msg)
                    else:
                        msg = f"当前处于省时长休眠中，云游戏外壳已自动关闭，将在 {self._cloud_sleeping_until} 自动唤醒"
                        self.toast_requested.emit("info", "云游戏省时长休眠中", msg)
                    self.log_received.emit(f"[GUI] {msg}")
                    return
                self.toast_requested.emit("warning", "截图失败", err)
                self.log_received.emit(f"[GUI] ⚠️ 截图失败: {err}")

        worker.captured.connect(on_ok)
        worker.failed.connect(on_err)
        worker.start()

    def test_webhook(self, url: str) -> None:
        worker = WebhookTestWorker(url, parent=self)
        self._track_worker(worker)

        def on_done(ok: bool, msg: str) -> None:
            self.toast_requested.emit("success" if ok else "error", "Webhook 测试", msg)

        worker.done.connect(on_done)
        worker.start()

    # ---------- MaaFramework 任务进程控制 ----------

    @property
    def is_running(self) -> bool:
        return self._runner_proc is not None and self._runner_proc.state() != QProcess.ProcessState.NotRunning

    def start_maa_task(
        self,
        task_name: str,
        task_label: str,
        *,
        dry_run: bool = False,
        multi_account: bool = False,
    ) -> None:
        if self.is_running:
            self.toast_requested.emit("warning", "任务正在运行", f"当前正在执行：{self._current_task_label}，请先停止")
            return

        env_name = str(self.gui_settings.get("env", "prod"))
        ctrl = str(self.gui_settings.get("controller", "auto"))
        cdp_port = int(self.gui_settings.get("cdp_port", 9229))
        aid = self.effective_account_id()
        active_acc = self.active_account
        level = active_acc.profit_level if ctrl != "native" else str(self.gui_settings.get("profit_level", "all"))
        save_draw = bool(self.gui_settings.get("save_draw", False))
        ucfg = self.get_user_config()
        keepalive = int(ucfg.get("cloud_keepalive_interval") or 180)

        use_multi = bool(multi_account and ctrl != "native" and not dry_run)
        if use_multi:
            enabled_accs = [a for a in self.accounts if a.enabled]
            if not enabled_accs:
                self.toast_requested.emit("warning", "未启用轮换账号", "请先在左侧「账号」页勾选至少 1 个参与轮换的云游戏账号")
                return

        if ctrl == "native" and task_name == "EnterBlackSiteEntry":
            task_name = "NativeEnterBlackSiteEntry"

        args = [
            "-X",
            "utf8",
            "-u",
            str(PROJECT_ROOT / "maa_runner.py"),
            "--env",
            env_name,
            "--task",
            task_name,
            "--level",
            level,
            "--keepalive",
            str(keepalive),
            "--cdp-port",
            str(cdp_port),
        ]
        if ctrl != "auto":
            args.extend(["--controller", ctrl])
        if ctrl != "native":
            args.extend(["--account", aid])
            if use_multi:
                args.append("--multi-account")
        if ctrl == "native":
            args.extend([
                "--native-screencap",
                str(self.gui_settings.get("native_screencap", "auto")),
                "--native-input",
                str(self.gui_settings.get("native_input", "seize")),
                "--native-window-regex",
                str(self.gui_settings.get("native_window_regex") or NATIVE_GAME_WINDOW_REGEX),
                "--native-launch-path",
                str(self.gui_settings.get("native_launch_path") or ""),
            ])
            args.append(
                "--native-auto-launch"
                if bool(self.gui_settings.get("native_auto_launch", False))
                else "--no-native-auto-launch"
            )
            args.append(
                "--native-auto-click-launcher"
                if bool(self.gui_settings.get("native_auto_click_launcher", True))
                else "--no-native-auto-click-launcher"
            )
            args.append(
                "--native-focus-before-action"
                if bool(self.gui_settings.get("native_focus_before_action", True))
                else "--no-native-focus-before-action"
            )
            args.append(
                "--native-minimize-on-wait"
                if bool(self.gui_settings.get("native_minimize_on_wait", False))
                else "--no-native-minimize-on-wait"
            )
            args.append(
                "--native-auto-fix-fullscreen-res"
                if bool(self.gui_settings.get("native_auto_fix_fullscreen_res", True))
                else "--no-native-auto-fix-fullscreen-res"
            )
        if dry_run:
            args.append("--dry-run")
        if save_draw:
            args.append("--save-draw")
        else:
            args.append("--no-save-draw")

        proc = QProcess(self)
        proc.setWorkingDirectory(str(PROJECT_ROOT))
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)

        qenv = QProcessEnvironment.systemEnvironment()
        qenv.insert("PYTHONUTF8", "1")
        qenv.insert("PYTHONIOENCODING", "utf-8")
        qenv.insert("PYTHONUNBUFFERED", "1")
        proc.setProcessEnvironment(qenv)

        proc.readyReadStandardOutput.connect(self._on_proc_output)
        proc.finished.connect(self._on_proc_finished)
        proc.errorOccurred.connect(self._on_proc_error)

        self._runner_proc = proc
        self._current_task_label = task_label
        self._running_multi_account = use_multi
        self.running_account_id = "" if use_multi else aid
        self._stdout_buf = b""

        if self.is_release_mode:
            self.log_received.emit(f"═══ 启动任务 [{task_label}] ═══")
        else:
            self.log_received.emit(f"═══ 启动任务 [{task_label}] ({env_name.upper()} / {task_name}) ═══")
        self.task_state_changed.emit(True, task_label)
        proc.start(_resolve_python_exe(), args)

    def stop_maa_task(self) -> None:
        if not self.is_running or self._runner_proc is None:
            return
        self.log_received.emit("[GUI] 正在停止当前任务...")
        self._runner_proc.terminate()
        QTimer.singleShot(2500, self._force_kill_if_still_running)

    def _force_kill_if_still_running(self) -> None:
        if self._runner_proc is not None and self._runner_proc.state() != QProcess.ProcessState.NotRunning:
            self._runner_proc.kill()

    def _on_proc_output(self) -> None:
        if self._runner_proc is None:
            return
        self._stdout_buf += bytes(self._runner_proc.readAllStandardOutput())
        while b"\n" in self._stdout_buf:
            raw_line, self._stdout_buf = self._stdout_buf.split(b"\n", 1)
            clean = _decode_bytes_line(raw_line)
            if clean:
                self.log_received.emit(clean)
                self._parse_log_line(clean)

    def _on_proc_finished(self, exit_code: int, _exit_status: QProcess.ExitStatus) -> None:
        if self._stdout_buf.strip():
            clean = _decode_bytes_line(self._stdout_buf)
            if clean:
                self.log_received.emit(clean)
                self._parse_log_line(clean)
            self._stdout_buf = b""

        label = self._current_task_label
        self._runner_proc = None
        self._current_task_label = ""
        self._running_multi_account = False
        self.running_account_id = ""
        self._cloud_sleeping_until = ""
        self.task_state_changed.emit(False, "")
        self.log_received.emit(f"═══ 任务结束 [{label}] (exit={exit_code}) ═══")

        # 刷新磁盘状态（收益缓存、排除列表、工作台进度、满仓告警）
        paths = self.current_account_paths()
        cached = load_cached_profit_plan(path=paths.profit_plan_path)
        if cached:
            self.profit_plan = cached
            self.profit_plan_updated.emit(cached)
        self.excludes = load_persisted_excludes(path=paths.profit_exclude_path)
        self.excludes_updated.emit(self.excludes)
        if paths.bench_state_path.is_file():
            self._load_bench_state()
        else:
            for b in self.benches.values():
                if b.status == "claiming":
                    b.status = "completed"
                elif b.status == "starting":
                    b.status = "idle"
        self.benches_updated.emit()
        self.accounts_updated.emit(list(self.accounts), self.active_account_id)
        self._poll_files(force=True)

        # 若本次任务自动修改过画面配置，但任务结束时游戏未在运行（例如启动失败/中途取消），立即自动还原
        if has_native_display_backup() and find_native_game_window() is None:
            meta = get_native_display_backup_meta()
            if meta and meta.get("trigger") == "auto":
                ok_r, msg_r = restore_native_display_config(allow_while_running=False)
                self.inspect_native_display_config_now()
                if ok_r:
                    self._saw_game_running_with_backup = False
                    self._game_exit_restore_countdown = 0
                    self.log_received.emit(f"[GUI] 任务已结束且游戏未运行，已自动恢复原始画面配置：{msg_r}")

        if exit_code == 0:
            self.toast_requested.emit("success", "任务执行完成", f"{label} 已完成")
        elif exit_code in (-1073741819, 3221225477):
            self.toast_requested.emit(
                "error",
                "底层截图组件异常崩溃 (0xC0000005)",
                "通常由 FramePool (WGC) 与刚启动的 DX12 游戏冲突所致；已开启自动防崩降级，也可在设置页手动切为 DXGI 桌面复制。",
            )
        else:
            self.toast_requested.emit("warning", "任务已中止或失败", f"{label} 退出码: {exit_code}")

    def _on_proc_error(self, err: QProcess.ProcessError) -> None:
        if err == QProcess.ProcessError.FailedToStart:
            self.log_received.emit("[GUI] ❌ 无法启动 maa_runner.py 进程")
            self.toast_requested.emit("error", "启动失败", "无法启动 Python 子进程，请检查环境")

    # ---------- 解析 MaaCraft 实时日志更新 4 制造台卡片 ----------

    _RE_BENCH_LINE = re.compile(r"-\s+\S+\((tech|work|medical|armor)\s*\):\s*(.+)")
    _RE_TIME = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})")
    _RE_CRAFT_START = re.compile(r"开始制造\s+(.+)$")
    _RE_CLOUD_SLEEP_WAKE = re.compile(
        r"(?:已退出云游戏(?:并关闭外壳)?省时长|已关闭本地游戏省功耗).*?预计\s+(\d{2}:\d{2}:\d{2})"
    )
    _RE_CLAIM_START = re.compile(r"收取\s+(\S+)\s+完成物品")
    _RE_CLAIM_OK = re.compile(r"(\S+)\s+领取成功")
    _RE_ENTER_CRAFT = re.compile(r"进入\s+(\S+)\s+尝试第\s*\d+\s*候选:\s*(.+?)\s*\(")
    _RE_MULTI_ACC_SWITCH = re.compile(r"\[Runner\]\[MultiAccount\]\s*切换至账号【(.+?)】\(([a-zA-Z0-9_-]+)\)")
    _LABEL_TO_DEP = {label: dep for dep, label in DEPARTMENT_LABELS.items()}

    def _load_bench_state(self, account_id: str | None = None) -> None:
        bench_path = self.current_account_paths(account_id or self._display_account_id()).bench_state_path
        if not bench_path.is_file():
            return
        try:
            data = json.loads(bench_path.read_text(encoding="utf-8"))
            self._last_bench_mtime = bench_path.stat().st_mtime
        except Exception:
            return
        raw_benches = data.get("benches") if isinstance(data, dict) else None
        if not isinstance(raw_benches, dict):
            return
        now = time.time()
        running = self._runner_proc is not None
        for dep in DEPARTMENTS:
            item = raw_benches.get(dep)
            if not isinstance(item, dict):
                continue
            b = self.benches[dep]
            status = str(item.get("status") or "unknown")
            finish_ts = float(item.get("finish_ts") or 0.0)
            note = str(item.get("note") or "")
            raw_lv = item.get("level")
            if isinstance(raw_lv, int) and 0 <= raw_lv <= 3:
                b.level = raw_lv
            if running and (
                (b.status == "starting" and status == "idle")
                or (b.status == "claiming" and status == "completed")
            ):
                continue
            if status == "crafting" and finish_ts > 0:
                rem = int(round(finish_ts - now))
                if rem > 0:
                    b.status = "crafting"
                    b.finish_ts = finish_ts
                    b.remaining_sec = rem
                    b.note = note or "制造中"
                else:
                    b.status = "completed"
                    b.finish_ts = 0.0
                    b.remaining_sec = 0
                    b.note = "预计已完工，待领取"
            else:
                b.status = status
                b.finish_ts = 0.0
                b.remaining_sec = 0
                b.note = note

    def _save_bench_state(self) -> None:
        try:
            benches_payload: dict[str, dict[str, Any]] = {}
            for dep, b in self.benches.items():
                persisted_status = b.status
                if persisted_status == "claiming":
                    persisted_status = "completed"
                elif persisted_status == "starting":
                    persisted_status = "idle"
                entry_payload: dict[str, Any] = {
                    "status": persisted_status,
                    "finish_ts": round(b.finish_ts, 3) if persisted_status == "crafting" else 0.0,
                    "note": b.note,
                }
                if b.level is not None:
                    entry_payload["level"] = int(b.level)
                benches_payload[dep] = entry_payload
            payload = {
                "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "benches": benches_payload,
            }
            bench_path = self.current_account_paths(self._display_account_id()).bench_state_path
            bench_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = bench_path.with_name(f"{bench_path.name}.{os.getpid()}.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, bench_path)
            self._last_bench_mtime = bench_path.stat().st_mtime
        except Exception:
            pass

    def _parse_log_line(self, line: str) -> None:
        ma = self._RE_MULTI_ACC_SWITCH.search(line)
        if ma:
            acc_name, acc_id = ma.group(1), normalize_account_id(ma.group(2))
            self.running_account_id = acc_id
            self.benches = {dep: BenchState(dep=dep) for dep in DEPARTMENTS}
            self._last_bench_mtime = 0.0
            self._load_bench_state(account_id=acc_id)
            self.rotation_account_changed.emit(acc_id, acc_name)
            self.benches_updated.emit()
            self.accounts_updated.emit(list(self.accounts), self.active_account_id)
            return

        sm = self._RE_CLOUD_SLEEP_WAKE.search(line)
        if sm:
            self._cloud_sleeping_until = sm.group(1)
            return
        if (
            "休眠结束，正在自动唤醒云游戏外壳" in line
            or "休眠结束，正在自动启动本地游戏" in line
            or "已匹配云游戏外壳窗口" in line
            or "已匹配本地游戏窗口" in line
            or "云游戏外壳已启动" in line
        ):
            self._cloud_sleeping_until = ""

        m = self._RE_BENCH_LINE.search(line)
        if m:
            dep = m.group(1)
            rest = m.group(2)
            b = self.benches[dep]
            lv_m = re.search(r"\[Lv\.([0-3])\]", rest)
            if lv_m:
                b.level = int(lv_m.group(1))
            if "未建造" in rest or "Lv.0" in rest:
                b.status = "unbuilt"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "未建造 (Lv.0)"
            elif "仓库满" in rest:
                b.status = "stash_full"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "仓库空间不足，等待人工清仓"
            elif "空闲中" in rest:
                b.status = "idle"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "当前空闲"
            elif "已完成" in rest:
                b.status = "completed"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "已完成，待领取"
            else:
                tm = self._RE_TIME.search(rest)
                if tm:
                    h, mm, ss = int(tm.group(1)), int(tm.group(2)), int(tm.group(3))
                    secs = h * 3600 + mm * 60 + ss
                    b.status = "crafting"
                    b.remaining_sec = secs
                    b.finish_ts = time.time() + secs
                    b.note = "制造中"
            self._save_bench_state()
            self.benches_updated.emit()
            return

        if "特勤处满仓告警" in line:
            for dep in DEPARTMENTS:
                if f"({dep})" in line:
                    self.benches[dep].status = "stash_full"
                    self.benches[dep].remaining_sec = 0
                    self.benches[dep].finish_ts = 0.0
                    self.benches[dep].note = "仓库空间不足"
                    self._save_bench_state()
                    self.benches_updated.emit()
                    return

        cm = self._RE_CLAIM_START.search(line)
        if cm:
            dep = self._LABEL_TO_DEP.get(cm.group(1))
            if dep:
                b = self.benches[dep]
                b.status = "claiming"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "正在领取产物..."
                self.benches_updated.emit()
            return

        co = self._RE_CLAIM_OK.search(line)
        if co:
            dep = self._LABEL_TO_DEP.get(co.group(1))
            if dep:
                b = self.benches[dep]
                b.status = "idle"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = "已领取，准备制造"
                self._save_bench_state()
                self.benches_updated.emit()
            return

        em = self._RE_ENTER_CRAFT.search(line)
        if em:
            dep = self._LABEL_TO_DEP.get(em.group(1))
            if dep:
                b = self.benches[dep]
                b.status = "starting"
                b.remaining_sec = 0
                b.finish_ts = 0.0
                b.note = f"开造中: {em.group(2).strip()}"
                self.benches_updated.emit()
            return

    # ---------- 定时器与文件监听 ----------

    def _on_second_tick(self) -> None:
        now = time.time()
        changed = False
        completed_now = False
        for b in self.benches.values():
            if b.status == "crafting" and b.finish_ts > 0:
                rem = max(0, int(round(b.finish_ts - now)))
                if rem != b.remaining_sec:
                    b.remaining_sec = rem
                    changed = True
                if rem == 0:
                    b.status = "completed"
                    b.finish_ts = 0.0
                    b.note = "预计已完工，待领取"
                    changed = True
                    completed_now = True
        if completed_now:
            self._save_bench_state()
        if changed:
            self.benches_updated.emit()
        self._poll_files(force=False)
        if self.is_native_mode and self._window_visible:
            self._native_probe_tick += 1
            if self._native_probe_tick >= 3:
                self._native_probe_tick = 0
                self.refresh_native_status(silent=True)

        # 游戏运行后退出（且当前无任务运行）自动还原由助手临时修改的画面配置
        if has_native_display_backup():
            game_running = find_native_game_window() is not None
            if game_running:
                self._saw_game_running_with_backup = True
                self._game_exit_restore_countdown = 0
            elif self._saw_game_running_with_backup and not self.is_running:
                self._game_exit_restore_countdown += 1
                if self._game_exit_restore_countdown >= 2:
                    self._saw_game_running_with_backup = False
                    self._game_exit_restore_countdown = 0
                    ok, msg = restore_native_display_config(allow_while_running=False)
                    self.inspect_native_display_config_now()
                    if ok:
                        self.log_received.emit(f"[GUI] 检测到本地游戏已退出，自动恢复原始画面配置：{msg}")
                        self.toast_requested.emit("success", "已自动恢复原画面配置", msg)
        else:
            self._saw_game_running_with_backup = False
            self._game_exit_restore_countdown = 0

    def _latest_capture_path(self) -> Path:
        aid = self._display_account_id()
        if aid != DEFAULT_ACCOUNT_ID:
            env = "prod" if self.is_release_mode else str(self.gui_settings.get("env", "prod"))
            return get_account_paths(aid, env_name=env).capture_latest_path
        prod_p = PROJECT_ROOT / "captures" / "latest.png"
        if self.is_release_mode:
            return prod_p
        env = str(self.gui_settings.get("env", "prod"))
        dev_p = PROJECT_ROOT / "captures" / "dev" / "latest.png"
        if env == "dev" and dev_p.is_file():
            return dev_p
        if prod_p.is_file():
            return prod_p
        return dev_p if dev_p.is_file() else prod_p

    def _poll_files(self, *, force: bool) -> None:
        paths = self.current_account_paths(self._display_account_id())
        # 1. 最新截图
        cap = self._latest_capture_path()
        if cap.is_file():
            mtime = cap.stat().st_mtime
            if force or mtime != self._last_capture_mtime:
                self._last_capture_mtime = mtime
                self.screenshot_updated.emit(str(cap))

        # 2. 外部更新的制造台倒计时持久化文件
        if paths.bench_state_path.is_file():
            mtime = paths.bench_state_path.stat().st_mtime
            if not force and mtime != self._last_bench_mtime:
                self._load_bench_state()
                self.benches_updated.emit()

        # 3. 满仓告警文件
        if paths.stash_alert_path.is_file():
            mtime = paths.stash_alert_path.stat().st_mtime
            if force or mtime != self._last_alert_mtime:
                self._last_alert_mtime = mtime
                self.stash_alert = self._load_stash_alert()
                blocked = self.stash_alert.get("blocked_departments") or {}
                for dep in blocked:
                    if dep in self.benches:
                        self.benches[dep].status = "stash_full"
                        self.benches[dep].note = str(blocked[dep].get("reason") or "仓库空间不足")
                self.stash_alert_updated.emit(self.stash_alert)
                self.benches_updated.emit()
        elif self._last_alert_mtime != 0.0 or (force and self.stash_alert):
            self._last_alert_mtime = 0.0
            self.stash_alert = {}
            self.stash_alert_updated.emit({})

    def _append_session_log_file(self, line: str) -> None:
        """将 GUI 原始运行日志持久化到 debug/gui_session.log（超 2 MB 自动截留最近 1 MB），避免重启后反馈无 GUI 日志。"""
        try:
            GUI_SESSION_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            if GUI_SESSION_LOG_PATH.is_file() and GUI_SESSION_LOG_PATH.stat().st_size > _GUI_SESSION_ROTATE_BYTES:
                raw = GUI_SESSION_LOG_PATH.read_bytes()[-_GUI_SESSION_KEEP_BYTES:]
                nl = raw.find(b"\n")
                if nl >= 0:
                    raw = raw[nl + 1 :]
                GUI_SESSION_LOG_PATH.write_bytes(raw)
            with GUI_SESSION_LOG_PATH.open("a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def _flush_log_spam_summary(self) -> None:
        if self._log_spam_repeat_count > 0:
            ts = datetime.now().strftime("%H:%M:%S")
            note = f"[{ts}] ... [上述底层错误连续刷屏重复 {self._log_spam_repeat_count} 次，已自动折叠] ..."
            self._raw_log_history.append(note)
            self._append_session_log_file(note)
            self._log_spam_repeat_count = 0

    def _on_raw_log_received(self, raw_line: str) -> None:
        entry = format_log_entry(raw_line)
        formatted = f"[{entry.timestamp}] {entry.raw_text}"

        # 对高频底层截屏报错等刷屏行做折叠，避免几千条重复错误把前序有效业务日志顶出缓存
        spam_sig = ""
        if any(
            k in entry.raw_text
            for k in (
                "PrintWindowScreencap",
                "DesktopDupWindowScreencap",
                "FramePoolScreencap",
                "Win32ControlUnitMgr::screencap",
                "handle_screencap",
            )
        ):
            spam_sig = _RE_LOG_SPAM_SIG.sub("", entry.raw_text).strip()

        if spam_sig and spam_sig == self._last_log_spam_sig:
            self._log_spam_repeat_count += 1
        else:
            self._flush_log_spam_summary()
            self._last_log_spam_sig = spam_sig
            self._raw_log_history.append(formatted)
            self._append_session_log_file(formatted)
            if len(self._raw_log_history) > 8000:
                self._raw_log_history = self._raw_log_history[-6000:]

        self.log_entry_received.emit(entry)

    def get_raw_log_history(self) -> list[str]:
        self._flush_log_spam_summary()
        return list(self._raw_log_history)

    def check_for_updates(self, *, manual: bool = False) -> None:
        """异步检查 GitHub 最新版本。"""
        if self._update_checking:
            if manual:
                self.toast_requested.emit("info", "检查更新", "正在检查最新版本，请稍候...")
            return
        self._update_checking = True
        worker = UpdateCheckWorker(
            manual=manual,
            mirror_mode=str(self.gui_settings.get("update_mirror_mode", "auto")),
            custom_mirror=str(self.gui_settings.get("update_mirror_url", "")),
            parent=self,
        )

        def _on_ok(info: UpdateInfo, is_manual: bool) -> None:
            self._update_checking = False
            self.latest_update_info = info
            self.update_check_finished.emit(info, is_manual)

        def _on_err(err: str, is_manual: bool) -> None:
            self._update_checking = False
            self.update_check_failed.emit(err, is_manual)

        worker.found_info.connect(_on_ok)
        worker.failed.connect(_on_err)
        self._track_worker(worker)
        worker.start()

    def _track_worker(self, worker: QThread) -> None:
        self._workers.append(worker)
        worker.finished.connect(lambda: self._workers.remove(worker) if worker in self._workers else None)
