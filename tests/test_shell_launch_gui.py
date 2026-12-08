from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QProcess

from gui.state import AppState


class ShellLaunchGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self) -> None:
        self.state = AppState()
        self.state._tick_timer.stop()
        self.state._preview_timer.stop()
        self.toasts = []
        self.state.toast_requested.connect(lambda *args: self.toasts.append(args))

    def tearDown(self) -> None:
        self.state.deleteLater()
        self.app.processEvents()

    def test_launch_does_not_report_success_before_window_is_ready(self) -> None:
        proc = Mock(spec=QProcess)
        proc.readAllStandardOutput.return_value = b""
        with patch("gui.state.QProcess", return_value=proc):
            self.state.launch_cloud_shell()
            self.state.launch_cloud_shell()
        proc.start.assert_called_once()
        self.assertFalse(any(t[0] == "success" for t in self.toasts))
        self.state._on_shell_launch_finished(0, QProcess.ExitStatus.NormalExit)
        self.assertEqual(self.toasts[-1][0], "success")
        self.assertIsNone(self.state._shell_launch_proc)

    def test_failed_launch_exposes_child_error(self) -> None:
        proc = Mock(spec=QProcess)
        proc.readAllStandardOutput.return_value = "启动失败: WebView2 未安装".encode("utf-8")
        self.state._shell_launch_proc = proc
        self.state._on_shell_launch_finished(1, QProcess.ExitStatus.NormalExit)
        self.assertEqual(self.toasts[-1][0], "error")
        self.assertIn("WebView2 未安装", self.toasts[-1][2])
        self.assertIsNone(self.state._shell_launch_proc)

    def test_failed_to_start_allows_retry(self) -> None:
        proc = Mock(spec=QProcess)
        proc.errorString.return_value = "Python executable missing"
        self.state._shell_launch_proc = proc
        self.state._on_shell_launch_error(QProcess.ProcessError.FailedToStart)
        self.assertEqual(self.toasts[-1][0], "error")
        self.assertIsNone(self.state._shell_launch_proc)


if __name__ == "__main__":
    unittest.main()
