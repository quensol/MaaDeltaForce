from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from launch_cloud_shell import wait_for_shell_window


class ShellLaunchTests(unittest.TestCase):
    def test_waits_for_a_real_window(self) -> None:
        proc = Mock()
        proc.poll.return_value = None
        with patch("launch_cloud_shell.find_shell_window", side_effect=[None, 1234]), patch("launch_cloud_shell.time.sleep"):
            self.assertEqual(wait_for_shell_window(proc, "DeltaForce CloudShell"), 1234)

    def test_early_exit_is_not_a_successful_launch(self) -> None:
        proc = Mock()
        proc.poll.return_value = 0
        with patch("launch_cloud_shell.find_shell_window", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "窗口就绪前退出"):
                wait_for_shell_window(proc, "DeltaForce CloudShell")

    def test_missing_window_times_out(self) -> None:
        with patch("launch_cloud_shell.find_shell_window", return_value=None), patch(
            "launch_cloud_shell.time.monotonic", side_effect=[0, 26]
        ):
            with self.assertRaisesRegex(RuntimeError, "未找到窗口"):
                wait_for_shell_window(Mock(), "DeltaForce CloudShell")


if __name__ == "__main__":
    unittest.main()
