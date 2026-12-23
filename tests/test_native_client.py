from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent.actions import BlackSiteCraftOrchestrator, SecurityVerifyRequiredError
from agent.native_client import (
    NativeWindowInfo,
    backup_and_switch_display_to_windowed,
    check_uipi_mismatch,
    has_native_display_backup,
    inspect_native_display_config,
    is_frame_mostly_black,
    keep_window_topmost_no_activate,
    normalize_input_mode,
    normalize_screencap_mode,
    resolve_maa_input_methods,
    resolve_maa_screencap_candidates,
    restore_native_display_config,
    set_window_click_through,
    set_window_exclude_from_capture,
    wait_for_game_exit_and_restore_display,
)
from gui.log_formatter import format_log_entry
from maa_runner import StaticImageController


ROOT = Path(__file__).resolve().parents[1]
HAS_QT_GUI = bool(importlib.util.find_spec("PySide6") and importlib.util.find_spec("qfluentwidgets"))


def _load_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts" / "msyh.ttc",
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts" / "simhei.ttf",
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts" / "msyhbd.ttc",
    ]
    for p in candidates:
        if p.is_file():
            try:
                return ImageFont.truetype(str(p), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _make_frame(path: Path, lines: list[tuple[int, int, str, int]]) -> Path:
    im = Image.new("RGB", (1280, 720), color=(24, 28, 34))
    draw = ImageDraw.Draw(im)
    for x, y, text, sz in lines:
        draw.text((x, y), text, fill=(240, 244, 248), font=_load_cjk_font(sz))
    im.save(str(path), format="PNG")
    return path


def _sample_win(
    *,
    width: int = 1920,
    height: int = 1080,
    is_minimized: bool = False,
    is_elevated: bool | None = True,
) -> NativeWindowInfo:
    return NativeWindowInfo(
        hwnd=123456,
        class_name="UnrealWindow",
        title="三角洲行动  ",
        pid=9999,
        exe_path=r"D:\Games\DeltaForce\DeltaForceClient-Win64-Shipping.exe",
        exe_name="deltaforceclient-win64-shipping.exe",
        client_width=width,
        client_height=height,
        is_minimized=is_minimized,
        is_visible=True,
        is_foreground=True,
        is_elevated=is_elevated,
    )


class NativeClientHelperTests(unittest.TestCase):
    def test_aspect_ratio_and_16_9_detection(self) -> None:
        for w, h in ((1280, 720), (1366, 768), (1920, 1080), (2560, 1440), (3840, 2160)):
            win = _sample_win(width=w, height=h)
            self.assertTrue(win.is_16_9, f"{w}x{h} should be treated as 16:9")
            self.assertEqual(win.resolution_text, f"{w}x{h}")

        for w, h in ((1920, 1200), (2560, 1600), (3440, 1440)):
            win = _sample_win(width=w, height=h)
            self.assertFalse(win.is_16_9, f"{w}x{h} should NOT be treated as 16:9")

        minimized = _sample_win(width=0, height=0, is_minimized=True)
        self.assertIsNone(minimized.is_16_9)
        self.assertEqual(minimized.resolution_text, "已最小化")

    def test_uipi_mismatch_detection(self) -> None:
        elevated_win = _sample_win(is_elevated=True)
        normal_win = _sample_win(is_elevated=False)

        with patch("agent.native_client.is_process_admin", return_value=False):
            bad, msg = check_uipi_mismatch(elevated_win)
            self.assertTrue(bad)
            self.assertIn("UIPI", msg)
            bad_norm, _ = check_uipi_mismatch(normal_win)
            self.assertFalse(bad_norm)

        with patch("agent.native_client.is_process_admin", return_value=True):
            bad_admin, _ = check_uipi_mismatch(elevated_win)
            self.assertFalse(bad_admin)

    def test_backend_resolution_and_black_frame_detector(self) -> None:
        self.assertEqual(normalize_screencap_mode("INVALID"), "auto")
        self.assertEqual(normalize_input_mode("INVALID"), "seize")

        auto_cands = resolve_maa_screencap_candidates("auto")
        self.assertEqual([k for k, _ in auto_cands], ["framepool", "dxgi", "gdi"])
        dxgi_cands = resolve_maa_screencap_candidates("dxgi")
        self.assertEqual([k for k, _ in dxgi_cands], ["dxgi"])

        m_seize, k_seize = resolve_maa_input_methods("seize")
        self.assertEqual(m_seize, k_seize)
        m_send, k_send = resolve_maa_input_methods("send_message_cursor")
        self.assertNotEqual(m_send, k_send)

        self.assertTrue(is_frame_mostly_black(None))
        self.assertTrue(is_frame_mostly_black(np.zeros((720, 1280, 3), dtype=np.uint8)))
        self.assertFalse(is_frame_mostly_black(np.full((720, 1280, 3), 42, dtype=np.uint8)))

    def test_native_log_formatter_messages(self) -> None:
        err_native = format_log_entry(
            "RuntimeError: 未找到目标窗口 (class_regex='^UnrealWindow$', window_regex='三角洲行动')"
        )
        self.assertEqual(err_native.level, "error")
        self.assertIn("本地客户端", err_native.user_text or "")
        self.assertNotIn("云游戏外壳", err_native.user_text or "")

        sleep_native = format_log_entry(
            "[MaaCraft] 已关闭本地游戏省功耗，休眠 3:20:00（预计 21:30:00 提前 180s 自动启动本地客户端并收菜）"
        )
        self.assertEqual(sleep_native.level, "success")
        self.assertIn("本地游戏", sleep_native.user_text or "")
        self.assertIn("21:30:00", sleep_native.user_text or "")

        uipi_entry = format_log_entry(
            "[Runner][PROD] Windows UIPI 会拦截点击与按键。请点击「以管理员身份重启」"
        )
        self.assertEqual(uipi_entry.level, "error")

        crash_entry = format_log_entry("═══ 任务结束 [单次联机收菜与制造] (exit=-1073741819) ═══")
        self.assertEqual(crash_entry.level, "error")
        self.assertIn("0xC0000005", crash_entry.user_text or "")
        self.assertIn("DXGI", crash_entry.user_text or "")

    def test_create_native_controller_falls_back_to_dxgi_when_framepool_probe_crashes(self) -> None:
        from maa_runner import create_native_controller

        fake_frame = np.full((720, 1280, 3), 64, dtype=np.uint8)
        created_methods: list[int] = []

        class _FakeJob:
            def __init__(self, succeeded=True, val=None):
                self.succeeded = succeeded
                self._val = val

            def wait(self):
                return self

            def get(self):
                return self._val

        class _FakeWin32Ctrl:
            def __init__(self, *, hWnd, screencap_method, mouse_method, keyboard_method):
                created_methods.append(screencap_method)

            def set_screenshot_target_short_side(self, _side):
                pass

            def post_connection(self):
                return _FakeJob(succeeded=True)

            def post_screencap(self):
                return _FakeJob(succeeded=True, val=fake_frame)

        win = _sample_win(width=1280, height=720, is_elevated=False)
        with patch("maa_runner.check_uipi_mismatch", return_value=(False, "")), patch(
            "maa_runner.is_process_admin", return_value=True
        ), patch("maa_runner.ensure_window_ready_for_interaction", return_value=True), patch(
            "maa_runner.inspect_window", return_value=win
        ), patch(
            "maa_runner._probe_native_screencap_isolated",
            return_value=(False, "底层截图组件访问冲突 (0xC0000005)"),
        ), patch("maa_runner.Win32Controller", _FakeWin32Ctrl):
            _ctrl, chosen_name, _w = create_native_controller(
                win,
                screencap_mode="auto",
                input_mode="seize",
                dry_run=False,
                focus_before_action=False,
            )

        self.assertEqual(chosen_name, "dxgi")
        self.assertEqual(len(created_methods), 1)

    def test_display_config_guard_backup_patch_preserve_dups_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "WindowsClient"
            bak_dir = root / "backup"
            cfg_dir.mkdir(parents=True)

            hd_orig = (
                "[/Script/GPGlobalDefines.ClientSensitivitySettingHD]\r\n"
                "ZoomDataHD=(ZoomRate=2.000000)\r\n"
                "ZoomDataHD=(ZoomRate=3.000000)\r\n"
                "\r\n"
                "[/Script/GPGlobalDefines.ClientVideoSettingHD]\r\n"
                "RealViewportResolution=(X=1920,Y=1080)\r\n"
                "DisplayMode=0\r\n"
                "VSync=True\r\n"
            )
            gus_orig = (
                "[/Script/Engine.GameUserSettings]\r\n"
                "PreferredFullscreenMode=0\r\n"
                "ResolutionSizeX=1920\r\n"
                "ResolutionSizeY=1080\r\n"
            )
            hd_path = cfg_dir / "UserSystemSettingHD.ini"
            gus_path = cfg_dir / "GameUserSettings.ini"
            hd_path.write_bytes(hd_orig.encode("utf-8"))
            gus_path.write_bytes(gus_orig.encode("utf-8"))

            # 1. 显示器 1920x1080 时，1920x1080 全屏不算低分辨率全屏 -> 不触发
            same_rep = inspect_native_display_config(
                config_dir=cfg_dir, monitor_size=(1920, 1080), backup_dir=bak_dir
            )
            self.assertFalse(same_rep.needs_windowed_fix)

            # 2. 显示器 3840x2160 时，1920x1080 全屏 -> 命中低分辨率全屏
            rep_4k = inspect_native_display_config(
                config_dir=cfg_dir, monitor_size=(3840, 2160), backup_dir=bak_dir
            )
            self.assertTrue(rep_4k.needs_windowed_fix)
            self.assertEqual(rep_4k.hd_display_mode, 0)
            self.assertEqual(rep_4k.ue_fullscreen_mode, 0)

            # 3. 备份并改为窗口化（游戏未运行）
            with patch("agent.native_client.find_native_game_window", return_value=None):
                changed, msg, after = backup_and_switch_display_to_windowed(
                    config_dir=cfg_dir, monitor_size=(3840, 2160), backup_dir=bak_dir
                )
            self.assertTrue(changed, msg)
            self.assertFalse(after.needs_windowed_fix)
            self.assertTrue(after.has_backup)
            self.assertEqual(after.hd_display_mode, 2)
            self.assertEqual(after.ue_fullscreen_mode, 2)

            # 确认重复键 ZoomDataHD 与 CRLF 完好保留，没有被破坏
            patched_hd = hd_path.read_bytes().decode("utf-8")
            self.assertIn("\r\n", patched_hd)
            self.assertEqual(patched_hd.count("ZoomDataHD="), 2)
            self.assertIn("DisplayMode=2\r\n", patched_hd)

            patched_gus = gus_path.read_bytes().decode("utf-8")
            self.assertIn("PreferredFullscreenMode=2\r\n", patched_gus)
            self.assertIn("FullscreenMode=2\r\n", patched_gus)

            # 4. 备份文件保持与原始配置逐字节一致
            self.assertEqual((bak_dir / "UserSystemSettingHD.ini").read_bytes(), hd_orig.encode("utf-8"))
            self.assertEqual((bak_dir / "GameUserSettings.ini").read_bytes(), gus_orig.encode("utf-8"))

            # 5. 一键恢复原配置，恢复后逐字节还原且备份标记清空
            with patch("agent.native_client.find_native_game_window", return_value=None):
                ok_rest, rest_msg = restore_native_display_config(backup_dir=bak_dir)
            self.assertTrue(ok_rest, rest_msg)
            self.assertEqual(hd_path.read_bytes(), hd_orig.encode("utf-8"))
            self.assertEqual(gus_path.read_bytes(), gus_orig.encode("utf-8"))
            rep_restored = inspect_native_display_config(
                config_dir=cfg_dir, monitor_size=(3840, 2160), backup_dir=bak_dir
            )
            self.assertFalse(rep_restored.has_backup)
            self.assertTrue(rep_restored.needs_windowed_fix)

    def test_wait_for_game_exit_and_restore_display_restores_after_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "WindowsClient"
            bak_dir = root / "backup"
            cfg_dir.mkdir(parents=True)
            hd_orig = "[/Script/GPGlobalDefines.ClientVideoSettingHD]\r\nRealViewportResolution=(X=1280,Y=720)\r\nDisplayMode=0\r\n"
            hd_path = cfg_dir / "UserSystemSettingHD.ini"
            hd_path.write_bytes(hd_orig.encode("utf-8"))

            with patch("agent.native_client.find_native_game_window", return_value=None):
                changed, _msg, _rep = backup_and_switch_display_to_windowed(
                    config_dir=cfg_dir, monitor_size=(3840, 2160), backup_dir=bak_dir
                )
            self.assertTrue(changed)
            self.assertTrue(has_native_display_backup(bak_dir))
            self.assertIn("DisplayMode=2", hd_path.read_text(encoding="utf-8"))

            # 模拟游戏先运行 1 次轮询后退出，守候函数应在游戏退出后自动还原原配置
            with patch(
                "agent.native_client.find_native_game_window",
                side_effect=[_sample_win(), None, None, None],
            ), patch("agent.native_client.time.sleep"):
                ok, rest_msg = wait_for_game_exit_and_restore_display(
                    pid=0, backup_dir=bak_dir, flush_delay_sec=0.0
                )
            self.assertTrue(ok, rest_msg)
            self.assertFalse(has_native_display_backup(bak_dir))
            self.assertEqual(hd_path.read_bytes(), hd_orig.encode("utf-8"))

    @unittest.skipUnless(HAS_QT_GUI, "需要 PySide6 与 qfluentwidgets 桌面 GUI 依赖")
    def test_gui_exit_and_startup_auto_restore_display_backup(self) -> None:
        from gui.state import AppState

        fake_state = SimpleNamespace(
            _exit_display_cleanup_done=False,
            _saw_game_running_with_backup=False,
            _append_session_log_file=Mock(),
            log_received=SimpleNamespace(emit=Mock()),
        )

        # 1. 手动关闭 GUI 且游戏已退出 -> 立即同步恢复
        with patch("gui.state.has_native_display_backup", return_value=True), patch(
            "gui.state.find_native_game_window", return_value=None
        ), patch("gui.state.restore_native_display_config", return_value=(True, "已恢复")) as rest_mock:
            AppState.cleanup_display_backup_on_exit(fake_state)
        rest_mock.assert_called_once_with(allow_while_running=False)

        # 2. 手动关闭 GUI 但游戏仍在运行 -> 启动 --wait-restore-native-display 守候进程
        fake_state._exit_display_cleanup_done = False
        with patch("gui.state.has_native_display_backup", return_value=True), patch(
            "gui.state.find_native_game_window", return_value=_sample_win()
        ), patch("gui.state.subprocess.Popen") as popen_mock:
            AppState.cleanup_display_backup_on_exit(fake_state)
        popen_mock.assert_called_once()
        cmd = popen_mock.call_args.args[0]
        self.assertIn("--wait-restore-native-display", cmd)
        self.assertIn("9999", cmd)

        # 3. 下次启动 GUI 时残留备份且游戏未运行 -> 启动阶段自动还原
        with patch("gui.state.has_native_display_backup", return_value=True), patch(
            "gui.state.find_native_game_window", return_value=None
        ), patch("gui.state.restore_native_display_config", return_value=(True, "已恢复")) as startup_rest:
            AppState._auto_restore_stale_display_backup_on_startup(fake_state)
        startup_rest.assert_called_once_with(allow_while_running=False)

    def test_find_launcher_window_supports_tray_hidden_wegame(self) -> None:
        from agent.native_client import find_launcher_window

        hidden_wegame = NativeWindowInfo(
            hwnd=3082636,
            class_name="CefTopWindow",
            title="WeGame",
            pid=22540,
            exe_path=r"D:\Program Files (x86)\WeGame\qbblinktrial\browser.exe",
            exe_name="browser.exe",
            client_width=1280,
            client_height=720,
            is_minimized=False,
            is_visible=False,
            is_foreground=False,
            is_elevated=True,
        )

        class _FakeUser32:
            def IsWindowVisible(self, _h):
                return 0

            def GetClassNameW(self, _h, buf, _n):
                buf.value = "CefTopWindow"
                return len("CefTopWindow")

        with patch("agent.native_client._enum_top_level_hwnds", return_value=[3082636]), patch(
            "agent.native_client.ctypes.windll.user32", _FakeUser32()
        ), patch("agent.native_client.inspect_window", return_value=hidden_wegame):
            self.assertIsNone(find_launcher_window(include_hidden_tray=False))
            found = find_launcher_window(include_hidden_tray=True)
            self.assertIsNotNone(found)
            self.assertEqual(found.hwnd, 3082636)


class NativeOrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.action = BlackSiteCraftOrchestrator()
        self.context = Mock()
        self.context.tasker.stopping = False
        self.context.run_recognition.return_value = SimpleNamespace(hit=False, box=None, best_result=None)

    def test_native_mode_uses_native_enter_task_and_focuses_window(self) -> None:
        self.action._resolve_department_candidates = Mock(return_value=({d: [] for d in ("tech", "work", "medical", "armor")}, True))
        self.action._grab_image = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(side_effect=[False, True, True])
        self.action._ensure_back_on_craft_page = Mock(return_value=object())
        self.action._scan_all_departments = Mock(
            return_value={
                "tech": (3600, "timer"),
                "work": (3600, "timer"),
                "medical": (3600, "timer"),
                "armor": (3600, "timer"),
            }
        )
        self.action._save_bench_state = Mock()
        self.action._clear_stash_alert_if_resolved = Mock()

        argv = SimpleNamespace(
            custom_action_param=json.dumps(
                {
                    "controller_mode": "native",
                    "native_hwnd": 4242,
                    "native_focus_before_action": True,
                    "dry_run": False,
                    "loop": False,
                }
            )
        )
        with patch("agent.actions.load_user_config", return_value={}), patch(
            "agent.actions.is_hwnd_alive", return_value=True
        ), patch("agent.actions.ensure_window_ready_for_interaction") as focus_mock:
            res = self.action.run(self.context, argv)

        self.assertTrue(res.success)
        focus_mock.assert_called_once_with(4242, bring_to_front=True)
        self.context.run_task.assert_called_once_with("NativeEnterBlackSiteEntry")

    def test_native_loop_sleep_handoffs_and_non_intrusive_wait(self) -> None:
        self.action._run_one_cycle = Mock(return_value=([3600], set(), set()))
        self.action._exit_native_game_for_wait = Mock(return_value=True)
        argv = SimpleNamespace(
            custom_action_param=json.dumps(
                {
                    "controller_mode": "native",
                    "loop": True,
                    "dry_run": False,
                    "runner_handles_native_sleep": True,
                    "auto_exit_native_on_wait": True,
                    "native_launch_path": r"D:\Games\DeltaForce\Launcher\delta_force_launcher.exe",
                    "cycle_idx": 2,
                }
            )
        )
        with patch("agent.actions.load_user_config", return_value={}):
            res = self.action.run(self.context, argv)
        self.assertTrue(res.success)
        self.assertIsNotNone(self.action.last_sleep_request)
        self.assertEqual(self.action.last_sleep_request["action"], "close_native_and_sleep")

        # 从 user_config 动态读取 auto_exit_native_on_wait / 阈值 / 提前唤醒，且支持从 live gui_settings 兜底读取启动器路径
        self.action.last_sleep_request = None
        self.action._run_one_cycle = Mock(return_value=([900], set(), set()))
        argv_live = SimpleNamespace(
            custom_action_param=json.dumps(
                {
                    "controller_mode": "native",
                    "loop": True,
                    "dry_run": False,
                    "runner_handles_native_sleep": True,
                    "native_launch_path": "",
                    "cycle_idx": 3,
                }
            )
        )
        with patch(
            "agent.actions.load_user_config",
            return_value={
                "auto_exit_native_on_wait": True,
                "native_exit_min_wait": 600,
                "native_wake_lead_seconds": 240,
            },
        ), patch.object(
            self.action, "_load_live_native_launch_path", return_value=r"E:\WeGame\launcher.exe"
        ), patch("agent.actions.find_launcher_window", return_value=None):
            res_live = self.action.run(self.context, argv_live)
        self.assertTrue(res_live.success)
        self.assertIsNotNone(self.action.last_sleep_request)
        self.assertEqual(self.action.last_sleep_request["action"], "close_native_and_sleep")
        self.assertEqual(self.action.last_sleep_request["wake_lead"], 240)
        self.assertEqual(self.action.last_sleep_request["sleep_sec"], 900 + 30 - 240)

        # 未配置启动器路径且无启动器窗口时，即使达到长等待阈值也不强制关游戏，且 keepalive=0 绝不调用 _hover 抢键鼠
        self.action.last_sleep_request = None
        self.action._hover = Mock()
        self.action._exit_native_game_for_wait = Mock(return_value=True)
        self.action._run_one_cycle = Mock(side_effect=[([3600], set(), set()), ([3600], set(), set())])
        argv_no_path = SimpleNamespace(
            custom_action_param=json.dumps(
                {
                    "controller_mode": "native",
                    "loop": True,
                    "dry_run": False,
                    "runner_handles_native_sleep": True,
                    "auto_exit_native_on_wait": True,
                    "native_launch_path": "",
                    "native_hwnd": 5555,
                    "native_minimize_on_wait": True,
                    "native_keepalive_interval": 0,
                }
            )
        )

        def stop_after_first_sleep(*_args, **_kwargs):
            self.context.tasker.stopping = True

        with patch("agent.actions.load_user_config", return_value={}), patch.object(
            self.action, "_load_live_native_launch_path", return_value=""
        ), patch("agent.actions.find_launcher_window", return_value=None), patch(
            "agent.actions.is_hwnd_alive", return_value=True
        ), patch("agent.actions.minimize_window", return_value=True) as min_mock, patch(
            "agent.actions.time.sleep", side_effect=stop_after_first_sleep
        ):
            res2 = self.action.run(self.context, argv_no_path)
        self.assertTrue(res2.success)
        self.assertIsNone(self.action.last_sleep_request)
        self.action._exit_native_game_for_wait.assert_not_called()
        min_mock.assert_called_once_with(5555)
        self.action._hover.assert_not_called()

        # 安全验证与运行异常交由 native runner 处理
        self.context.tasker.stopping = False
        self.action._run_one_cycle = Mock(side_effect=SecurityVerifyRequiredError("G.T.I. SECURITY"))
        with patch("agent.actions.load_user_config", return_value={}):
            res_sec = self.action.run(self.context, argv)
        self.assertFalse(res_sec.success)
        self.assertEqual(self.action.last_sleep_request["action"], "close_native_and_stop")

        self.action._run_one_cycle = Mock(side_effect=RuntimeError("screencap failed"))
        with patch("agent.actions.load_user_config", return_value={}):
            res_rebind = self.action.run(self.context, argv)
        self.assertTrue(res_rebind.success)
        self.assertEqual(self.action.last_sleep_request["action"], "rebind_native_and_retry")


class NativePipelineOcrTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.temp_dir = Path(cls.tmp.name)
        Toolkit.init_option(str(cls.temp_dir))
        Tasker.set_log_dir(str(cls.temp_dir))
        Tasker.set_save_draw(False)
        Tasker.set_save_on_error(False)

        cls.start_img = _make_frame(cls.temp_dir / "native_start.png", [(560, 585, "点击进入游戏", 32)])
        cls.exit_confirm_img = _make_frame(
            cls.temp_dir / "native_exit.png",
            [(545, 290, "确认退出游戏", 30), (610, 420, "确定", 30)],
        )
        cls.launcher_img = _make_frame(cls.temp_dir / "native_launcher.png", [(995, 610, "启动", 34)])

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def _make_tasker(self, image_path: Path):
        ctrl = StaticImageController(image_path)
        ctrl.set_screenshot_target_short_side(720)
        ctrl.touch_down = Mock(return_value=True)
        self.assertTrue(ctrl.post_connection().wait().succeeded)
        res = Resource()
        self.assertTrue(res.post_bundle(str(ROOT / "resource")).wait().succeeded)
        tasker = Tasker()
        self.assertTrue(tasker.bind(res, ctrl))
        return tasker, ctrl

    def test_native_start_screen_and_exit_and_launcher_nodes(self) -> None:
        t1, c1 = self._make_tasker(self.start_img)
        self.assertTrue(
            t1.post_task("NativeStartScreenClickEnter", {"NativeStartScreenClickEnter": {"post_delay": 0}}).wait().succeeded
        )
        c1.touch_down.assert_called_once()

        t2, c2 = self._make_tasker(self.exit_confirm_img)
        self.assertTrue(
            t2.post_task("NativeExitConfirmModal", {"NativeExitConfirmModal": {"post_delay": 0}}).wait().succeeded
        )
        _, x, y, _ = c2.touch_down.call_args.args
        self.assertTrue(570 <= x <= 700 and 390 <= y <= 480, (x, y))

        t3, c3 = self._make_tasker(self.launcher_img)
        self.assertTrue(
            t3.post_task("NativeLauncherClickStart", {"NativeLauncherClickStart": {"post_delay": 0}}).wait().succeeded
        )
        _, lx, ly, _ = c3.touch_down.call_args.args
        self.assertTrue(950 <= lx <= 1120 and 580 <= ly <= 670, (lx, ly))


class NativeOverlayHelperTests(unittest.TestCase):
    def test_win32_overlay_helpers_reject_zero_hwnd_and_apply_flags(self) -> None:
        self.assertFalse(set_window_exclude_from_capture(0, True))
        self.assertFalse(set_window_click_through(0, True))
        self.assertFalse(keep_window_topmost_no_activate(0))

        fake_user32 = Mock()
        fake_user32.IsWindow.return_value = 1
        fake_user32.SetWindowDisplayAffinity.return_value = 1
        fake_user32.GetWindowLongPtrW.return_value = 0x00080000  # WS_EX_LAYERED
        fake_user32.SetWindowLongPtrW.return_value = 0x00080000
        fake_user32.SetWindowPos.return_value = 1

        with patch("agent.native_client._get_win32_libs", return_value=(fake_user32, None, None, None, None)):
            self.assertTrue(set_window_exclude_from_capture(12345, True))
            self.assertEqual(fake_user32.SetWindowDisplayAffinity.call_args.args[1], 0x00000011)

            self.assertTrue(set_window_click_through(12345, True, no_activate=True))
            applied_style_on = fake_user32.SetWindowLongPtrW.call_args.args[2]
            self.assertTrue(bool(applied_style_on & 0x00000020))  # WS_EX_TRANSPARENT
            self.assertTrue(bool(applied_style_on & 0x08000000))  # WS_EX_NOACTIVATE

            fake_user32.GetWindowLongPtrW.return_value = applied_style_on
            self.assertTrue(set_window_click_through(12345, False, no_activate=True))
            applied_style_off = fake_user32.SetWindowLongPtrW.call_args.args[2]
            self.assertFalse(bool(applied_style_off & 0x00000020))

            self.assertTrue(keep_window_topmost_no_activate(12345))

    @unittest.skipUnless(HAS_QT_GUI, "需要 PySide6 与 qfluentwidgets 桌面 GUI 依赖")
    def test_overlay_position_clamping_and_bench_chip_formatting(self) -> None:
        from PySide6.QtCore import QRect
        from gui.native_overlay import _clamp_overlay_pos, _format_bench_chip
        from gui.state import BenchState

        screens = [QRect(0, 0, 1920, 1080), QRect(1920, 0, 1920, 1080)]
        # 主屏正常范围保持
        p1 = _clamp_overlay_pos(1200, 80, 404, 248, screens)
        self.assertEqual((p1.x(), p1.y()), (1200, 80))
        # 副屏合法坐标保持
        p2 = _clamp_overlay_pos(2200, 120, 404, 248, screens)
        self.assertEqual((p2.x(), p2.y()), (2200, 120))
        # 越界坐标自动回到主屏右上角
        p3 = _clamp_overlay_pos(9999, 9999, 404, 248, screens)
        self.assertEqual((p3.x(), p3.y()), (1920 - 1 - 404 - 24, 24))

        txt_c, *_ = _format_bench_chip("tech", BenchState(dep="tech", status="crafting", remaining_sec=3661))
        self.assertEqual(txt_c, "技 01:01:01")
        txt_f, *_ = _format_bench_chip("armor", BenchState(dep="armor", status="stash_full"))
        self.assertEqual(txt_f, "防 满仓")
        txt_i, *_ = _format_bench_chip("work", BenchState(dep="work", status="idle"))
        self.assertEqual(txt_i, "工 空闲")

    @unittest.skipUnless(HAS_QT_GUI, "需要 PySide6 与 qfluentwidgets 桌面 GUI 依赖")
    def test_overlay_visibility_and_position_persist_across_sessions(self) -> None:
        import shutil
        from PySide6.QtWidgets import QApplication
        import agent.craft_service as craft_service
        import gui.state as gui_state
        from gui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            tmp_ucfg = td_path / "user_config.yaml"
            tmp_gs = td_path / "gui_settings.json"
            shutil.copy2(ROOT / "user_config.yaml", tmp_ucfg)
            tmp_gs.write_text(
                json.dumps(
                    {
                        "controller": "native",
                        "onboarding_completed": True,
                        "auto_check_update": False,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with patch.object(gui_state, "USER_CONFIG_PATH", tmp_ucfg), patch.object(
                gui_state, "load_user_config", side_effect=lambda: craft_service.load_user_config(tmp_ucfg)
            ), patch.object(gui_state, "GUI_SETTINGS_PATH", tmp_gs), patch.object(
                gui_state, "has_native_display_backup", return_value=False
            ):
                # Session 1: 手动打开悬浮窗、拖动保存坐标、折叠为精简模式后退出
                win1 = MainWindow()
                ov1 = win1.native_overlay
                self.assertFalse(ov1.isVisible())

                self.assertTrue(ov1.toggle_manual_overlay())
                app.processEvents()
                self.assertTrue(ov1.isVisible())
                self.assertEqual(win1.dashboard_page.btn_native_overlay.text(), "隐藏悬浮窗")

                ov1.state.save_gui_settings({"native_overlay_pos": [180, 140]})
                ov1._apply_compact_mode(True, save=True)
                app.processEvents()
                win1._force_quit = True
                win1.close()
                ov1.close()

                saved = json.loads(tmp_gs.read_text(encoding="utf-8"))
                self.assertTrue(saved["native_overlay_visible"])
                self.assertEqual(saved["native_overlay_pos"], [180, 140])
                self.assertTrue(saved["native_overlay_compact"])

                # Session 2: 全新实例启动后自动恢复打开状态、坐标与折叠态
                win2 = MainWindow()
                ov2 = win2.native_overlay
                app.processEvents()
                self.assertTrue(ov2.isVisible())
                self.assertEqual((ov2.x(), ov2.y()), (180, 140))
                self.assertTrue(ov2._compact)
                self.assertEqual(win2.dashboard_page.btn_native_overlay.text(), "隐藏悬浮窗")
                self.assertEqual(win2.settings_page.btn_native_overlay_preview.text(), "隐藏悬浮窗")

                # Session 2 中关闭悬浮窗 -> Session 3 保持关闭但保留位置记忆
                ov2.hide_overlay(persist=True)
                app.processEvents()
                self.assertFalse(ov2.isVisible())
                self.assertEqual(win2.dashboard_page.btn_native_overlay.text(), "悬浮日志")
                win2._force_quit = True
                win2.close()
                ov2.close()

                win3 = MainWindow()
                ov3 = win3.native_overlay
                app.processEvents()
                self.assertFalse(ov3.isVisible())
                self.assertEqual((ov3.x(), ov3.y()), (180, 140))
                self.assertEqual(win3.dashboard_page.btn_native_overlay.text(), "悬浮日志")
                win3._force_quit = True
                win3.close()
                ov3.close()


if __name__ == "__main__":
    unittest.main()
