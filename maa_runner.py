from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import re
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from maa.controller import (
    CustomController,
    MaaWin32InputMethodEnum,
    MaaWin32ScreencapMethodEnum,
    Win32Controller,
)
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent.accounts import (
    DEFAULT_ACCOUNT_ID,
    CloudAccount,
    get_account_by_id,
    get_account_paths,
    list_all_cloud_shell_window_regex,
    load_accounts_registry,
    normalize_account_id,
)
from agent.actions import BlackSiteCraftOrchestrator, BlackSiteFetchProfitsAction
from agent.native_client import (
    NATIVE_GAME_CLASS_REGEX,
    NATIVE_GAME_WINDOW_REGEX,
    NativeWindowInfo,
    backup_and_switch_display_to_windowed,
    check_uipi_mismatch,
    close_native_game_window,
    ensure_window_ready_for_interaction,
    find_launcher_window,
    find_native_game_window,
    has_native_display_backup,
    inspect_native_display_config,
    inspect_window,
    is_frame_mostly_black,
    is_process_admin,
    is_window_rendering_ready,
    launch_native_client,
    normalize_input_mode,
    normalize_screencap_mode,
    resolve_maa_input_methods,
    resolve_maa_screencap_candidates,
    restore_native_display_config,
    wait_for_game_exit_and_restore_display,
)
from cdp_controller import CdpCloudController


PROJECT_ROOT = Path(__file__).resolve().parent
RESOURCE_DIR = PROJECT_ROOT / "resource"
GUI_SETTINGS_PATH = PROJECT_ROOT / "config" / "gui_settings.json"

AUTO_LAUNCH_TASKS = {
    "CloudStartEntry",
    "EnterBlackSiteEntry",
    "NativeEnterBlackSiteEntry",
    "BlackSiteAutoCraftEntry",
    "BlackSiteCraftLoopEntry",
    "BlackSiteProfitCraftEntry",
    "BlackSiteProfitLoopEntry",
}


def _load_gui_native_defaults() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "native_screencap": "auto",
        "native_input": "seize",
        "native_launch_path": "",
        "native_auto_launch": False,
        "native_auto_click_launcher": True,
        "native_focus_before_action": True,
        "native_minimize_on_wait": False,
        "native_auto_fix_fullscreen_res": True,
        "native_window_regex": NATIVE_GAME_WINDOW_REGEX,
    }
    if not GUI_SETTINGS_PATH.is_file():
        return defaults
    try:
        data = json.loads(GUI_SETTINGS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key in defaults:
                if key in data and data[key] is not None:
                    defaults[key] = data[key]
    except Exception:
        pass
    return defaults


class StaticImageController(CustomController):
    """离线测试用控制器：用本地静态截图验证 MaaFramework Pipeline 与 PP-OCRv6。"""

    def __init__(self, image_path: Path) -> None:
        super().__init__()
        if not image_path.is_file():
            raise FileNotFoundError(f"无法读取测试图片: {image_path}")
        with Image.open(image_path) as pil_img:
            rgb = np.asarray(pil_img.convert("RGB"), dtype=np.uint8)
        self._img = np.ascontiguousarray(rgb[:, :, ::-1])

    def connect(self) -> bool:
        return True

    def request_uuid(self) -> str:
        return "static-image-test"

    def screencap(self) -> np.ndarray:
        return self._img.copy()

    def click(self, x: int, y: int) -> bool:
        print(f"[StaticImageController] click({x}, {y})")
        return True

    def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
        print(f"[StaticImageController] touch_down({contact}, {x}, {y})")
        return True

    def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
        return True

    def touch_up(self, contact: int) -> bool:
        return True

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
        print(f"[StaticImageController] swipe({x1},{y1} -> {x2},{y2}, {duration}ms)")
        return True

    def key_down(self, keycode: int) -> bool:
        print(f"[StaticImageController] key_down({keycode})")
        return True

    def key_up(self, keycode: int) -> bool:
        return True

    def click_key(self, keycode: int) -> bool:
        print(f"[StaticImageController] click_key({keycode})")
        return True

    def input_text(self, text: str) -> bool:
        print(f"[StaticImageController] input_text({text!r})")
        return True

    def scroll(self, dx: int, dy: int) -> bool:
        print(f"[StaticImageController] scroll({dx}, {dy})")
        return True

    def start_app(self, intent: str) -> bool:
        return True

    def stop_app(self, intent: str) -> bool:
        return True


def find_target_hwnd(class_regex: str, window_regex: str) -> tuple[int, str, str]:
    cls_pat = re.compile(class_regex)
    win_pat = re.compile(window_regex)
    windows = Toolkit.find_desktop_windows()
    for w in windows:
        if cls_pat.search(w.class_name) and win_pat.search(w.window_name):
            return w.hwnd, w.class_name, w.window_name
    if "UnrealWindow" in class_regex:
        hint = "请先启动《三角洲行动》本地客户端，或在设置页配置启动器路径并开启自动拉起。"
    else:
        hint = "请先在 GUI 中点击「启动云游戏外壳」，或运行 scripts/launch_start_cloud.bat。"
    raise RuntimeError(
        f"未找到目标窗口 (class_regex={class_regex!r}, window_regex={window_regex!r})。\n{hint}"
    )


def _cloud_shell_window_regex(env_name: str, account_id: str = DEFAULT_ACCOUNT_ID) -> str:
    return get_account_paths(account_id, env_name=env_name).shell_window_regex


def _is_hwnd_alive(hwnd: int) -> bool:
    if not hwnd:
        return False
    try:
        return bool(ctypes.windll.user32.IsWindow(wintypes.HWND(int(hwnd))))
    except Exception:
        return False


def close_cloud_shell_windows(
    env_name: str,
    timeout_sec: float = 5.0,
    *,
    account_id: str | None = DEFAULT_ACCOUNT_ID,
    close_all_accounts: bool = False,
) -> int:
    """关闭指定账号（或当前环境全部账号）对应的 DeltaForce CloudShell 外壳窗口。"""
    cls_pat = re.compile(r"^MaaEnd\.CloudShell$")
    if close_all_accounts or account_id is None:
        win_pat = re.compile(list_all_cloud_shell_window_regex(env_name))
    else:
        win_pat = re.compile(_cloud_shell_window_regex(env_name, account_id))
    matched_hwnds: list[int] = []
    for w in Toolkit.find_desktop_windows():
        if cls_pat.search(w.class_name) and win_pat.search(w.window_name):
            matched_hwnds.append(int(w.hwnd))

    if not matched_hwnds:
        return 0

    user32 = ctypes.windll.user32
    wm_close = 0x0010
    pids: set[int] = set()
    for hwnd in matched_hwnds:
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        if pid.value:
            pids.add(int(pid.value))
        user32.PostMessageW(wintypes.HWND(hwnd), wm_close, 0, 0)

    deadline = time.time() + max(1.0, float(timeout_sec))
    while time.time() < deadline:
        if not any(_is_hwnd_alive(h) for h in matched_hwnds):
            return len(matched_hwnds)
        time.sleep(0.2)

    # 若窗口未能通过 WM_CLOSE 及时退出，仅按对应 PID 精确结束进程
    still_alive = [h for h in matched_hwnds if _is_hwnd_alive(h)]
    if still_alive and pids:
        kernel32 = ctypes.windll.kernel32
        process_terminate = 0x0001
        for pid_val in pids:
            handle = kernel32.OpenProcess(process_terminate, False, int(pid_val))
            if handle:
                try:
                    kernel32.TerminateProcess(handle, 0)
                finally:
                    kernel32.CloseHandle(handle)
        time.sleep(0.5)

    return len(matched_hwnds)


def _cdp_page_ready(port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        raw = opener.open(f"http://127.0.0.1:{port}/json/list", timeout=1.5).read().decode("utf-8")
        targets = json.loads(raw)
        return any(t.get("type") == "page" and t.get("webSocketDebuggerUrl") for t in targets)
    except Exception:
        return False


def _launch_cloud_shell_process(
    env_name: str,
    debug_port: int | None = None,
    account_id: str = DEFAULT_ACCOUNT_ID,
) -> None:
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        str(PROJECT_ROOT / "launch_cloud_shell.py"),
        "--env",
        env_name,
        "--account",
        normalize_account_id(account_id),
    ]
    if debug_port is not None:
        cmd.extend(["--debug-port", str(debug_port)])
    subprocess.Popen(
        cmd,
        cwd=str(PROJECT_ROOT),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def pick_next_rotation_account(
    accounts: list[CloudAccount],
    schedule: dict[str, dict[str, Any]],
    *,
    now: float,
    wake_lead: int = 150,
) -> tuple[CloudAccount | None, float]:
    """
    从已启用的账号列表中选出下一次应执行的账号及距到期的剩余秒数。
    - 跳过已触发安全验证被熔断的账号（blocked=True）
    - 返回 (account, remaining_sec)；若所有账号均已熔断返回 (None, 0.0)
    """
    candidates: list[tuple[float, int, CloudAccount]] = []
    for idx, acc in enumerate(accounts):
        if not acc.enabled:
            continue
        st = schedule.get(acc.id) or {}
        if st.get("blocked"):
            continue
        next_ts = float(st.get("next_run_ts", 0.0))
        candidates.append((next_ts, idx, acc))

    if not candidates:
        return None, 0.0

    candidates.sort(key=lambda item: (item[0], item[1]))
    earliest_ts, _, best_acc = candidates[0]
    remaining = max(0.0, earliest_ts - float(now))
    if remaining <= max(0, int(wake_lead)):
        return best_acc, 0.0
    return best_acc, remaining


def _check_cloud_shell_black_border(controller: Any) -> None:
    """检测高 DPI 缩放错位导致的右下大面积黑边（画面缩在左上 2/3），命中时立即提示用户处理。"""
    try:
        img = controller.post_screencap().wait().get()
        if img is None or getattr(img, "ndim", 0) != 3:
            return
        h, w = img.shape[:2]
        if h < 200 or w < 300:
            return
        tl_mean = float(img[: int(h * 0.55), : int(w * 0.55)].mean())
        right_mean = float(img[:, int(w * 0.78) :].mean())
        bottom_mean = float(img[int(h * 0.78) :, :].mean())
        if tl_mean > 15.0 and right_mean < 3.0 and bottom_mean < 3.0:
            print(
                f"[Runner] ⚠️ 检测到云游戏画面右下角存在大面积纯黑边（分辨率 {w}x{h}，"
                "疑似 Windows 高 DPI 缩放错位导致识别区域偏移）。请关闭并重新打开云游戏外壳；"
                "若仍出现，请右键 cloud-shell\\maaend-cloud.exe → 属性 → 兼容性 → 更改高 DPI 设置 → 勾选「替代高 DPI 缩放行为：应用程序」。"
            )
    except Exception:
        pass


def _try_click_native_launcher(
    resource: Resource | None,
    launch_path: str,
    input_mode: str,
    env_tag: str,
) -> bool:
    """若检测到本地官方启动器或托盘驻留 WeGame 窗口，自动唤醒置前并尝试点击「启动」按钮。"""
    if resource is None:
        return False
    launcher_win = find_launcher_window(launch_path, include_hidden_tray=True)
    if launcher_win is None:
        return False

    uipi_bad, uipi_msg = check_uipi_mismatch(launcher_win)
    if uipi_bad:
        print(f"[Runner][{env_tag}] ⚠️ {uipi_msg}")
        return False

    if not launcher_win.is_visible:
        print(
            f"[Runner][{env_tag}] 检测到 WeGame/启动器窗口在系统托盘隐藏 "
            f"(HWND={launcher_win.hwnd}, {launcher_win.resolution_text})，正在自动唤醒显示..."
        )
    ensure_window_ready_for_interaction(launcher_win.hwnd, bring_to_front=True, restore_wait_sec=0.6)
    refreshed_launcher = inspect_window(launcher_win.hwnd)
    if refreshed_launcher is not None:
        launcher_win = refreshed_launcher
    if not launcher_win.is_visible and launcher_win.exe_path:
        # 兜底：若直接 ShowWindow 未能从托盘唤出 WeGame，尝试拉起同目录上层 wegame.exe 激活主界面
        wg_cand = Path(launcher_win.exe_path).parent.parent / "wegame.exe"
        if wg_cand.is_file():
            launch_native_client(str(wg_cand))
            time.sleep(1.2)
            ensure_window_ready_for_interaction(launcher_win.hwnd, bring_to_front=True, restore_wait_sec=0.6)
    mouse_m, key_m = resolve_maa_input_methods(input_mode)
    # 启动器仅需一次性点击，优先使用 DXGI，避免在主进程连接游戏前先反复初始化/销毁 FramePool (WGC/WinRT)
    for sc_name, sc_enum in (
        ("dxgi", int(MaaWin32ScreencapMethodEnum.DXGI_DesktopDup_Window)),
        ("framepool", int(MaaWin32ScreencapMethodEnum.FramePool)),
        ("printwindow", int(MaaWin32ScreencapMethodEnum.PrintWindow)),
        ("gdi", int(MaaWin32ScreencapMethodEnum.GDI)),
    ):
        ctrl = Win32Controller(
            hWnd=launcher_win.hwnd,
            screencap_method=sc_enum,
            mouse_method=mouse_m,
            keyboard_method=key_m,
        )
        ctrl.set_screenshot_target_short_side(720)
        if not ctrl.post_connection().wait().succeeded:
            continue
        frame = ctrl.post_screencap().wait().get()
        if is_frame_mostly_black(frame):
            continue
        helper_tasker = Tasker()
        if not helper_tasker.bind(resource, ctrl):
            continue
        print(
            f"[Runner][{env_tag}] 检测到官方启动器窗口 ({launcher_win.exe_name}, {sc_name})，"
            "尝试自动点击「启动」按钮..."
        )
        job = helper_tasker.post_task("NativeLauncherClickLaunchEntry").wait()
        if job.succeeded:
            print(f"[Runner][{env_tag}] 已点击本地启动器「启动」按钮，等待游戏主窗口拉起...")
            return True
        return False
    return False


def _ensure_native_game_window(
    args: argparse.Namespace,
    *,
    resource: Resource | None = None,
    should_auto_launch: bool = False,
    stop_check: Any = None,
) -> NativeWindowInfo:
    env_tag = args.env.upper()
    win_regex = str(getattr(args, "native_window_regex", "") or NATIVE_GAME_WINDOW_REGEX)
    win = find_native_game_window(NATIVE_GAME_CLASS_REGEX, win_regex)
    if win is not None:
        try:
            disp_report = inspect_native_display_config(
                str(getattr(args, "native_launch_path", "") or ""),
            )
            if disp_report.needs_windowed_fix:
                print(
                    f"[Runner][{env_tag}] ⚠️ 检测到画面配置文件存在低分辨率全屏设置（{disp_report.reason}）；"
                    "当前游戏已在运行，建议关闭游戏后在设置页点击「检查并切换窗口化」或下次由助手自动备份切换。"
                )
        except Exception:
            pass
        return win

    launch_path = str(getattr(args, "native_launch_path", "") or "").strip()
    auto_launch_cfg = bool(getattr(args, "native_auto_launch", False))
    auto_click_launcher = bool(getattr(args, "native_auto_click_launcher", True))
    auto_fix_display = bool(getattr(args, "native_auto_fix_fullscreen_res", True))
    launch_timeout = max(30, int(getattr(args, "native_launch_timeout", 180) or 180))

    existing_launcher = (
        find_launcher_window(launch_path, include_hidden_tray=True) if should_auto_launch else None
    )
    can_use_existing_launcher = bool(existing_launcher is not None and auto_click_launcher)

    if not can_use_existing_launcher and not (should_auto_launch and auto_launch_cfg and launch_path):
        raise RuntimeError(
            f"未找到目标窗口 (class_regex={NATIVE_GAME_CLASS_REGEX!r}, window_regex={win_regex!r})。\n"
            "请先启动《三角洲行动》本地客户端，或在设置页配置启动器路径并开启自动拉起。"
        )

    # 游戏尚未拉起前：自动检查是否配置了「全屏且分辨率小于显示器」，命中则先备份原 INI 并切窗口化防止切分辨率 bug
    if auto_fix_display:
        try:
            changed, disp_msg, disp_report = backup_and_switch_display_to_windowed(
                launch_path,
                allow_while_running=False,
            )
            if changed:
                print(f"[Runner][{env_tag}] {disp_msg}")
            elif disp_report.needs_windowed_fix:
                print(f"[Runner][{env_tag}] ⚠️ {disp_msg}")
        except Exception as exc:
            print(f"[Runner][{env_tag}] 检查画面配置文件失败（忽略，继续启动）: {exc}")

    if can_use_existing_launcher and existing_launcher is not None:
        state_tag = "托盘隐藏" if not existing_launcher.is_visible else existing_launcher.resolution_text
        print(
            f"[Runner][{env_tag}] 未检测到游戏本体窗口，但检测到已打开启动器/WeGame 窗口 "
            f"({existing_launcher.title!r}, {state_tag})，直接唤醒并自动点击「启动」..."
        )
    else:
        print(f"[Runner][{env_tag}] 未检测到本地游戏窗口，正在自动启动本地客户端: {launch_path}")
        ok, msg = launch_native_client(launch_path)
        if not ok:
            raise RuntimeError(msg)
        print(f"[Runner][{env_tag}] {msg}，等待游戏窗口拉起（最长 {launch_timeout} 秒）...")

    deadline = time.time() + launch_timeout
    last_launcher_try = 0.0
    launcher_clicked = False
    fallback_launched = not can_use_existing_launcher
    while time.time() < deadline:
        if stop_check and stop_check():
            raise RuntimeError("等待本地客户端启动时收到停止信号")
        win = find_native_game_window(NATIVE_GAME_CLASS_REGEX, win_regex)
        if win is not None:
            print(f"[Runner][{env_tag}] 检测到本地游戏主窗口已出现，等待 DX12 画面渲染就绪...")
            ready_deadline = time.time() + 18.0
            min_wait_until = time.time() + 5.0
            while time.time() < ready_deadline:
                if stop_check and stop_check():
                    raise RuntimeError("等待本地客户端初始化时收到停止信号")
                if time.time() >= min_wait_until and is_window_rendering_ready(win.hwnd):
                    break
                time.sleep(0.5)
            refreshed = inspect_window(win.hwnd)
            return refreshed or win
        now = time.time()
        if auto_click_launcher and (not launcher_clicked) and (now - last_launcher_try >= 8.0):
            last_launcher_try = now
            try:
                if _try_click_native_launcher(
                    resource,
                    launch_path,
                    str(getattr(args, "native_input", "seize")),
                    env_tag,
                ):
                    launcher_clicked = True
                elif (not fallback_launched) and launch_path and auto_launch_cfg:
                    print(f"[Runner][{env_tag}] 现有 WeGame 窗口未显示三角洲启动页，尝试通过启动器跳转: {launch_path}")
                    ok_fb, msg_fb = launch_native_client(launch_path)
                    fallback_launched = True
                    print(f"[Runner][{env_tag}] {msg_fb}" if ok_fb else f"[Runner][{env_tag}] ⚠️ {msg_fb}")
            except Exception as exc:
                print(f"[Runner][{env_tag}] 尝试自动点击启动器失败（忽略，继续等待）: {exc}")
        time.sleep(1.0)

    raise RuntimeError(
        f"自动启动本地《三角洲行动》客户端超时（>{launch_timeout}s），"
        "请确认启动器已登录并能正常进入游戏。"
    )


def _probe_native_screencap_isolated(
    hwnd: int,
    sc_name: str,
    input_mode: str,
    *,
    timeout_sec: float = 10.0,
) -> tuple[bool, str]:
    """
    在隔离短生命周期子进程中预检指定本地截图后端（特别是 FramePool/WGC）。
    若 MaaWin32ControlUnit.dll 发生 C++ 访问冲突 (0xC0000005) 崩溃，仅影响探针子进程，
    主运行器可捕获并安全降级到 DXGI，避免整个收菜任务突然中断。
    """
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        str(Path(__file__).resolve()),
        "--probe-native-screencap",
        str(int(hwnd)),
        "--native-screencap",
        str(sc_name),
        "--native-input",
        str(input_mode),
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return False, "探针超时"
    except Exception as exc:
        return False, f"探针启动失败: {exc}"

    out = (proc.stdout or "").strip()
    if proc.returncode == 0 and "PROBE_OK" in out:
        return True, out
    if proc.returncode in (-1073741819, 3221225477):
        return False, "底层截图组件访问冲突 (0xC0000005)"
    detail = out.splitlines()[-1] if out else f"exit={proc.returncode}"
    return False, detail


def _run_native_screencap_probe_cli(hwnd: int, sc_name: str, input_mode: str) -> int:
    """内部探针入口：验证单次 Win32Controller 连接与抓帧是否可用且非黑帧。"""
    Toolkit.init_option(str(PROJECT_ROOT))
    candidates = resolve_maa_screencap_candidates(sc_name)
    _, sc_enum = candidates[0]
    mouse_m, key_m = resolve_maa_input_methods(input_mode)
    ctrl = Win32Controller(
        hWnd=int(hwnd),
        screencap_method=sc_enum,
        mouse_method=mouse_m,
        keyboard_method=key_m,
    )
    ctrl.set_screenshot_target_short_side(720)
    if not ctrl.post_connection().wait().succeeded:
        print("PROBE_CONNECT_FAILED")
        return 2
    frame = ctrl.post_screencap().wait().get()
    if frame is None or is_frame_mostly_black(frame):
        print("PROBE_BLACK_FRAME")
        return 3
    print(f"PROBE_OK {frame.shape[1]}x{frame.shape[0]}")
    return 0


def create_native_controller(
    win: NativeWindowInfo,
    *,
    screencap_mode: str = "auto",
    input_mode: str = "seize",
    dry_run: bool = False,
    focus_before_action: bool = True,
    env_tag: str = "PROD",
    isolate_framepool_probe: bool = True,
) -> tuple[Win32Controller, str, NativeWindowInfo]:
    """创建并探测本地 PC 客户端 Win32Controller（含 UIPI 权限校验、最小化恢复、16:9 校验与防崩溃自动降级）。"""
    uipi_bad, uipi_msg = check_uipi_mismatch(win)
    if uipi_bad:
        if dry_run:
            print(f"[Runner][{env_tag}] ⚠️ {uipi_msg}")
        else:
            raise RuntimeError(uipi_msg)
    elif not is_process_admin():
        print(
            f"[Runner][{env_tag}] 提示：当前未以管理员身份运行；若本地客户端点击无响应，请使用「以管理员身份重启」。"
        )

    if win.is_minimized or (focus_before_action and not dry_run):
        ensure_window_ready_for_interaction(
            win.hwnd,
            bring_to_front=(focus_before_action and not dry_run),
        )
        refreshed = inspect_window(win.hwnd)
        if refreshed is not None:
            win = refreshed

    admin_tag = "管理员" if is_process_admin() else "普通权限"
    print(
        f"[Runner][{env_tag}] 已匹配本地游戏窗口: HWND={win.hwnd}, class={win.class_name!r}, "
        f"title={win.title!r}, 分辨率={win.resolution_text}, 运行权限={admin_tag}"
    )

    if win.is_16_9 is False:
        print(
            f"[Runner][{env_tag}] ⚠️ 当前游戏客户区分辨率为 {win.resolution_text}（非 16:9 比例），"
            "可能导致 OCR/点击坐标偏移；建议将游戏设为 16:9 窗口化或无边框（如 1920x1080 / 1280x720）。"
        )

    sc_mode = normalize_screencap_mode(screencap_mode)
    in_mode = normalize_input_mode(input_mode)
    mouse_m, key_m = resolve_maa_input_methods(in_mode)
    candidates = resolve_maa_screencap_candidates(sc_mode)

    fallback_ctrl: Win32Controller | None = None
    fallback_name: str = candidates[0][0]
    for sc_name, sc_enum in candidates:
        # auto 模式下先在隔离子进程中预检 FramePool，防止 MaaWin32ControlUnit.dll 0xC0000005 拖垮主进程
        if sc_name == "framepool" and len(candidates) > 1 and isolate_framepool_probe:
            probe_ok, probe_msg = _probe_native_screencap_isolated(win.hwnd, sc_name, in_mode)
            if not probe_ok:
                print(
                    f"[Runner][{env_tag}] ⚠️ 截图后端 framepool 隔离预检未通过（{probe_msg}），自动降级切换下一后端..."
                )
                continue

        ctrl = Win32Controller(
            hWnd=win.hwnd,
            screencap_method=sc_enum,
            mouse_method=mouse_m,
            keyboard_method=key_m,
        )
        ctrl.set_screenshot_target_short_side(720)
        if not ctrl.post_connection().wait().succeeded:
            print(f"[Runner][{env_tag}] 截图后端 {sc_name} 连接失败，尝试下一候选...")
            continue
        if fallback_ctrl is None:
            fallback_ctrl = ctrl
            fallback_name = sc_name
        frame = ctrl.post_screencap().wait().get()
        if frame is not None and not is_frame_mostly_black(frame):
            print(
                f"[Runner][{env_tag}] 本地客户端控制器就绪: screencap={sc_name}, input={in_mode}, "
                f"frame={frame.shape[1]}x{frame.shape[0]}"
            )
            return ctrl, sc_name, win
        if len(candidates) > 1:
            print(f"[Runner][{env_tag}] 截图后端 {sc_name} 返回空白/黑帧，自动切换下一后端...")

    if fallback_ctrl is not None:
        print(
            f"[Runner][{env_tag}] ⚠️ 所有候选截图后端均返回黑帧，暂时回退使用 {fallback_name}；"
            "若游戏处于独占全屏或已最小化，请切换为「无边框窗口」或「窗口模式」后重试。"
        )
        return fallback_ctrl, fallback_name, win

    raise RuntimeError("本地客户端控制器连接失败：所有截图后端均无法连接目标窗口。")


def _connect_controller_with_checks(
    args: argparse.Namespace,
    *,
    resource: Resource | None = None,
    stop_check: Any = None,
) -> tuple[Any, int]:
    """创建并连接控制器，返回 (controller, active_native_hwnd)。"""
    ctrl_mode = args.controller or ("cdp" if args.env == "dev" else "cloud")
    if not args.test_image and ctrl_mode == "native":
        should_auto_launch = (
            args.task in AUTO_LAUNCH_TASKS
            and not args.dry_run
            and not getattr(args, "no_auto_launch", False)
        )
        win = _ensure_native_game_window(
            args,
            resource=resource,
            should_auto_launch=should_auto_launch,
            stop_check=stop_check,
        )
        ctrl_obj, _sc_name, updated_win = create_native_controller(
            win,
            screencap_mode=str(getattr(args, "native_screencap", "auto")),
            input_mode=str(getattr(args, "native_input", "seize")),
            dry_run=bool(args.dry_run),
            focus_before_action=bool(getattr(args, "native_focus_before_action", True)),
            env_tag=args.env.upper(),
        )
        return ctrl_obj, updated_win.hwnd

    ctrl_obj = create_controller(args)
    if not ctrl_obj.post_connection().wait().succeeded:
        raise RuntimeError("控制器连接失败")
    if ctrl_mode == "cloud" and not args.test_image:
        _check_cloud_shell_black_border(ctrl_obj)
    return ctrl_obj, 0


def create_controller(args: argparse.Namespace):
    if args.test_image:
        ctrl = StaticImageController(Path(args.test_image).resolve())
        ctrl.set_screenshot_target_short_side(720)
        return ctrl

    ctrl_mode = args.controller or ("cdp" if args.env == "dev" else "cloud")
    should_auto_launch = (
        args.task in AUTO_LAUNCH_TASKS
        and not args.dry_run
        and not getattr(args, "no_auto_launch", False)
    )

    account_id = normalize_account_id(getattr(args, "account", DEFAULT_ACCOUNT_ID))

    if ctrl_mode == "cdp":
        if not _cdp_page_ready(args.cdp_port) and should_auto_launch:
            print(f"[Runner][{args.env.upper()}] 未检测到 CDP 云游戏外壳 (127.0.0.1:{args.cdp_port})，正在自动启动 (1280x720)...")
            _launch_cloud_shell_process(args.env, debug_port=args.cdp_port, account_id=account_id)
            deadline = time.time() + 25.0
            while time.time() < deadline:
                if _cdp_page_ready(args.cdp_port):
                    break
                time.sleep(0.5)
            time.sleep(3.0)
        print(f"[Runner][{args.env.upper()}] 使用 CDP 控制器连接 127.0.0.1:{args.cdp_port}")
        ctrl = CdpCloudController(host="127.0.0.1", port=args.cdp_port)
    elif ctrl_mode == "cloud":
        win_regex = _cloud_shell_window_regex(args.env, account_id)
        try:
            hwnd, cls, title = find_target_hwnd(r"^MaaEnd\.CloudShell$", win_regex)
        except RuntimeError:
            if not should_auto_launch:
                raise
            acc_paths = get_account_paths(account_id, env_name=args.env)
            print(
                f"[Runner][{args.env.upper()}] 未检测到账号「{acc_paths.account_name}」云游戏外壳窗口，正在自动启动 (1280x720)..."
            )
            _launch_cloud_shell_process(args.env, account_id=account_id)
            hwnd = cls = title = None
            deadline = time.time() + 25.0
            while time.time() < deadline:
                try:
                    hwnd, cls, title = find_target_hwnd(r"^MaaEnd\.CloudShell$", win_regex)
                    break
                except RuntimeError:
                    time.sleep(0.5)
            if hwnd is None:
                raise RuntimeError("自动启动云游戏外壳超时，请检查 cloud-shell/maaend-cloud.exe 是否正常运行。")
            print(f"[Runner][{args.env.upper()}] 云游戏外壳已启动，等待页面加载...")
            time.sleep(3.0)
        print(f"[Runner][{args.env.upper()}] 已匹配云游戏外壳窗口: HWND={hwnd}, class={cls!r}, title={title!r}")
        ctrl = Win32Controller(
            hWnd=hwnd,
            screencap_method=MaaWin32ScreencapMethodEnum.PrintWindow,
            mouse_method=MaaWin32InputMethodEnum.PostMessage,
            keyboard_method=MaaWin32InputMethodEnum.PostMessage,
        )
    else:
        win_regex = str(getattr(args, "native_window_regex", "") or NATIVE_GAME_WINDOW_REGEX)
        win = find_native_game_window(NATIVE_GAME_CLASS_REGEX, win_regex)
        if win is None:
            hwnd, cls, title = find_target_hwnd(NATIVE_GAME_CLASS_REGEX, win_regex)
        else:
            hwnd, cls, title = win.hwnd, win.class_name, win.title
        print(f"[Runner][{args.env.upper()}] 已匹配本地游戏窗口: HWND={hwnd}, class={cls!r}, title={title!r}")
        sc_candidates = resolve_maa_screencap_candidates(str(getattr(args, "native_screencap", "auto")))
        mouse_m, key_m = resolve_maa_input_methods(str(getattr(args, "native_input", "seize")))
        ctrl = Win32Controller(
            hWnd=hwnd,
            screencap_method=sc_candidates[0][1],
            mouse_method=mouse_m,
            keyboard_method=key_m,
        )

    ctrl.set_screenshot_target_short_side(720)
    return ctrl


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except Exception:
                pass

    native_defaults = _load_gui_native_defaults()

    parser = argparse.ArgumentParser(description="MaaDeltaForce (MaaFramework) 命令行运行器（支持云游戏与本地 PC 端）")
    parser.add_argument(
        "--env",
        choices=["prod", "dev"],
        default="prod",
        help="运行环境：prod=生产(Win32后台 + debug/prod), dev=开发(默认CDP 9229 + debug/dev + save_draw)",
    )
    parser.add_argument(
        "--controller",
        choices=["cloud", "cdp", "native"],
        default=None,
        help="控制器类型（留空则 prod 默认 cloud，dev 默认 cdp）",
    )
    parser.add_argument("--cdp-port", type=int, default=9229, help="CDP 调试端口 (默认: 9229)")
    parser.add_argument(
        "--account",
        default=DEFAULT_ACCOUNT_ID,
        help="云游戏账号 ID（默认 default；多账号模式下按账号隔离缓存、队列与倒计时）",
    )
    parser.add_argument(
        "--multi-account",
        action="store_true",
        help="云游戏多账号自动轮换挂机模式（单开外壳按各账号最早完工时间轮流收菜，全部在造时统一休眠省时长）",
    )
    parser.add_argument(
        "--task",
        default="BlackSiteAutoCraftEntry",
        help=(
            "要执行的 Pipeline 入口节点 (默认: BlackSiteAutoCraftEntry；"
            "可选 CloudStartEntry / EnterBlackSiteEntry / NativeEnterBlackSiteEntry / NativeExitGameEntry / "
            "BlackSiteFetchProfitsEntry / BlackSiteProfitCraftEntry / BlackSiteProfitLoopEntry / BlackSiteCraftLoopEntry)"
        ),
    )
    parser.add_argument("--profit", action="store_true", help="开启联机每小时最高利润方案（自动拉取 moligod 实时行情）")
    parser.add_argument("--level", default="all", help="联机收益折算的制造台等级: all / 1 / 2 / 3 (默认: all)")
    parser.add_argument("--sync-user-config", action="store_true", help="配合 BlackSiteFetchProfitsEntry 将 Top1 同步写入 user_config.yaml")
    parser.add_argument("--dry-run", action="store_true", help="仅识别状态，不执行点击与制造")
    parser.add_argument("--loop", action="store_true", help="持续循环挂机模式")
    parser.add_argument("--keepalive", type=int, default=180, help="云游戏保活间隔秒数 (默认: 180)")
    parser.add_argument("--no-auto-exit", action="store_true", help="循环等待期间不自动退出游戏")
    parser.add_argument("--no-auto-launch", action="store_true", help="未检测到目标窗口时不自动拉起外壳/客户端")
    parser.add_argument("--save-draw", action="store_true", help="强制开启 MaaFramework 识别可视化调试图")
    parser.add_argument("--no-save-draw", action="store_true", help="强制关闭识别可视化调试图")
    parser.add_argument("--test-image", default="", help="使用本地静态截图离线验证 Pipeline 与 OCR")

    # 本地 PC 客户端专属参数（未传时自动读取 config/gui_settings.json）
    parser.add_argument(
        "--native-screencap",
        choices=["auto", "framepool", "dxgi", "gdi", "printwindow"],
        default=str(native_defaults["native_screencap"]),
        help="本地 PC 客户端截图后端 (默认: auto)",
    )
    parser.add_argument(
        "--native-input",
        choices=["seize", "legacy", "send_message_cursor", "post_message_cursor"],
        default=str(native_defaults["native_input"]),
        help="本地 PC 客户端键鼠输入后端 (默认: seize)",
    )
    parser.add_argument(
        "--native-launch-path",
        default=str(native_defaults["native_launch_path"]),
        help="本地 PC 启动器/WeGame 路径（用于未启动时自动拉起及休眠后自动唤醒）",
    )
    parser.add_argument(
        "--native-window-regex",
        default=str(native_defaults["native_window_regex"]),
        help="本地 PC 游戏窗口标题正则 (默认: 三角洲行动)",
    )
    parser.add_argument(
        "--native-launch-timeout",
        type=int,
        default=180,
        help="自动启动本地客户端等待主窗口出现的超时秒数 (默认: 180)",
    )
    parser.add_argument(
        "--native-auto-launch",
        action=argparse.BooleanOptionalAction,
        default=bool(native_defaults["native_auto_launch"]),
        help="本地窗口未打开时自动启动客户端",
    )
    parser.add_argument(
        "--native-auto-click-launcher",
        action=argparse.BooleanOptionalAction,
        default=bool(native_defaults["native_auto_click_launcher"]),
        help="拉起官方启动器后自动点击「启动」按钮",
    )
    parser.add_argument(
        "--native-focus-before-action",
        action=argparse.BooleanOptionalAction,
        default=bool(native_defaults["native_focus_before_action"]),
        help="执行收菜操作前自动唤醒并置前本地游戏窗口",
    )
    parser.add_argument(
        "--native-minimize-on-wait",
        action=argparse.BooleanOptionalAction,
        default=bool(native_defaults["native_minimize_on_wait"]),
        help="循环等待期间自动最小化本地游戏窗口（不遮挡桌面）",
    )
    parser.add_argument(
        "--native-auto-fix-fullscreen-res",
        action=argparse.BooleanOptionalAction,
        default=bool(native_defaults["native_auto_fix_fullscreen_res"]),
        help="启动游戏前检测到全屏分辨率小于显示器时，自动备份原画面配置并改为窗口化",
    )
    parser.add_argument(
        "--probe-native-screencap",
        type=int,
        default=0,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--wait-restore-native-display",
        type=int,
        default=-1,
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args()

    if int(getattr(args, "probe_native_screencap", 0) or 0) > 0:
        return _run_native_screencap_probe_cli(
            int(args.probe_native_screencap),
            str(args.native_screencap),
            str(args.native_input),
        )
    if int(getattr(args, "wait_restore_native_display", -1)) >= 0:
        ok, msg = wait_for_game_exit_and_restore_display(int(args.wait_restore_native_display))
        print(f"[Runner] {msg}")
        return 0 if ok else 0

    ctrl_mode = args.controller or ("cdp" if args.env == "dev" else "cloud")
    if ctrl_mode == "native" and args.task == "EnterBlackSiteEntry":
        args.task = "NativeEnterBlackSiteEntry"

    log_dir = PROJECT_ROOT / "debug" / args.env
    log_dir.mkdir(parents=True, exist_ok=True)

    try:
        Toolkit.init_option(str(PROJECT_ROOT))
    except (FileNotFoundError, OSError) as exc:
        toolkit_dll = PROJECT_ROOT / "runtime" / "Lib" / "site-packages" / "maa" / "bin" / "MaaToolkit.dll"
        if (PROJECT_ROOT / "runtime").is_dir() and not toolkit_dll.is_file():
            print(
                "[Runner] ❌ 缺失核心组件 MaaToolkit.dll，可能已被杀毒软件（Windows Defender / 360 / 火绒等）误隔离。"
                "请将本程序目录加入杀软信任区后重新解压或安装。"
            )
        else:
            print(
                f"[Runner] ❌ 加载底层核心组件失败（{exc}）：通常为系统缺少或版本过旧的 "
                "Microsoft Visual C++ 2015-2022 (x64) 运行库所致，"
                "请安装 https://aka.ms/vs/17/release/vc_redist.x64.exe 后重启软件重试。"
            )
        return 1
    Tasker.set_log_dir(str(log_dir))
    save_draw = (args.env == "dev" or args.save_draw) and not args.no_save_draw
    Tasker.set_save_draw(save_draw)
    Tasker.set_save_on_error(True)

    orchestrator = BlackSiteCraftOrchestrator()
    resource = Resource()
    resource.register_custom_action("BlackSiteFetchProfitsAction", BlackSiteFetchProfitsAction())
    resource.register_custom_action("BlackSiteCraftOrchestrator", orchestrator)

    print(f"[Runner][{args.env.upper()}] 日志目录: {log_dir} | save_draw={save_draw}")
    print(f"[Runner][{args.env.upper()}] 加载资源包: {RESOURCE_DIR}")
    if not resource.post_bundle(str(RESOURCE_DIR)).wait().succeeded:
        raise RuntimeError(f"加载资源包失败: {RESOURCE_DIR}")
    print(f"[Runner][{args.env.upper()}] 资源加载完成，已加载节点数: {len(resource.node_list)}")

    stop_requested = False

    def _on_stop_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    for sig_name in ("SIGINT", "SIGTERM"):
        sig_obj = getattr(signal, sig_name, None)
        if sig_obj is not None:
            try:
                signal.signal(sig_obj, _on_stop_signal)
            except Exception:
                pass

    active_native_hwnd = 0

    def _connect_and_bind(tasker_obj: Tasker, *, max_attempts: int = 1) -> Any:
        nonlocal active_native_hwnd
        last_exc: Exception | None = None
        for attempt in range(1, max(1, int(max_attempts)) + 1):
            try:
                ctrl_obj, native_hwnd = _connect_controller_with_checks(
                    args,
                    resource=resource,
                    stop_check=lambda: stop_requested,
                )
                if not tasker_obj.bind(resource, ctrl_obj):
                    raise RuntimeError("Tasker 绑定 Resource/Controller 失败")
                active_native_hwnd = native_hwnd
                return ctrl_obj
            except Exception as exc:
                last_exc = exc
                if attempt >= max_attempts or stop_requested:
                    raise
                print(
                    f"[Runner][{args.env.upper()}] ⚠️ 重连目标窗口失败（第 {attempt}/{max_attempts} 次）: {exc}，5 秒后重试..."
                )
                if ctrl_mode in ("cloud", "cdp"):
                    close_cloud_shell_windows(args.env, account_id=normalize_account_id(args.account))
                for _ in range(5):
                    if stop_requested:
                        raise
                    time.sleep(1)
        raise last_exc or RuntimeError("控制器连接失败")

    tasker = Tasker()
    is_craft_task = args.task in (
        "BlackSiteAutoCraftEntry",
        "BlackSiteCraftLoopEntry",
        "BlackSiteProfitCraftEntry",
        "BlackSiteProfitLoopEntry",
    )
    use_profit = bool(args.profit or args.task in ("BlackSiteProfitCraftEntry", "BlackSiteProfitLoopEntry"))
    is_loop = bool(args.loop or args.task in ("BlackSiteCraftLoopEntry", "BlackSiteProfitLoopEntry"))
    runner_managed_cloud_loop = (
        is_craft_task
        and is_loop
        and not args.dry_run
        and not args.test_image
        and ctrl_mode in ("cloud", "cdp")
    )
    runner_managed_native_loop = (
        is_craft_task
        and is_loop
        and not args.dry_run
        and not args.test_image
        and ctrl_mode == "native"
    )

    if bool(getattr(args, "multi_account", False)) and ctrl_mode in ("cloud", "cdp") and is_craft_task and not args.dry_run and not args.test_image:
        return _run_multi_account_cloud_loop(
            args=args,
            ctrl_mode=ctrl_mode,
            tasker=tasker,
            orchestrator=orchestrator,
            connect_and_bind=_connect_and_bind,
            stop_check=lambda: stop_requested,
        )

    args.account = normalize_account_id(getattr(args, "account", DEFAULT_ACCOUNT_ID))
    active_acc = get_account_by_id(args.account)
    controller = _connect_and_bind(tasker)

    def _build_override(cycle_idx: int) -> dict[str, Any]:
        override: dict[str, Any] = {}
        if args.task == "BlackSiteFetchProfitsEntry":
            override[args.task] = {
                "custom_action_param": {
                    "level": args.level,
                    "top_n": 5,
                    "min_hourly_profit": 0,
                    "sync_user_config": bool(args.sync_user_config),
                    "account_id": active_acc.id,
                }
            }
        elif is_craft_task:
            cap_param: dict[str, Any] = {
                "dry_run": bool(args.dry_run or bool(args.test_image)),
                "loop": is_loop and not args.dry_run and not args.test_image,
                "use_profit_plan": use_profit,
                "refresh_profit": use_profit,
                "profit_level": args.level,
                "profit_top_n": 5,
                "profit_min_hourly": 0,
                "keepalive_interval": int(args.keepalive),
                "cycle_idx": int(cycle_idx),
                "controller_mode": ctrl_mode,
                "account_id": active_acc.id,
                "account_name": active_acc.name,
                "enter_task": "NativeEnterBlackSiteEntry" if ctrl_mode == "native" else "EnterBlackSiteEntry",
                "runner_handles_shell_sleep": runner_managed_cloud_loop,
                "runner_handles_native_sleep": runner_managed_native_loop,
                "native_hwnd": int(active_native_hwnd),
                "native_focus_before_action": bool(args.native_focus_before_action),
                "native_minimize_on_wait": bool(args.native_minimize_on_wait),
                "native_launch_path": str(args.native_launch_path or ""),
                "native_window_regex": str(args.native_window_regex or NATIVE_GAME_WINDOW_REGEX),
            }
            if args.no_auto_exit:
                cap_param["auto_exit_cloud_on_wait"] = False
                cap_param["auto_exit_native_on_wait"] = False
            elif ctrl_mode == "native":
                cap_param["auto_exit_cloud_on_wait"] = False
            override[args.task] = {"custom_action_param": cap_param}
        return override

    cycle_idx = 0
    consecutive_rebinds = 0
    max_consecutive_rebinds = 5

    while not stop_requested:
        pipeline_override = _build_override(cycle_idx)
        orchestrator.last_sleep_request = None
        print(f"[Runner][{args.env.upper()}] 开始执行任务: {args.task} (override={pipeline_override})")
        job = tasker.post_task(args.task, pipeline_override)
        detail = job.wait().get()

        # 若执行的是单独的 NativeExitGameEntry，兜底确认游戏窗口已彻底关闭并恢复原画面配置
        if args.task == "NativeExitGameEntry" and ctrl_mode == "native":
            if close_native_game_window(
                active_native_hwnd or None,
                window_regex=str(args.native_window_regex or NATIVE_GAME_WINDOW_REGEX),
                timeout_sec=10.0,
            ) and has_native_display_backup():
                time.sleep(1.0)
                rest_ok, rest_msg = restore_native_display_config(allow_while_running=False)
                if rest_ok:
                    print(f"[Runner][{args.env.upper()}] 游戏已退出，{rest_msg}")

        req = (
            orchestrator.last_sleep_request
            if (runner_managed_cloud_loop or runner_managed_native_loop)
            else None
        )
        if not req:
            print(
                f"[Runner][{args.env.upper()}] 任务结束: succeeded={job.succeeded}, "
                f"task_id={getattr(detail, 'task_id', None)}"
            )
            return 0 if job.succeeded else 1

        action = req.get("action")
        cycle_idx = int(req.get("cycle_idx", cycle_idx))

        if action == "close_shell_and_sleep":
            consecutive_rebinds = 0
            sleep_sec = max(1, int(req.get("sleep_sec", 60)))
            lead_sec = int(req.get("wake_lead", 150))
            closed = close_cloud_shell_windows(args.env, account_id=active_acc.id)
            wake_at = datetime.now() + timedelta(seconds=sleep_sec)
            h, rem = divmod(sleep_sec, 3600)
            m, s = divmod(rem, 60)
            if closed > 0:
                print(
                    f"[MaaCraft] 已退出云游戏并关闭外壳省时长，休眠 {h}:{m:02d}:{s:02d} "
                    f"（预计 {wake_at.strftime('%H:%M:%S')} 提前 {lead_sec}s 自动唤醒外壳并收菜）"
                )
            else:
                print(
                    f"[MaaCraft] 已退出云游戏省时长，休眠 {h}:{m:02d}:{s:02d} "
                    f"（预计 {wake_at.strftime('%H:%M:%S')} 提前 {lead_sec}s 自动唤醒外壳并收菜）"
                )
            for _ in range(sleep_sec):
                if stop_requested:
                    print("[Runner] 休眠期间收到停止信号，退出循环")
                    return 0
                time.sleep(1)

            if stop_requested:
                return 0
            print(f"[Runner][{args.env.upper()}] 休眠结束，正在自动唤醒云游戏外壳并重连...")
            controller = _connect_and_bind(tasker, max_attempts=3)
            continue

        if action == "close_native_and_sleep":
            consecutive_rebinds = 0
            sleep_sec = max(1, int(req.get("sleep_sec", 60)))
            lead_sec = int(req.get("wake_lead", 180))
            closed_ok = close_native_game_window(
                active_native_hwnd or None,
                window_regex=str(args.native_window_regex or NATIVE_GAME_WINDOW_REGEX),
                timeout_sec=12.0,
            )
            active_native_hwnd = 0
            if closed_ok and has_native_display_backup():
                time.sleep(1.0)
                rest_ok, rest_msg = restore_native_display_config(allow_while_running=False)
                if rest_ok:
                    print(f"[Runner][{args.env.upper()}] 休眠期间已自动还原画面配置：{rest_msg}")
            wake_at = datetime.now() + timedelta(seconds=sleep_sec)
            h, rem = divmod(sleep_sec, 3600)
            m, s = divmod(rem, 60)
            print(
                f"[MaaCraft] 已关闭本地游戏省功耗，休眠 {h}:{m:02d}:{s:02d} "
                f"（预计 {wake_at.strftime('%H:%M:%S')} 提前 {lead_sec}s 自动启动本地客户端并收菜）"
            )
            for _ in range(sleep_sec):
                if stop_requested:
                    print("[Runner] 休眠期间收到停止信号，退出循环")
                    return 0
                time.sleep(1)

            if stop_requested:
                return 0
            print(f"[Runner][{args.env.upper()}] 休眠结束，正在自动启动本地游戏客户端并重连...")
            live_defaults = _load_gui_native_defaults()
            if not str(args.native_launch_path or "").strip() and live_defaults.get("native_launch_path"):
                args.native_launch_path = str(live_defaults["native_launch_path"])
            args.native_auto_click_launcher = bool(
                live_defaults.get("native_auto_click_launcher", args.native_auto_click_launcher)
            )
            args.native_auto_fix_fullscreen_res = bool(
                live_defaults.get("native_auto_fix_fullscreen_res", args.native_auto_fix_fullscreen_res)
            )
            prev_auto_launch = args.native_auto_launch
            args.native_auto_launch = True
            try:
                controller = _connect_and_bind(tasker, max_attempts=3)
            finally:
                args.native_auto_launch = prev_auto_launch
            continue

        if action == "close_shell_and_stop":
            reason = str(req.get("reason") or "触发账号安全验证")
            close_cloud_shell_windows(args.env, account_id=active_acc.id)
            print(
                f"[Runner][{args.env.upper()}] 因触发账号安全验证（{reason}）已关闭云游戏外壳并中止任务，"
                "请手动打开云游戏扫码解锁后再重新启动。"
            )
            return 1

        if action == "close_native_and_stop":
            reason = str(req.get("reason") or "触发账号安全验证")
            closed_ok = close_native_game_window(
                active_native_hwnd or None,
                window_regex=str(args.native_window_regex or NATIVE_GAME_WINDOW_REGEX),
                timeout_sec=10.0,
            )
            if closed_ok and has_native_display_backup():
                time.sleep(1.0)
                rest_ok, rest_msg = restore_native_display_config(allow_while_running=False)
                if rest_ok:
                    print(f"[Runner][{args.env.upper()}] {rest_msg}")
            print(
                f"[Runner][{args.env.upper()}] 因触发账号安全验证（{reason}）已关闭本地游戏并中止任务，"
                "请手动登录游戏扫码解锁后再重新启动。"
            )
            return 1

        if action == "rebind_shell_and_retry":
            consecutive_rebinds += 1
            reason = str(req.get("reason") or "云游戏窗口已关闭或无法截图")
            if consecutive_rebinds > max_consecutive_rebinds:
                print(
                    f"[Runner][{args.env.upper()}] ❌ 连续 {max_consecutive_rebinds} 次重连云游戏外壳均失败（{reason}），中止任务"
                )
                return 1
            print(
                f"[Runner][{args.env.upper()}] 检测到云游戏外壳失联（{reason}），"
                f"正在自动重新拉起外壳并重连（第 {consecutive_rebinds}/{max_consecutive_rebinds} 次）..."
            )
            close_cloud_shell_windows(args.env, account_id=active_acc.id)
            for _ in range(3):
                if stop_requested:
                    return 0
                time.sleep(1)
            controller = _connect_and_bind(tasker, max_attempts=2)
            continue

        if action == "rebind_native_and_retry":
            consecutive_rebinds += 1
            reason = str(req.get("reason") or "本地游戏窗口失联或截图失败")
            if consecutive_rebinds > max_consecutive_rebinds:
                print(
                    f"[Runner][{args.env.upper()}] ❌ 连续 {max_consecutive_rebinds} 次重连本地游戏窗口均失败（{reason}），中止任务"
                )
                return 1
            print(
                f"[Runner][{args.env.upper()}] 检测到本地游戏窗口失联或异常（{reason}），"
                f"正在尝试恢复并重连（第 {consecutive_rebinds}/{max_consecutive_rebinds} 次）..."
            )
            for _ in range(4):
                if stop_requested:
                    return 0
                time.sleep(1)
            controller = _connect_and_bind(tasker, max_attempts=2)
            continue

        print(
            f"[Runner][{args.env.upper()}] 任务结束: succeeded={job.succeeded}, "
            f"task_id={getattr(detail, 'task_id', None)}"
        )
        return 0 if job.succeeded else 1

    return 0


def _safe_exit_cloud_and_close(tasker: Tasker, env_name: str, account_id: str, account_name: str) -> None:
    """尝试在关闭外壳前通过 ExitCloudGameEntry 退出 START 云游戏以立即停止计费时长。"""
    try:
        print(f"[Runner][MultiAccount] 正在安全退出【{account_name}】云游戏并关闭外壳省时长...")
        tasker.post_task("ExitCloudGameEntry").wait()
    except Exception as exc:
        print(f"[Runner][MultiAccount] 退出【{account_name}】云游戏流程异常（将直接关闭外壳）: {exc}")
    close_cloud_shell_windows(env_name, account_id=account_id)


def _run_multi_account_cloud_loop(
    *,
    args: argparse.Namespace,
    ctrl_mode: str,
    tasker: Tasker,
    orchestrator: BlackSiteCraftOrchestrator,
    connect_and_bind: Any,
    stop_check: Any,
) -> int:
    """
    云游戏多账号自动轮换调度器（单开外壳）：
    - 严格保持同一时刻仅开启 1 个云游戏外壳，轮流处理所有「参与轮换」的账号
    - 单个账号完成后自动安全退出云游戏并关闭外壳省时长，立即切换下一个到期账号
    - 所有账号均在制造中时，关闭外壳统一休眠至最早完工账号（提前 wake_lead 秒唤醒）
    - 单个账号触发安全验证或持续异常时仅跳过该账号，不影响其余账号继续收菜
    """
    from agent.craft_service import load_user_config

    schedule: dict[str, dict[str, Any]] = {}
    open_account_id: str | None = None
    open_account_name: str = ""
    cycle_counter = 0

    _, init_accounts = load_accounts_registry()
    enabled_init = [a for a in init_accounts if a.enabled]
    if not enabled_init:
        print("[Runner][MultiAccount] ❌ 未勾选任何参与轮换的云游戏账号，请先在「账号」页启用至少 1 个账号")
        return 1

    names_str = "、".join(a.name for a in enabled_init)
    print(f"[Runner][MultiAccount] 启动多账号自动轮换挂机，共 {len(enabled_init)} 个启用账号：{names_str}")

    while not stop_check():
        _, all_accounts = load_accounts_registry()
        enabled_accounts = [a for a in all_accounts if a.enabled]
        if not enabled_accounts:
            print("[Runner][MultiAccount] 所有账号均已被停用，结束轮换任务")
            if open_account_id:
                _safe_exit_cloud_and_close(tasker, args.env, open_account_id, open_account_name or open_account_id)
            return 0

        for acc in enabled_accounts:
            if acc.id not in schedule:
                schedule[acc.id] = {"next_run_ts": 0.0, "blocked": False, "errors": 0}

        global_ucfg = load_user_config()
        wake_lead = int(global_ucfg.get("cloud_wake_lead_seconds") or 150)
        exit_min_wait = int(global_ucfg.get("cloud_exit_min_wait") or 600)
        auto_exit_cloud = False if args.no_auto_exit else bool(global_ucfg.get("auto_exit_cloud_on_wait", True))

        now = time.time()
        target_acc, remaining_sec = pick_next_rotation_account(
            enabled_accounts,
            schedule,
            now=now,
            wake_lead=wake_lead,
        )
        if target_acc is None:
            print("[Runner][MultiAccount] ❌ 所有启用账号均因安全验证暂停，请逐一手动扫码解锁后再重新启动")
            if open_account_id:
                _safe_exit_cloud_and_close(tasker, args.env, open_account_id, open_account_name or open_account_id)
            return 1

        # 全部账号都在制造中，尚未到唤醒时间 -> 退出当前云游戏并统一休眠
        if remaining_sec > 0:
            sleep_sec = max(30, int(remaining_sec - wake_lead))
            same_single_stay_online = (
                len(enabled_accounts) == 1
                and open_account_id == target_acc.id
                and (not auto_exit_cloud or remaining_sec < exit_min_wait)
            )
            if not same_single_stay_online:
                if open_account_id:
                    _safe_exit_cloud_and_close(tasker, args.env, open_account_id, open_account_name or open_account_id)
                    open_account_id = None
                    open_account_name = ""
                close_cloud_shell_windows(args.env, close_all_accounts=True)
                wake_at = datetime.now() + timedelta(seconds=sleep_sec)
                h, rem = divmod(sleep_sec, 3600)
                m, s = divmod(rem, 60)
                print(
                    f"[MaaCraft] 多账号全部制造中，已退出云游戏并关闭外壳省时长，休眠 {h}:{m:02d}:{s:02d} "
                    f"（预计 {wake_at.strftime('%H:%M:%S')} 提前 {wake_lead}s 唤醒【{target_acc.name}】并收菜）"
                )
            else:
                sleep_sec = max(15, int(remaining_sec))
                wake_at = datetime.now() + timedelta(seconds=sleep_sec)
                h, rem = divmod(sleep_sec, 3600)
                m, s = divmod(rem, 60)
                print(
                    f"[MaaCraft] 【{target_acc.name}】短时等待 {h}:{m:02d}:{s:02d} "
                    f"（预计 {wake_at.strftime('%H:%M:%S')} 激活下一轮收菜）"
                )

            for _ in range(sleep_sec):
                if stop_check():
                    print("[Runner][MultiAccount] 休眠期间收到停止信号，退出轮换")
                    return 0
                time.sleep(1)
            continue

        # 需要切换账号时，先安全退出旧账号云游戏并关闭所有残留外壳，保证严格单开
        if open_account_id and open_account_id != target_acc.id:
            _safe_exit_cloud_and_close(tasker, args.env, open_account_id, open_account_name or open_account_id)
            open_account_id = None
            open_account_name = ""
        if open_account_id != target_acc.id:
            close_cloud_shell_windows(args.env, close_all_accounts=True)

        print(
            f"[Runner][MultiAccount] 切换至账号【{target_acc.name}】({target_acc.id}) "
            f"[模式={target_acc.plan_mode}, 等级={target_acc.profit_level}]"
        )
        args.account = target_acc.id

        if open_account_id != target_acc.id:
            try:
                connect_and_bind(tasker, max_attempts=2)
                open_account_id = target_acc.id
                open_account_name = target_acc.name
            except Exception as exc:
                st = schedule[target_acc.id]
                st["errors"] = int(st.get("errors", 0)) + 1
                close_cloud_shell_windows(args.env, account_id=target_acc.id)
                open_account_id = None
                open_account_name = ""
                backoff_sec = 60 if st["errors"] <= 2 else 600
                st["next_run_ts"] = time.time() + backoff_sec
                print(
                    f"[Runner][MultiAccount] ⚠️ 账号【{target_acc.name}】连接云游戏外壳失败: {exc}，"
                    f"将于 {backoff_sec // 60 if backoff_sec >= 60 else backoff_sec}{'分钟' if backoff_sec >= 60 else '秒'} 后重试，先处理其余账号"
                )
                continue

        use_profit_acc = target_acc.plan_mode == "profit"
        entry_task = "BlackSiteProfitCraftEntry" if use_profit_acc else "BlackSiteAutoCraftEntry"
        override = {
            entry_task: {
                "custom_action_param": {
                    "dry_run": False,
                    "loop": False,
                    "multi_account_rotation": True,
                    "use_profit_plan": use_profit_acc,
                    "refresh_profit": use_profit_acc,
                    "profit_level": target_acc.profit_level,
                    "profit_top_n": 5,
                    "profit_min_hourly": 0,
                    "keepalive_interval": int(args.keepalive),
                    "cycle_idx": int(cycle_counter),
                    "controller_mode": ctrl_mode,
                    "account_id": target_acc.id,
                    "account_name": target_acc.name,
                    "enter_task": "EnterBlackSiteEntry",
                    "runner_handles_shell_sleep": True,
                    "runner_handles_native_sleep": False,
                }
            }
        }
        if args.no_auto_exit:
            override[entry_task]["custom_action_param"]["auto_exit_cloud_on_wait"] = False

        orchestrator.last_sleep_request = None
        job = tasker.post_task(entry_task, override)
        job.wait().get()
        cycle_counter += 1

        if stop_check():
            return 0

        req = orchestrator.last_sleep_request or {}
        action = req.get("action")

        if action == "account_cycle_done":
            wait_sec = max(30, int(req.get("wait_sec", 60)))
            st = schedule[target_acc.id]
            st["errors"] = 0
            st["next_run_ts"] = time.time() + wait_sec
            h, rem = divmod(wait_sec, 3600)
            m, s = divmod(rem, 60)
            print(
                f"[Runner][MultiAccount] ✓ 【{target_acc.name}】本轮收菜完成，下次复检约 {h}:{m:02d}:{s:02d} 后"
            )
            # 若存在其他待处理账号，或达到省时长退出阈值，立即安全退出当前云游戏释放时长
            next_acc, next_rem = pick_next_rotation_account(
                enabled_accounts,
                schedule,
                now=time.time(),
                wake_lead=wake_lead,
            )
            need_switch = next_acc is not None and next_acc.id != target_acc.id
            need_sleep_exit = auto_exit_cloud and next_rem >= exit_min_wait
            if need_switch or need_sleep_exit:
                _safe_exit_cloud_and_close(tasker, args.env, target_acc.id, target_acc.name)
                open_account_id = None
                open_account_name = ""
            continue

        if action == "close_shell_and_stop":
            reason = str(req.get("reason") or "触发账号安全验证")
            close_cloud_shell_windows(args.env, account_id=target_acc.id)
            open_account_id = None
            open_account_name = ""
            schedule[target_acc.id]["blocked"] = True
            print(
                f"[Runner][MultiAccount] ⚠️ 账号【{target_acc.name}】触发安全验证（{reason}），已关闭其外壳并跳过，继续处理其余账号"
            )
            continue

        # 异常或外壳失联：关闭当前外壳，退避重试而不阻塞其他账号
        reason = str(req.get("reason") or f"任务结束(succeeded={job.succeeded})")
        close_cloud_shell_windows(args.env, account_id=target_acc.id)
        open_account_id = None
        open_account_name = ""
        st = schedule[target_acc.id]
        st["errors"] = int(st.get("errors", 0)) + 1
        backoff_sec = 30 if st["errors"] <= 2 else 600
        st["next_run_ts"] = time.time() + backoff_sec
        print(
            f"[Runner][MultiAccount] ⚠️ 账号【{target_acc.name}】本轮异常（{reason}），"
            f"{backoff_sec // 60 if backoff_sec >= 60 else backoff_sec}{'分钟' if backoff_sec >= 60 else '秒'} 后重试，先切换其余账号"
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
