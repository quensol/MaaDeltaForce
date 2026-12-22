"""本地 PC 客户端（《三角洲行动》国服）窗口检测、权限校验、生命周期与截图辅助模块。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]


NATIVE_GAME_CLASS_REGEX = r"^UnrealWindow$"
NATIVE_GAME_WINDOW_REGEX = r"三角洲行动"
NATIVE_LAUNCHER_EXE_NAMES: tuple[str, ...] = (
    "delta_force_launcher.exe",
    "df_launcher.exe",
    "deltaforce_launcher.exe",
    "launcher.exe",
)
NATIVE_GAME_EXE_NAMES: tuple[str, ...] = (
    "deltaforceclient-win64-shipping.exe",
)

NATIVE_SCREENCAP_OPTIONS: tuple[tuple[str, str], ...] = (
    ("auto", "自动探测 (推荐)"),
    ("framepool", "FramePool (WGC · DX12 推荐)"),
    ("dxgi", "DXGI 桌面复制"),
    ("gdi", "GDI 窗口抓取"),
    ("printwindow", "PrintWindow"),
)

NATIVE_INPUT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("seize", "Seize 前台接管 (推荐)"),
    ("legacy", "LegacyEvent 前台兼容"),
    ("send_message_cursor", "SendMessage (带光标)"),
    ("post_message_cursor", "PostMessage (带光标)"),
)

_SCREENCAP_KEY_SET = {k for k, _ in NATIVE_SCREENCAP_OPTIONS}
_INPUT_KEY_SET = {k for k, _ in NATIVE_INPUT_OPTIONS}

_SW_SHOW = 5
_SW_MINIMIZE = 6
_SW_RESTORE = 9
_WM_CLOSE = 0x0010
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0x00000000
_TOKEN_QUERY = 0x0008
_TOKEN_ELEVATION = 20
_ERROR_ACCESS_DENIED = 5
_SRCCOPY = 0x00CC0020
_WDA_NONE = 0x00000000
_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_GWL_EXSTYLE = -20
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_HWND_TOPMOST = -1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020
_CAPTUREBLT = 0x40000000
_ENUM_CURRENT_SETTINGS = -1
_ENUM_REGISTRY_SETTINGS = -2

DISPLAY_MODE_LABELS: dict[int, str] = {
    0: "独占全屏",
    1: "无边框全屏",
    2: "窗口化",
}
DEFAULT_DISPLAY_BACKUP_DIR = Path(__file__).resolve().parent.parent / "config" / "native_display_backup"


class _DEVMODEW(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * 32),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("dmPositionX", wintypes.LONG),
        ("dmPositionY", wintypes.LONG),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * 32),
        ("dmLogPixels", wintypes.WORD),
        ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD),
        ("dmPelsHeight", wintypes.DWORD),
        ("dmDisplayFlags", wintypes.DWORD),
        ("dmDisplayFrequency", wintypes.DWORD),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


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


@dataclass
class NativeWindowInfo:
    hwnd: int
    class_name: str
    title: str
    pid: int
    exe_path: str
    exe_name: str
    client_width: int
    client_height: int
    is_minimized: bool
    is_visible: bool
    is_foreground: bool
    is_elevated: bool | None

    @property
    def aspect_ratio(self) -> float | None:
        if self.client_width <= 0 or self.client_height <= 0:
            return None
        return self.client_width / float(self.client_height)

    @property
    def is_16_9(self) -> bool | None:
        ratio = self.aspect_ratio
        if ratio is None:
            return None
        return abs(ratio - (16.0 / 9.0)) <= 0.03

    @property
    def resolution_text(self) -> str:
        if self.is_minimized or self.client_width <= 0 or self.client_height <= 0:
            return "已最小化"
        return f"{self.client_width}x{self.client_height}"


def normalize_screencap_mode(mode: str | None) -> str:
    key = str(mode or "auto").strip().lower()
    return key if key in _SCREENCAP_KEY_SET else "auto"


def normalize_input_mode(mode: str | None) -> str:
    key = str(mode or "seize").strip().lower()
    return key if key in _INPUT_KEY_SET else "seize"


def resolve_maa_screencap_candidates(mode: str | None) -> list[tuple[str, int]]:
    """延迟导入 MaaFramework 枚举，返回按优先级排列的 (mode_key, enum_value) 候选列表。"""
    from maa.controller import MaaWin32ScreencapMethodEnum

    normalized = normalize_screencap_mode(mode)
    mapping = {
        "framepool": int(MaaWin32ScreencapMethodEnum.FramePool),
        "dxgi": int(MaaWin32ScreencapMethodEnum.DXGI_DesktopDup_Window),
        "gdi": int(MaaWin32ScreencapMethodEnum.GDI),
        "printwindow": int(MaaWin32ScreencapMethodEnum.PrintWindow),
    }
    if normalized == "auto":
        return [
            ("framepool", mapping["framepool"]),
            ("dxgi", mapping["dxgi"]),
            ("gdi", mapping["gdi"]),
        ]
    return [(normalized, mapping[normalized])]


def resolve_maa_input_methods(mode: str | None) -> tuple[int, int]:
    """返回 MaaFramework Win32Controller 所需的 (mouse_method, keyboard_method)。"""
    from maa.controller import MaaWin32InputMethodEnum

    normalized = normalize_input_mode(mode)
    if normalized == "legacy":
        return (
            int(MaaWin32InputMethodEnum.LegacyEvent),
            int(MaaWin32InputMethodEnum.LegacyEvent),
        )
    if normalized == "send_message_cursor":
        return (
            int(MaaWin32InputMethodEnum.SendMessageWithCursorPos),
            int(MaaWin32InputMethodEnum.SendMessage),
        )
    if normalized == "post_message_cursor":
        return (
            int(MaaWin32InputMethodEnum.PostMessageWithCursorPos),
            int(MaaWin32InputMethodEnum.PostMessage),
        )
    return (
        int(MaaWin32InputMethodEnum.Seize),
        int(MaaWin32InputMethodEnum.Seize),
    )


def _get_win32_libs() -> tuple[Any, Any, Any, Any, Any]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    return user32, kernel32, advapi32, shell32, gdi32


def is_process_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_hwnd_alive(hwnd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    try:
        return bool(ctypes.windll.user32.IsWindow(wintypes.HWND(int(hwnd))))
    except Exception:
        return False


def get_process_image_path(pid: int) -> str:
    if os.name != "nt" or not pid:
        return ""
    _, kernel32, _, _, _ = _get_win32_libs()
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def is_pid_elevated(pid: int) -> bool | None:
    """检测目标进程是否以管理员权限运行；若因 UIPI/权限拒绝无法查询且自身非管理员，则判定为 True。"""
    if os.name != "nt" or not pid:
        return None
    _, kernel32, advapi32, _, _ = _get_win32_libs()
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    self_admin = is_process_admin()
    proc_handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not proc_handle:
        err = ctypes.get_last_error()
        if err == _ERROR_ACCESS_DENIED and not self_admin:
            return True
        return None
    try:
        token = wintypes.HANDLE(0)
        if not advapi32.OpenProcessToken(proc_handle, _TOKEN_QUERY, ctypes.byref(token)):
            err = ctypes.get_last_error()
            if err == _ERROR_ACCESS_DENIED and not self_admin:
                return True
            return None
        try:
            elevation = wintypes.DWORD(0)
            ret_len = wintypes.DWORD(0)
            ok = advapi32.GetTokenInformation(
                token,
                _TOKEN_ELEVATION,
                ctypes.byref(elevation),
                ctypes.sizeof(elevation),
                ctypes.byref(ret_len),
            )
            if not ok:
                return None
            return bool(elevation.value)
        finally:
            kernel32.CloseHandle(token)
    finally:
        kernel32.CloseHandle(proc_handle)


def inspect_window(hwnd: int) -> NativeWindowInfo | None:
    if os.name != "nt" or not hwnd:
        return None
    user32, _, _, _, _ = _get_win32_libs()
    h = wintypes.HWND(int(hwnd))
    if not user32.IsWindow(h):
        return None

    cls_buf = ctypes.create_unicode_buffer(256)
    title_buf = ctypes.create_unicode_buffer(512)
    user32.GetClassNameW(h, cls_buf, 256)
    user32.GetWindowTextW(h, title_buf, 512)

    pid_val = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(h, ctypes.byref(pid_val))
    pid = int(pid_val.value)
    exe_path = get_process_image_path(pid)
    exe_name = Path(exe_path).name.lower() if exe_path else ""

    is_min = bool(user32.IsIconic(h))
    is_vis = bool(user32.IsWindowVisible(h))
    fg_hwnd = int(user32.GetForegroundWindow() or 0)

    rect = wintypes.RECT()
    cw = ch = 0
    if user32.GetClientRect(h, ctypes.byref(rect)):
        cw = max(0, int(rect.right - rect.left))
        ch = max(0, int(rect.bottom - rect.top))

    return NativeWindowInfo(
        hwnd=int(hwnd),
        class_name=cls_buf.value,
        title=title_buf.value,
        pid=pid,
        exe_path=exe_path,
        exe_name=exe_name,
        client_width=cw,
        client_height=ch,
        is_minimized=is_min,
        is_visible=is_vis,
        is_foreground=(fg_hwnd == int(hwnd)),
        is_elevated=is_pid_elevated(pid),
    )


def _enum_top_level_hwnds() -> list[int]:
    if os.name != "nt":
        return []
    user32 = ctypes.windll.user32
    hwnds: list[int] = []
    enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        hwnds.append(int(hwnd))
        return True

    user32.EnumWindows(enum_proc_t(_cb), 0)
    return hwnds


def find_native_game_window(
    class_regex: str = NATIVE_GAME_CLASS_REGEX,
    window_regex: str = NATIVE_GAME_WINDOW_REGEX,
) -> NativeWindowInfo | None:
    """查找本地《三角洲行动》游戏主窗口（优先非最小化且客户区面积最大的匹配窗口）。"""
    if os.name != "nt":
        return None
    cls_pat = re.compile(class_regex)
    win_pat = re.compile(window_regex)
    user32 = ctypes.windll.user32
    candidates: list[NativeWindowInfo] = []

    for hwnd in _enum_top_level_hwnds():
        h = wintypes.HWND(hwnd)
        if not user32.IsWindowVisible(h):
            continue
        cls_buf = ctypes.create_unicode_buffer(256)
        title_buf = ctypes.create_unicode_buffer(512)
        user32.GetClassNameW(h, cls_buf, 256)
        user32.GetWindowTextW(h, title_buf, 512)
        if not (cls_pat.search(cls_buf.value) and win_pat.search(title_buf.value)):
            continue
        info = inspect_window(hwnd)
        if info is None:
            continue
        if not info.is_minimized and (info.client_width < 320 or info.client_height < 180):
            continue
        candidates.append(info)

    if not candidates:
        return None

    def _rank(item: NativeWindowInfo) -> tuple[int, int, int]:
        exe_bonus = 1 if item.exe_name in NATIVE_GAME_EXE_NAMES else 0
        not_min = 0 if item.is_minimized else 1
        area = item.client_width * item.client_height
        return (exe_bonus, not_min, area)

    candidates.sort(key=_rank, reverse=True)
    return candidates[0]


def find_launcher_window(
    launch_path: str = "",
    *,
    include_hidden_tray: bool = False,
) -> NativeWindowInfo | None:
    """
    查找本地官方启动器或 WeGame 主窗口（兼容 WeGame CefTopWindow/browser.exe 与独立启动器）。
    当 include_hidden_tray=True 时，也兼容 WeGame 启动游戏后隐藏到系统托盘（vis=False, >=800x500）的主窗口。
    """
    if os.name != "nt":
        return None
    target_exe = Path(launch_path).name.lower() if launch_path and launch_path.lower().endswith(".exe") else ""
    valid_exes = set(NATIVE_LAUNCHER_EXE_NAMES)
    if target_exe and target_exe not in NATIVE_GAME_EXE_NAMES:
        valid_exes.add(target_exe)

    user32 = ctypes.windll.user32
    candidates: list[tuple[int, NativeWindowInfo]] = []
    for hwnd in _enum_top_level_hwnds():
        h = wintypes.HWND(hwnd)
        is_vis = bool(user32.IsWindowVisible(h))
        if not is_vis and not include_hidden_tray:
            continue
        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(h, cls_buf, 256)
        if cls_buf.value == "UnrealWindow":
            continue
        # 托盘隐藏态仅放行明确的 CefTopWindow，避免扫到大量不可见 IME/消息辅助窗口
        if not is_vis and cls_buf.value != "CefTopWindow":
            continue
        info = inspect_window(hwnd)
        if info is None:
            continue
        if not info.is_minimized and (info.client_width < 480 or info.client_height < 280):
            continue

        path_l = info.exe_path.lower()
        title_l = info.title.lower()
        # 1. WeGame CEF 主窗口（拉起 WeGameLauncher\launcher.exe 后实际呈现的是 WeGame CefTopWindow）
        is_wegame_cef = (
            info.class_name == "CefTopWindow"
            and (
                "wegame" in title_l
                or "三角洲" in title_l
                or "wegame" in path_l
            )
        )
        if is_wegame_cef:
            if not is_vis and (info.client_width < 800 or info.client_height < 500):
                continue
            priority = 3 if is_vis else 1
            candidates.append((priority, info))
            continue

        if not is_vis:
            continue
        if info.exe_name not in valid_exes:
            continue
        # 避免误匹配其他无关软件的通用 launcher.exe：校验路径或标题与三角洲/WeGame相关
        if info.exe_name == "launcher.exe" and info.exe_name != target_exe:
            if not any(
                k in path_l or k in title_l
                for k in ("deltaforce", "delta force", "三角洲", "wegamelauncher", "wegameapps", "2001918")
            ):
                continue
        candidates.append((2, info))

    if not candidates:
        return None
    candidates.sort(
        key=lambda pair: (pair[0], 0 if pair[1].is_minimized else 1, pair[1].client_width * pair[1].client_height),
        reverse=True,
    )
    return candidates[0][1]


def check_uipi_mismatch(win: NativeWindowInfo) -> tuple[bool, str]:
    """检测 UIPI 权限隔离：目标游戏进程为管理员而当前助手为普通权限时返回 (True, 提示语)。"""
    if is_process_admin():
        return False, ""
    if win.is_elevated is True:
        return (
            True,
            "检测到本地《三角洲行动》客户端以管理员权限运行，当前程序未以管理员身份启动，"
            "Windows UIPI 会拦截点击与按键。请点击「以管理员身份重启」或右键以管理员身份运行后再试。",
        )
    return False, ""


def ensure_window_ready_for_interaction(
    hwnd: int,
    *,
    bring_to_front: bool = True,
    restore_wait_sec: float = 0.45,
) -> bool:
    """确保目标窗口未最小化并在需要时可靠置前，便于 DXGI/WGC 截图与前台 Seize 键鼠交互。"""
    if os.name != "nt" or not hwnd:
        return False
    user32, kernel32, _, _, _ = _get_win32_libs()
    h = wintypes.HWND(int(hwnd))
    if not user32.IsWindow(h):
        return False

    was_hidden = not bool(user32.IsWindowVisible(h))
    if was_hidden:
        user32.ShowWindow(h, _SW_SHOW)
        if restore_wait_sec > 0:
            time.sleep(restore_wait_sec)

    if user32.IsIconic(h):
        user32.ShowWindow(h, _SW_RESTORE)
        if restore_wait_sec > 0:
            time.sleep(restore_wait_sec)

    if bring_to_front:
        fg = int(user32.GetForegroundWindow() or 0)
        if fg != int(hwnd):
            user32.ShowWindow(h, _SW_SHOW)
            ok = bool(user32.SetForegroundWindow(h))
            if not ok or int(user32.GetForegroundWindow() or 0) != int(hwnd):
                fg_tid = user32.GetWindowThreadProcessId(wintypes.HWND(fg), None) if fg else 0
                cur_tid = kernel32.GetCurrentThreadId()
                attached = False
                if fg_tid and fg_tid != cur_tid:
                    attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
                try:
                    user32.BringWindowToTop(h)
                    user32.ShowWindow(h, _SW_SHOW)
                    user32.SetForegroundWindow(h)
                finally:
                    if attached:
                        user32.AttachThreadInput(fg_tid, cur_tid, False)
            time.sleep(0.15)

    return bool(user32.IsWindow(h) and not user32.IsIconic(h))


def minimize_window(hwnd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    user32 = ctypes.windll.user32
    h = wintypes.HWND(int(hwnd))
    if not user32.IsWindow(h):
        return False
    return bool(user32.ShowWindow(h, _SW_MINIMIZE))


def set_window_exclude_from_capture(hwnd: int, exclude: bool = True) -> bool:
    """
    设置窗口对 DXGI / WGC / BitBlt 等截屏后端不可见（WDA_EXCLUDEFROMCAPTURE），
    但用户实体显示器上仍正常可见，避免悬浮日志窗遮挡 MaaFramework 识图。
    """
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32, _, _, _, _ = _get_win32_libs()
        user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        h = wintypes.HWND(int(hwnd))
        if not user32.IsWindow(h):
            return False
        flag = _WDA_EXCLUDEFROMCAPTURE if exclude else _WDA_NONE
        return bool(user32.SetWindowDisplayAffinity(h, flag))
    except Exception:
        return False


def set_window_click_through(hwnd: int, click_through: bool, *, no_activate: bool = True) -> bool:
    """
    原位切换顶层悬浮窗的 WS_EX_TRANSPARENT（鼠标穿透）与 WS_EX_NOACTIVATE（永不抢焦点），
    避免 Qt 重建 HWND 导致闪烁或丢失 WDA_EXCLUDEFROMCAPTURE 标记。
    """
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32, _, _, _, _ = _get_win32_libs()
        h = wintypes.HWND(int(hwnd))
        if not user32.IsWindow(h):
            return False
        get_fn = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
        set_fn = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
        get_fn.argtypes = [wintypes.HWND, ctypes.c_int]
        get_fn.restype = ctypes.c_ssize_t
        set_fn.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_fn.restype = ctypes.c_ssize_t
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL

        ex_style = int(get_fn(h, _GWL_EXSTYLE))
        ex_style |= _WS_EX_TOOLWINDOW
        if no_activate:
            ex_style |= _WS_EX_NOACTIVATE
        if click_through:
            ex_style |= _WS_EX_TRANSPARENT
        else:
            ex_style &= ~_WS_EX_TRANSPARENT
        set_fn(h, _GWL_EXSTYLE, ex_style)
        user32.SetWindowPos(
            h,
            wintypes.HWND(_HWND_TOPMOST),
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
        )
        return True
    except Exception:
        return False


def keep_window_topmost_no_activate(hwnd: int) -> bool:
    """在不抢占焦点的前提下维持悬浮窗处于 HWND_TOPMOST 顶层。"""
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32, _, _, _, _ = _get_win32_libs()
        h = wintypes.HWND(int(hwnd))
        if not user32.IsWindow(h):
            return False
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        return bool(
            user32.SetWindowPos(
                h,
                wintypes.HWND(_HWND_TOPMOST),
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
            )
        )
    except Exception:
        return False


def is_frame_mostly_black(img: Any, mean_threshold: float = 2.0) -> bool:
    """判断截图帧是否为纯黑/异常空白帧（用于 PrintWindow/DXGI 自动降级探测）。"""
    try:
        if img is None or getattr(img, "ndim", 0) != 3:
            return True
        h, w = img.shape[:2]
        if h < 64 or w < 64:
            return True
        sample = img[:: max(1, h // 32), :: max(1, w // 32)]
        return float(sample.mean()) < mean_threshold
    except Exception:
        return True


def _is_bgra_buffer_black(buf: bytes, width: int, height: int) -> bool:
    if not buf or width < 64 or height < 64:
        return True
    stride = width * 4
    step_y = max(1, height // 24)
    step_x = max(1, width // 24)
    total = 0
    count = 0
    for y in range(0, height, step_y):
        row = y * stride
        for x in range(0, width, step_x):
            off = row + x * 4
            total += buf[off] + buf[off + 1] + buf[off + 2]
            count += 3
    return count == 0 or (total / float(count)) < 2.0


def is_window_rendering_ready(hwnd: int) -> bool:
    """使用纯 Win32 抓帧判断新启动的游戏窗口是否已完成尺寸初始化并渲染出非纯黑画面（不触碰 WGC/D3D11）。"""
    info = inspect_window(hwnd)
    if info is None or info.is_minimized or info.client_width < 640 or info.client_height < 360:
        return False
    captured = capture_native_hwnd_bgra(hwnd)
    if captured is None:
        return False
    w, h, raw = captured
    return not _is_bgra_buffer_black(raw, w, h)


def capture_native_hwnd_bgra(hwnd: int) -> tuple[int, int, bytes] | None:
    """
    为本地 PC 游戏窗口提供毫秒级内存预览抓帧（返回 width, height, BGRA32 bytes）：
    - 先尝试 PrintWindow(PW_CLIENTONLY | PW_RENDERFULLCONTENT)
    - 若 DX11/DX12 渲染返回黑屏或失败，自动回退为按窗口客户区屏幕坐标抓取桌面 DC（支持硬件加速游戏画面）
    """
    if os.name != "nt" or not hwnd:
        return None
    user32, _, _, _, gdi32 = _get_win32_libs()
    h = wintypes.HWND(int(hwnd))
    if not user32.IsWindow(h) or user32.IsIconic(h):
        return None

    rect = wintypes.RECT()
    if not user32.GetClientRect(h, ctypes.byref(rect)):
        return None
    w = int(rect.right - rect.left)
    h_px = int(rect.bottom - rect.top)
    if w < 64 or h_px < 64:
        return None

    bmi = _BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h_px
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0

    def _read_bits(mem_dc: int, bmp: int) -> bytes | None:
        buf = ctypes.create_string_buffer(w * h_px * 4)
        lines = gdi32.GetDIBits(mem_dc, bmp, 0, h_px, buf, ctypes.byref(bmi), 0)
        return buf.raw if lines == h_px else None

    # 1. PrintWindow 尝试（若窗口支持 DWM 合成则无需位于最前）
    hwnd_dc = user32.GetDC(h)
    if hwnd_dc:
        mem_dc = bmp = old_obj = 0
        try:
            mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
            bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h_px) if mem_dc else 0
            if mem_dc and bmp:
                old_obj = gdi32.SelectObject(mem_dc, bmp)
                ok = user32.PrintWindow(h, mem_dc, 3) or user32.PrintWindow(h, mem_dc, 2)
                if ok:
                    raw = _read_bits(mem_dc, bmp)
                    if raw and not _is_bgra_buffer_black(raw, w, h_px):
                        return w, h_px, raw
        finally:
            if old_obj and mem_dc:
                gdi32.SelectObject(mem_dc, old_obj)
            if bmp:
                gdi32.DeleteObject(bmp)
            if mem_dc:
                gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(h, hwnd_dc)

    # 2. ScreenDC BitBlt 回退（兼容 UE / DX11 / DX12 无边框与窗口化画面）
    pt = _POINT(0, 0)
    if not user32.ClientToScreen(h, ctypes.byref(pt)):
        return None
    screen_dc = user32.GetDC(0)
    if not screen_dc:
        return None
    mem_dc = bmp = old_obj = 0
    try:
        mem_dc = gdi32.CreateCompatibleDC(screen_dc)
        bmp = gdi32.CreateCompatibleBitmap(screen_dc, w, h_px) if mem_dc else 0
        if not (mem_dc and bmp):
            return None
        old_obj = gdi32.SelectObject(mem_dc, bmp)
        ok = gdi32.BitBlt(mem_dc, 0, 0, w, h_px, screen_dc, pt.x, pt.y, _SRCCOPY | _CAPTUREBLT)
        if not ok:
            ok = gdi32.BitBlt(mem_dc, 0, 0, w, h_px, screen_dc, pt.x, pt.y, _SRCCOPY)
        if not ok:
            return None
        raw = _read_bits(mem_dc, bmp)
        if not raw:
            return None
        return w, h_px, raw
    finally:
        if old_obj and mem_dc:
            gdi32.SelectObject(mem_dc, old_obj)
        if bmp:
            gdi32.DeleteObject(bmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(0, screen_dc)


def launch_native_client(launch_path: str) -> tuple[bool, str]:
    """使用 ShellExecuteW 启动本地客户端/启动器（自动兼容 .exe / .lnk / UAC 提权启动器，避免 WinError 740）。"""
    raw = str(launch_path or "").strip().strip('"')
    if not raw:
        return False, "未配置本地客户端启动路径，请先在设置页选择官方启动器或 WeGame 路径"

    is_uri = "://" in raw and not re.match(r"^[A-Za-z]:[/\\]", raw)
    workdir = ""
    if not is_uri:
        p = Path(raw)
        if not p.is_file():
            return False, f"配置的启动路径不存在: {raw}"
        raw = str(p.resolve())
        workdir = str(p.parent)

    if os.name != "nt":
        return False, "仅支持在 Windows 平台启动本地 PC 客户端"

    shell32 = ctypes.windll.shell32
    shell32.ShellExecuteW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = ctypes.c_void_p

    ret = int(shell32.ShellExecuteW(None, "open", raw, None, workdir or None, 1) or 0)
    if ret <= 32:
        if ret == 5:
            return False, "启动本地客户端被系统权限拒绝或用户取消了 UAC 授权"
        return False, f"无法启动本地客户端 (ShellExecute 错误码={ret})"
    return True, f"已拉起本地客户端: {Path(raw).name if not is_uri else raw}"


def relaunch_gui_as_admin(project_root: Path) -> tuple[bool, str]:
    """以管理员权限（UAC runas）重新启动当前 GUI 应用。"""
    if os.name != "nt":
        return False, "仅 Windows 支持管理员权限提权重启"
    if is_process_admin():
        return True, "当前已处于管理员权限"

    launcher_exe = project_root / "MaaDeltaForce.exe"
    if not launcher_exe.is_file():
        launcher_exe = project_root / "DeltaForceMaa.exe"
    if launcher_exe.is_file():
        exe = str(launcher_exe)
        params = None
    else:
        import sys

        py_exe = Path(sys.executable)
        exe = str(py_exe)
        gui_script = project_root / "gui_app.py"
        params = f'-X utf8 "{gui_script}"'

    shell32 = ctypes.windll.shell32
    shell32.ShellExecuteW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = ctypes.c_void_p

    ret = int(shell32.ShellExecuteW(None, "runas", exe, params, str(project_root), 1) or 0)
    if ret <= 32:
        return False, "未完成管理员授权（可能已取消 UAC 提示）"
    return True, "正在以管理员身份重启控制台..."


def close_native_game_window(
    hwnd: int | None = None,
    *,
    class_regex: str = NATIVE_GAME_CLASS_REGEX,
    window_regex: str = NATIVE_GAME_WINDOW_REGEX,
    timeout_sec: float = 10.0,
) -> bool:
    """安全关闭本地《三角洲行动》游戏窗口（优先 WM_CLOSE 优雅退出，超时后再按游戏 PID 精确终止）。"""
    if os.name != "nt":
        return True

    info = inspect_window(hwnd) if hwnd else find_native_game_window(class_regex, window_regex)
    if info is None:
        return True

    user32, kernel32, _, _, _ = _get_win32_libs()
    h = wintypes.HWND(info.hwnd)
    user32.PostMessageW(h, _WM_CLOSE, 0, 0)

    deadline = time.time() + max(1.5, float(timeout_sec))
    while time.time() < deadline:
        if not is_hwnd_alive(info.hwnd):
            return True
        time.sleep(0.25)

    # 仅在窗口仍未响应退出且确认为游戏本体进程时精确终止该 PID
    if is_hwnd_alive(info.hwnd) and info.pid:
        exe_l = info.exe_name.lower()
        if not exe_l or "deltaforce" in exe_l or info.class_name == "UnrealWindow":
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel32.TerminateProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            proc = kernel32.OpenProcess(_PROCESS_TERMINATE, False, int(info.pid))
            if proc:
                try:
                    kernel32.TerminateProcess(proc, 0)
                finally:
                    kernel32.CloseHandle(proc)
            time.sleep(0.6)

    return not is_hwnd_alive(info.hwnd)


def _iter_registry_install_dirs() -> list[Path]:
    dirs: list[Path] = []
    if winreg is None:
        return dirs

    uninstall_roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    keywords = ("三角洲", "deltaforce", "delta force", "wegame")

    for hive, subkey in uninstall_roots:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                count = winreg.QueryInfoKey(key)[0]
                for i in range(count):
                    try:
                        name = winreg.EnumKey(key, i)
                        with winreg.OpenKey(key, name) as item:
                            display = ""
                            install_loc = ""
                            display_icon = ""
                            for val_name, attr in (
                                ("DisplayName", "display"),
                                ("InstallLocation", "loc"),
                                ("DisplayIcon", "icon"),
                            ):
                                try:
                                    val, _ = winreg.QueryValueEx(item, val_name)
                                    if isinstance(val, str):
                                        if attr == "display":
                                            display = val
                                        elif attr == "loc":
                                            install_loc = val
                                        else:
                                            display_icon = val
                                except OSError:
                                    pass
                            hay = f"{name} {display} {install_loc} {display_icon}".lower()
                            if not any(k in hay for k in keywords):
                                continue
                            if install_loc:
                                p = Path(install_loc.strip().strip('"'))
                                if p.is_dir():
                                    dirs.append(p)
                            if display_icon:
                                icon_p = Path(display_icon.split(",")[0].strip().strip('"'))
                                if icon_p.is_file():
                                    dirs.append(icon_p.parent)
                    except OSError:
                        continue
        except OSError:
            continue

    # 腾讯 / WeGame 专用注册表键
    direct_keys = [
        (winreg.HKEY_CURRENT_USER, r"Software\Tencent\WeGame", "Path"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Tencent\WeGame", "Path"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Tencent\WeGame", "Path"),
    ]
    for hive, subkey, val_name in direct_keys:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, val_name)
                if isinstance(val, str) and val.strip():
                    p = Path(val.strip().strip('"'))
                    if p.is_file():
                        dirs.append(p.parent)
                    elif p.is_dir():
                        dirs.append(p)
        except OSError:
            continue
    return dirs


def discover_native_launch_paths() -> list[dict[str, str]]:
    """
    自动探测本机《三角洲行动》国服官方启动器 / WeGame 路径（只读扫描常见安装目录与注册表）。
    返回按优先级排序的列表：[{"label": ..., "path": ..., "kind": "launcher"|"wegame"}]。
    """
    found: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(path: Path, label: str, kind: str) -> None:
        if not path.is_file():
            return
        norm = str(path.resolve())
        key = norm.lower()
        if key in seen:
            return
        seen.add(key)
        found.append({"label": label, "path": norm, "kind": kind})

    # 1. 从注册表得到的目录中搜索启动器与 WeGame
    reg_dirs = _iter_registry_install_dirs()
    for base in reg_dirs:
        for rel in (
            "WeGameLauncher/launcher.exe",
            "delta_force_launcher.exe",
            "Launcher/delta_force_launcher.exe",
            "DeltaForce/Launcher/delta_force_launcher.exe",
            "DeltaForce/WeGameLauncher/launcher.exe",
        ):
            _add(base / rel, "三角洲行动官方启动器", "launcher")
        for rel in ("wegame.exe", "WeGame.exe"):
            _add(base / rel, "WeGame 客户端", "wegame")

    # 2. 扫描本机存在盘符的常见安装目录（浅层检查，毫秒级完成）
    drives = [f"{chr(c)}:\\" for c in range(ord("C"), ord("I")) if os.path.isdir(f"{chr(c)}:\\")]
    for drv in drives:
        root = Path(drv)
        # WeGameApps 下的三角洲目录（兼容盘符根目录及 Program Files 下的 WeGameApps）
        for rail_rel in (
            "WeGameApps/rail_apps",
            "Program Files (x86)/WeGameApps/rail_apps",
            "Program Files/WeGameApps/rail_apps",
        ):
            rail_apps = root / rail_rel
            if not rail_apps.is_dir():
                continue
            try:
                for child in rail_apps.iterdir():
                    if not child.is_dir():
                        continue
                    cname = child.name.lower()
                    if "三角洲" in child.name or "delta" in cname or "2001918" in cname:
                        _add(child / "WeGameLauncher" / "launcher.exe", "三角洲行动启动器 (WeGameLauncher)", "launcher")
                        _add(child / "Launcher" / "delta_force_launcher.exe", "三角洲行动官方启动器 (WeGameApps)", "launcher")
                        _add(child / "delta_force_launcher.exe", "三角洲行动官方启动器 (WeGameApps)", "launcher")
            except OSError:
                pass

        for rel_dir in (
            "DeltaForce",
            "Program Files/DeltaForce",
            "Program Files (x86)/DeltaForce",
            "Games/DeltaForce",
            "Game/DeltaForce",
            "三角洲行动",
            "Games/三角洲行动",
        ):
            d = root / rel_dir
            if d.is_dir():
                _add(d / "WeGameLauncher" / "launcher.exe", "三角洲行动启动器", "launcher")
                _add(d / "Launcher" / "delta_force_launcher.exe", "三角洲行动官方启动器", "launcher")
                _add(d / "delta_force_launcher.exe", "三角洲行动官方启动器", "launcher")

        for wg_rel in (
            "WeGame/wegame.exe",
            "Program Files (x86)/WeGame/wegame.exe",
            "Program Files/WeGame/wegame.exe",
            "Games/WeGame/wegame.exe",
        ):
            _add(root / wg_rel, "WeGame 客户端", "wegame")

    # 官方启动器优先于 WeGame
    found.sort(key=lambda item: (0 if item["kind"] == "launcher" else 1, item["path"].lower()))
    return found


# ---------- 画面配置检测、备份与自动切窗口化（解决全屏低分辨率切换异常） ----------


@dataclass
class NativeDisplayConfigReport:
    config_dir: Path | None
    user_setting_hd_path: Path | None
    game_user_settings_path: Path | None
    monitor_width: int
    monitor_height: int
    hd_display_mode: int | None
    hd_resolution: tuple[int, int] | None
    ue_fullscreen_mode: int | None
    ue_preferred_fullscreen_mode: int | None
    ue_resolution: tuple[int, int] | None
    needs_windowed_fix: bool
    reason: str
    has_backup: bool
    backup_created_at: str = ""

    @property
    def monitor_text(self) -> str:
        if self.monitor_width > 0 and self.monitor_height > 0:
            return f"{self.monitor_width}x{self.monitor_height}"
        return "未知"

    @property
    def summary_text(self) -> str:
        if self.config_dir is None:
            return "未定位到《三角洲行动》画面配置目录（请先配置启动器路径或启动一次游戏）"
        parts: list[str] = [f"显示器 {self.monitor_text}"]
        if self.hd_display_mode is not None:
            mode_lbl = DISPLAY_MODE_LABELS.get(self.hd_display_mode, str(self.hd_display_mode))
            res_lbl = f"{self.hd_resolution[0]}x{self.hd_resolution[1]}" if self.hd_resolution else "未知分辨率"
            parts.append(f"画质配置: {mode_lbl} ({res_lbl})")
        if self.ue_fullscreen_mode is not None:
            ue_lbl = DISPLAY_MODE_LABELS.get(self.ue_fullscreen_mode, str(self.ue_fullscreen_mode))
            ue_res = f"{self.ue_resolution[0]}x{self.ue_resolution[1]}" if self.ue_resolution else "未知分辨率"
            parts.append(f"引擎启动配置: {ue_lbl} ({ue_res})")
        if self.needs_windowed_fix:
            parts.append(f"⚠️ {self.reason}")
        else:
            parts.append("✓ 无全屏低分辨率冲突")
        if self.has_backup:
            parts.append("已备份原配置")
        return " ｜ ".join(parts)


def get_primary_monitor_resolution() -> tuple[int, int]:
    """获取主显示器物理分辨率（不受进程 DPI 缩放影响，优先读取注册表原生模式防游戏临时切分辨率干扰）。"""
    if os.name != "nt":
        return 0, 0
    user32 = ctypes.windll.user32
    for mode in (_ENUM_REGISTRY_SETTINGS, _ENUM_CURRENT_SETTINGS):
        try:
            dm = _DEVMODEW()
            dm.dmSize = ctypes.sizeof(_DEVMODEW)
            if user32.EnumDisplaySettingsW(None, mode, ctypes.byref(dm)):
                w, h = int(dm.dmPelsWidth), int(dm.dmPelsHeight)
                if w >= 640 and h >= 480:
                    return w, h
        except Exception:
            continue
    try:
        w = int(user32.GetSystemMetrics(0))
        h = int(user32.GetSystemMetrics(1))
        if w >= 640 and h >= 480:
            return w, h
    except Exception:
        pass
    return 0, 0


def _candidate_config_dirs_from_anchor(anchor: Path) -> list[Path]:
    cands: list[Path] = []
    cur = anchor if anchor.is_dir() else anchor.parent
    for _ in range(4):
        cands.append(cur / "Saved" / "Config" / "WindowsClient")
        cands.append(cur / "DeltaForce" / "Saved" / "Config" / "WindowsClient")
        cands.append(cur / "Game" / "DeltaForce" / "Saved" / "Config" / "WindowsClient")
        if cur.parent == cur:
            break
        cur = cur.parent
    return cands


def find_native_display_config_dir(
    launch_path: str = "",
    *,
    game_exe_path: str = "",
) -> Path | None:
    """定位《三角洲行动》WindowsClient 画面配置目录（含 UserSystemSettingHD.ini / GameUserSettings.ini）。"""
    anchors: list[Path] = []
    if game_exe_path:
        anchors.append(Path(game_exe_path))
    else:
        win = find_native_game_window()
        if win is not None and win.exe_path:
            anchors.append(Path(win.exe_path))

    raw_launch = str(launch_path or "").strip().strip('"')
    if raw_launch and "://" not in raw_launch:
        anchors.append(Path(raw_launch))

    for item in discover_native_launch_paths():
        anchors.append(Path(item["path"]))

    local_app = os.environ.get("LOCALAPPDATA", "")
    extra_dirs: list[Path] = []
    if local_app:
        extra_dirs.append(Path(local_app) / "DeltaForce" / "Saved" / "Config" / "WindowsClient")
        extra_dirs.append(Path(local_app) / "Delta Force" / "Saved" / "Config" / "WindowsClient")

    seen: set[str] = set()
    candidates: list[Path] = []
    for anc in anchors:
        for d in _candidate_config_dirs_from_anchor(anc):
            key = str(d).lower()
            if key not in seen:
                seen.add(key)
                candidates.append(d)
    for d in extra_dirs:
        key = str(d).lower()
        if key not in seen:
            seen.add(key)
            candidates.append(d)

    for d in candidates:
        if not d.is_dir():
            continue
        if (d / "UserSystemSettingHD.ini").is_file() or (d / "GameUserSettings.ini").is_file():
            return d
    return None


def _read_ue_ini_section_values(path: Path, section_name: str) -> dict[str, str]:
    """只读解析 UE INI 指定节的键值对（兼容重复键与非标准行，不抛出 DuplicateOptionError）。"""
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except Exception:
        return {}

    target = section_name.strip().lower()
    in_section = False
    values: dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(";") or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped[1:-1].strip().lower() == target
            continue
        if in_section and "=" in stripped:
            k, v = stripped.split("=", 1)
            values[k.strip()] = v.strip()
    return values


def _patch_ue_ini_section(path: Path, section_name: str, updates: dict[str, str]) -> bool:
    """
    逐行无损更新 Unreal Engine INI 文件指定节的键值：
    - 保留全部注释、空行、换行风格（CRLF/LF）及重复键（如 ZoomDataHD / SOLMarkingItems）；
    - 已存在的目标键原地替换，缺失的目标键紧跟节头插入；
    - 使用同目录临时文件 + os.replace 原子写入，防止意外断电损坏游戏配置。
    """
    if not path.is_file():
        return False
    raw_bytes = path.read_bytes()
    newline = "\r\n" if b"\r\n" in raw_bytes else "\n"
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    text = raw_bytes.decode("utf-8-sig" if has_bom else "utf-8", errors="replace")
    lines = text.splitlines(keepends=False)

    target = section_name.strip().lower()
    section_start = -1
    section_end = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if section_start >= 0:
                section_end = idx
                break
            if stripped[1:-1].strip().lower() == target:
                section_start = idx

    changed = False
    if section_start < 0:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section_name}]")
        for k, v in updates.items():
            lines.append(f"{k}={v}")
        changed = True
    else:
        remaining = dict(updates)
        for idx in range(section_start + 1, section_end):
            stripped = lines[idx].strip()
            if not stripped or stripped.startswith(";") or stripped.startswith("#") or "=" not in stripped:
                continue
            key_raw = stripped.split("=", 1)[0].strip()
            if key_raw in remaining:
                new_line = f"{key_raw}={remaining.pop(key_raw)}"
                if lines[idx] != new_line:
                    lines[idx] = new_line
                    changed = True
        if remaining:
            insert_pos = section_start + 1
            for k, v in remaining.items():
                lines.insert(insert_pos, f"{k}={v}")
                insert_pos += 1
            changed = True

    if not changed:
        return False

    trailing_nl = text.endswith("\n") or text.endswith("\r")
    out_text = newline.join(lines) + (newline if trailing_nl else "")
    out_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + out_text.encode("utf-8")

    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp_path.write_bytes(out_bytes)
    os.replace(tmp_path, path)
    return True


def _parse_int(val: str | None) -> int | None:
    if val is None:
        return None
    m = re.match(r"^\s*(-?\d+)", str(val))
    return int(m.group(1)) if m else None


def _parse_xy_tuple(val: str | None) -> tuple[int, int] | None:
    if not val:
        return None
    mx = re.search(r"X\s*=\s*(\d+)", str(val), re.IGNORECASE)
    my = re.search(r"Y\s*=\s*(\d+)", str(val), re.IGNORECASE)
    if not (mx and my):
        return None
    w, h = int(mx.group(1)), int(my.group(1))
    return (w, h) if (w > 0 and h > 0) else None


def _load_display_backup_meta(backup_dir: Path = DEFAULT_DISPLAY_BACKUP_DIR) -> dict[str, Any] | None:
    meta_path = backup_dir / "backup_meta.json"
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def get_native_display_backup_meta(backup_dir: Path = DEFAULT_DISPLAY_BACKUP_DIR) -> dict[str, Any] | None:
    return _load_display_backup_meta(backup_dir)


def has_native_display_backup(backup_dir: Path = DEFAULT_DISPLAY_BACKUP_DIR) -> bool:
    meta = _load_display_backup_meta(backup_dir)
    return bool(meta and isinstance(meta.get("files"), dict) and meta["files"])


def wait_for_game_exit_and_restore_display(
    pid: int = 0,
    *,
    backup_dir: Path = DEFAULT_DISPLAY_BACKUP_DIR,
    flush_delay_sec: float = 1.5,
    max_wait_sec: float = 12 * 3600.0,
) -> tuple[bool, str]:
    """
    等待指定游戏 PID 与《三角洲行动》主窗口完全退出，延迟一小段时间等 UE 落盘后自动恢复原始画面配置。
    用于用户手动关闭 GUI 时游戏仍在运行的场景。
    """
    if not has_native_display_backup(backup_dir):
        return False, "当前没有待恢复的画面配置备份"

    deadline = time.time() + max(5.0, float(max_wait_sec))
    proc_handle = 0
    kernel32 = None
    if os.name == "nt" and pid > 0:
        try:
            _, kernel32, _, _, _ = _get_win32_libs()
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            proc_handle = kernel32.OpenProcess(_SYNCHRONIZE, False, int(pid)) or 0
        except Exception:
            proc_handle = 0

    try:
        if proc_handle and kernel32 is not None:
            while time.time() < deadline:
                if not has_native_display_backup(backup_dir):
                    return False, "备份已被其他进程恢复或清理"
                res = int(kernel32.WaitForSingleObject(proc_handle, 2000))
                if res == _WAIT_OBJECT_0:
                    break
        while time.time() < deadline:
            if not has_native_display_backup(backup_dir):
                return False, "备份已被其他进程恢复或清理"
            if find_native_game_window() is None:
                break
            time.sleep(1.5)
    finally:
        if proc_handle and kernel32 is not None:
            try:
                kernel32.CloseHandle(proc_handle)
            except Exception:
                pass

    if find_native_game_window() is not None:
        return False, "等待游戏退出超时，暂不覆盖运行中的画面配置"

    if flush_delay_sec > 0:
        time.sleep(flush_delay_sec)
    if not has_native_display_backup(backup_dir):
        return False, "备份已被恢复或清理"
    return restore_native_display_config(backup_dir=backup_dir, allow_while_running=False)


def inspect_native_display_config(
    launch_path: str = "",
    *,
    config_dir: Path | None = None,
    monitor_size: tuple[int, int] | None = None,
    backup_dir: Path = DEFAULT_DISPLAY_BACKUP_DIR,
) -> NativeDisplayConfigReport:
    """
    检查本地《三角洲行动》画面配置是否存在「全屏模式且分辨率小于显示器物理分辨率」的问题。
    """
    mon_w, mon_h = monitor_size if monitor_size is not None else get_primary_monitor_resolution()
    cfg_dir = config_dir if config_dir is not None else find_native_display_config_dir(launch_path)
    meta = _load_display_backup_meta(backup_dir)
    has_backup = bool(meta and meta.get("files"))
    backup_ts = str(meta.get("created_at") or "") if meta else ""

    if cfg_dir is None or not cfg_dir.is_dir():
        return NativeDisplayConfigReport(
            config_dir=None,
            user_setting_hd_path=None,
            game_user_settings_path=None,
            monitor_width=mon_w,
            monitor_height=mon_h,
            hd_display_mode=None,
            hd_resolution=None,
            ue_fullscreen_mode=None,
            ue_preferred_fullscreen_mode=None,
            ue_resolution=None,
            needs_windowed_fix=False,
            reason="",
            has_backup=has_backup,
            backup_created_at=backup_ts,
        )

    hd_path = cfg_dir / "UserSystemSettingHD.ini"
    gus_path = cfg_dir / "GameUserSettings.ini"
    hd_file = hd_path if hd_path.is_file() else None
    gus_file = gus_path if gus_path.is_file() else None

    hd_vals = _read_ue_ini_section_values(hd_file, "/Script/GPGlobalDefines.ClientVideoSettingHD") if hd_file else {}
    gus_vals = _read_ue_ini_section_values(gus_file, "/Script/Engine.GameUserSettings") if gus_file else {}

    hd_mode = _parse_int(hd_vals.get("DisplayMode"))
    hd_res = _parse_xy_tuple(hd_vals.get("RealViewportResolution"))

    ue_fs = _parse_int(gus_vals.get("FullscreenMode"))
    ue_pref = _parse_int(gus_vals.get("PreferredFullscreenMode"))
    ue_eff_mode = ue_fs if ue_fs is not None else ue_pref
    ue_w = _parse_int(gus_vals.get("ResolutionSizeX")) or _parse_int(gus_vals.get("LastUserConfirmedResolutionSizeX"))
    ue_h = _parse_int(gus_vals.get("ResolutionSizeY")) or _parse_int(gus_vals.get("LastUserConfirmedResolutionSizeY"))
    ue_res = (ue_w, ue_h) if (ue_w and ue_h and ue_w > 0 and ue_h > 0) else None

    reasons: list[str] = []
    if mon_w > 0 and mon_h > 0:
        eff_hd_res = hd_res or ue_res
        if hd_mode == 0 and eff_hd_res is not None and (eff_hd_res[0] < mon_w or eff_hd_res[1] < mon_h):
            reasons.append(
                f"UserSystemSettingHD.ini 为独占全屏且分辨率 {eff_hd_res[0]}x{eff_hd_res[1]} < 显示器 {mon_w}x{mon_h}"
            )
        if ue_eff_mode == 0 and ue_res is not None and (ue_res[0] < mon_w or ue_res[1] < mon_h):
            reasons.append(
                f"GameUserSettings.ini 为全屏模式且分辨率 {ue_res[0]}x{ue_res[1]} < 显示器 {mon_w}x{mon_h}"
            )

    return NativeDisplayConfigReport(
        config_dir=cfg_dir,
        user_setting_hd_path=hd_file,
        game_user_settings_path=gus_file,
        monitor_width=mon_w,
        monitor_height=mon_h,
        hd_display_mode=hd_mode,
        hd_resolution=hd_res,
        ue_fullscreen_mode=ue_eff_mode,
        ue_preferred_fullscreen_mode=ue_pref,
        ue_resolution=ue_res,
        needs_windowed_fix=bool(reasons),
        reason="；".join(reasons),
        has_backup=has_backup,
        backup_created_at=backup_ts,
    )


def backup_and_switch_display_to_windowed(
    launch_path: str = "",
    *,
    config_dir: Path | None = None,
    monitor_size: tuple[int, int] | None = None,
    backup_dir: Path = DEFAULT_DISPLAY_BACKUP_DIR,
    allow_while_running: bool = False,
    trigger: str = "auto",
) -> tuple[bool, str, NativeDisplayConfigReport]:
    """
    若检测到「全屏且分辨率小于显示器物理分辨率」，自动备份原始画面 INI 到 config/native_display_backup/，
    并将配置无损切换为窗口化模式（DisplayMode=2 / FullscreenMode=2 / PreferredFullscreenMode=2）。
    返回 (changed, message, updated_report)。
    """
    report = inspect_native_display_config(
        launch_path,
        config_dir=config_dir,
        monitor_size=monitor_size,
        backup_dir=backup_dir,
    )
    if report.config_dir is None:
        return False, "未找到《三角洲行动》画面配置目录（Saved/Config/WindowsClient）", report

    if not report.needs_windowed_fix:
        return False, f"画面配置正常（{report.summary_text}），无需修改", report

    if not allow_while_running and find_native_game_window() is not None:
        return (
            False,
            "检测到《三角洲行动》正在运行：为避免关闭游戏时覆盖配置文件，请先退出游戏后再点击切换（或由下次自动启动前自动切换）。",
            report,
        )

    # 1. 仅在尚未存在原始备份时创建备份，确保绝不覆盖用户最初的原始配置
    existing_meta = _load_display_backup_meta(backup_dir)
    if not existing_meta or not existing_meta.get("files"):
        backup_dir.mkdir(parents=True, exist_ok=True)
        files_meta: dict[str, dict[str, str]] = {}
        for src in (report.user_setting_hd_path, report.game_user_settings_path):
            if src is None or not src.is_file():
                continue
            dst = backup_dir / src.name
            shutil.copy2(src, dst)
            sha = hashlib.sha256(src.read_bytes()).hexdigest()
            files_meta[src.name] = {
                "original_path": str(src.resolve()),
                "backup_file": src.name,
                "sha256": sha,
            }
        meta_payload = {
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "trigger": str(trigger or "auto"),
            "config_dir": str(report.config_dir.resolve()),
            "monitor_resolution": f"{report.monitor_width}x{report.monitor_height}",
            "reason": report.reason,
            "files": files_meta,
        }
        meta_tmp = backup_dir / f"backup_meta.{os.getpid()}.tmp"
        meta_tmp.write_text(json.dumps(meta_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(meta_tmp, backup_dir / "backup_meta.json")

    # 2. 逐行无损改为窗口化（UE EWindowMode::Windowed = 2）
    modified_files: list[str] = []
    try:
        if report.user_setting_hd_path is not None and report.hd_display_mode == 0:
            if _patch_ue_ini_section(
                report.user_setting_hd_path,
                "/Script/GPGlobalDefines.ClientVideoSettingHD",
                {"DisplayMode": "2"},
            ):
                modified_files.append(report.user_setting_hd_path.name)

        if report.game_user_settings_path is not None and report.ue_fullscreen_mode == 0:
            if _patch_ue_ini_section(
                report.game_user_settings_path,
                "/Script/Engine.GameUserSettings",
                {
                    "FullscreenMode": "2",
                    "LastConfirmedFullscreenMode": "2",
                    "PreferredFullscreenMode": "2",
                },
            ):
                modified_files.append(report.game_user_settings_path.name)
    except PermissionError as exc:
        return (
            False,
            f"写入画面配置文件被拒绝（文件可能设为只读或需管理员权限）: {exc}",
            report,
        )

    after_report = inspect_native_display_config(
        launch_path,
        config_dir=report.config_dir,
        monitor_size=(report.monitor_width, report.monitor_height),
        backup_dir=backup_dir,
    )
    if modified_files:
        msg = (
            f"检测到低分辨率全屏冲突（{report.reason}），已备份原配置到 "
            f"{backup_dir} 并将 {', '.join(modified_files)} 改为窗口化模式（DisplayMode/FullscreenMode=2）"
        )
        return True, msg, after_report
    return False, "画面配置已是窗口化，未产生改动", after_report


def restore_native_display_config(
    *,
    backup_dir: Path = DEFAULT_DISPLAY_BACKUP_DIR,
    allow_while_running: bool = False,
) -> tuple[bool, str]:
    """一键恢复之前备份的《三角洲行动》原始画面配置文件。"""
    meta = _load_display_backup_meta(backup_dir)
    if not meta or not isinstance(meta.get("files"), dict) or not meta["files"]:
        return False, "当前没有可恢复的画面配置备份"

    if not allow_while_running and find_native_game_window() is not None:
        return False, "检测到《三角洲行动》正在运行，请先退出游戏后再恢复原画面配置（避免被游戏退出时覆盖）"

    restored: list[str] = []
    for fname, finfo in meta["files"].items():
        if not isinstance(finfo, dict):
            continue
        orig_path = Path(str(finfo.get("original_path") or ""))
        bak_path = backup_dir / str(finfo.get("backup_file") or fname)
        if not orig_path.parent.is_dir() or not bak_path.is_file():
            continue
        try:
            tmp_path = orig_path.with_name(f"{orig_path.name}.{os.getpid()}.restore.tmp")
            shutil.copy2(bak_path, tmp_path)
            os.replace(tmp_path, orig_path)
            restored.append(orig_path.name)
        except PermissionError as exc:
            return False, f"恢复 {orig_path.name} 失败（文件可能为只读或权限不足）: {exc}"

    if not restored:
        return False, "备份文件缺失或原游戏配置目录不存在，无法恢复"

    # 恢复成功后清理本次备份标记，避免误判仍处于修改状态
    try:
        for p in backup_dir.iterdir():
            if p.is_file():
                p.unlink(missing_ok=True)
    except Exception:
        pass
    return True, f"已恢复原始画面配置：{', '.join(restored)}"
