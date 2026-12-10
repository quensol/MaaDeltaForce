from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from maa.controller import MaaMacOSInputMethodEnum

import maa_runner
from agent import iphone_mirroring as mirror
from agent.iphone_craft import NeedsAttention
from agent.iphone_runner import exclusive_input, poll, run_iphone


def arguments(**options):
    defaults = dict(
        controller="iphone",
        iphone_preview=None,
        test_image="",
        profit=True,
        dry_run=True,
        no_auto_launch=False,
        loop=False,
        level="3",
        keepalive=180,
    )
    return SimpleNamespace(**{**defaults, **options})


def button(title="连接", enabled=True):
    return {"AXRole": "AXButton", "AXTitle": title, "AXEnabled": enabled}


class LocalRunnerTests(unittest.TestCase):
    @unittest.skipUnless(Path("/bin/zsh").exists(), "Requires zsh")
    def test_launcher_uses_read_only_by_default_and_rejects_mixed_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            launcher = root / "start_iphone.command"
            shutil.copy(Path(__file__).resolve().parents[1] / launcher.name, launcher)
            stub = root / ".venv" / "bin" / "python"
            stub.parent.mkdir(parents=True)
            stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
            stub.chmod(0o755)

            def launch(*args, choice=""):
                return subprocess.run(
                    ["/bin/zsh", str(launcher), *args], capture_output=True, text=True, input=choice
                )

            for request in (launch(choice="\n"), launch("--dry-run")):
                self.assertEqual(request.returncode, 0)
                self.assertIn("--dry-run", request.stdout.splitlines())
            self.assertNotEqual(launch("--dry-run", "--live").returncode, 0)
            live = launch(choice="2\n")
            self.assertEqual(live.returncode, 0)
            self.assertIn("--profit", live.stdout.splitlines())
            self.assertNotIn("--dry-run", live.stdout.splitlines())

    def test_only_explicit_live_profit_mode_reconnects(self):
        with patch.object(mirror, "create_mirror_controller") as create:
            for args, interactive, reconnect in (
                (arguments(), False, False),
                (arguments(profit=False, dry_run=False), False, False),
                (arguments(dry_run=False), True, True),
                (arguments(dry_run=False, no_auto_launch=True), True, False),
                (arguments(dry_run=False, profit=False, iphone_preview="work"), True, False),
            ):
                maa_runner.create_controller(args)
                create.assert_called_with(interactive=interactive, reconnect=reconnect)

    def test_dry_controller_uses_null_input_and_never_calls_ax_or_open(self):
        modules = {
            "ApplicationServices": Mock(),
            "Quartz": Mock(CGPreflightScreenCaptureAccess=lambda: True),
            "AppKit": Mock(NSApplicationLoad=lambda: True),
        }
        window = SimpleNamespace(hwnd=73, window_name="iPhone 镜像", class_name=mirror.MIRROR_BUNDLE_ID)
        with (
            patch.dict("sys.modules", modules),
            patch.object(mirror.sys, "platform", "darwin"),
            patch.object(mirror.Toolkit, "find_desktop_windows", return_value=[window]),
            patch.object(mirror, "MacOSController") as create,
            patch.object(mirror, "try_reconnect") as reconnect,
            patch.object(mirror, "_activate") as activate,
        ):
            controller = mirror.create_mirror_controller(interactive=False, reconnect=True)
            create.assert_called_once_with(73, input_method=MaaMacOSInputMethodEnum.Null)
            self.assertFalse(controller.allow_input)
            with self.assertRaises(NeedsAttention):
                mirror.MaaScreen(None, controller, Event()).tap(300, 500)
            reconnect.assert_not_called()
            activate.assert_not_called()
            modules["ApplicationServices"].AXIsProcessTrusted.assert_not_called()

    def test_reconnect_accepts_only_one_enabled_native_button(self):
        def match(*children):
            root = {"AXRole": "AXWindow", "AXChildren": children}
            return mirror._connect_button(root, dict.get)

        connect = button()
        self.assertIs(match({"AXRole": "AXGroup", "AXChildren": [connect]}), connect)
        self.assertIsNone(match(button("登录"), button("确认"), button(enabled=False)))
        self.assertIsNone(match(button(), button("重新连接")))
        self.assertIsNone(match({"AXRole": "AXSheet", "AXChildren": [connect]}))

    def test_reconnect_targets_only_mirroring_main_window_then_waits(self):
        connect = button("重新连接")
        app = {
            "AXWindows": [
                {"AXIdentifier": "settings", "AXRole": "AXWindow", "AXChildren": [button()]},
                {"AXIdentifier": "iphone-mirroring-main", "AXRole": "AXWindow", "AXChildren": [connect]},
            ]
        }
        ax = Mock()
        ax.AXUIElementCreateApplication.return_value = app
        ax.AXUIElementPerformAction.return_value = 0
        kit = Mock()
        kit.NSRunningApplication.runningApplicationsWithBundleIdentifier_.return_value = [Mock()]
        with (
            patch.dict("sys.modules", {"AppKit": kit, "ApplicationServices": ax}),
            patch.object(mirror, "_attribute", dict.get),
        ):
            with self.assertRaisesRegex(RuntimeError, "已请求重新连接"):
                mirror.try_reconnect()
        ax.AXUIElementPerformAction.assert_called_once_with(connect, "AXPress")

    def test_retry_backoff_resets_and_wakes_after_nearest_timer(self):
        run_once = Mock(
            side_effect=[
                RuntimeError("offline"),
                RuntimeError("offline"),
                {"tech": 7},
                RuntimeError("lost"),
                NeedsAttention("authentication"),
            ]
        )
        sleep = Mock()
        with self.assertRaises(NeedsAttention):
            poll(run_once, 180, sleep=sleep)
        self.assertEqual(sleep.call_args_list, [call(10), call(20), call(8), call(10)])

    def test_dry_loop_rebinds_after_disconnect_without_recovery_or_journal(self):
        connect = Mock(side_effect=[RuntimeError("lost mirror"), "new mirror", KeyboardInterrupt()])
        workshop = Mock()
        workshop.overview.return_value = {"tech": 60}
        args = arguments(loop=True, profit=False)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch("agent.iphone_runner.run_on_mirror", side_effect=lambda c, r, fn: fn(workshop)),
                patch(
                    "agent.iphone_runner.poll", side_effect=lambda fn, delay: poll(fn, delay, sleep=lambda _: None)
                ),
            ):
                self.assertEqual(run_iphone(args, root, connect), 130)
            self.assertEqual(list(root.iterdir()), [])
        self.assertEqual(workshop.mock_calls, [call.overview()])
        self.assertEqual(connect.call_count, 3)

    @unittest.skipUnless(os.name == "posix", "Requires POSIX advisory locks")
    def test_input_lock_released_after_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.lock"
            with exclusive_input(path):
                with self.assertRaises(NeedsAttention), exclusive_input(path):
                    self.fail("Accepted two writers")
            with exclusive_input(path):
                pass
