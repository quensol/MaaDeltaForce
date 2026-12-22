from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication
from qfluentwidgets import Theme, setTheme, setThemeColor

from gui.main_window import MainWindow
from gui.state import GUI_SETTINGS_PATH
from gui.theme import ACCENT_COLOR


def _preload_theme() -> None:
    theme_mode = "dark"
    accent = ACCENT_COLOR
    if GUI_SETTINGS_PATH.is_file():
        try:
            data = json.loads(GUI_SETTINGS_PATH.read_text(encoding="utf-8"))
            theme_mode = str(data.get("theme", "dark"))
            accent = str(data.get("accent_color", ACCENT_COLOR))
        except Exception:
            pass
    if theme_mode == "light":
        setTheme(Theme.LIGHT)
    elif theme_mode == "auto":
        setTheme(Theme.AUTO)
    else:
        setTheme(Theme.DARK)
    setThemeColor(accent)


def main() -> int:
    parser = argparse.ArgumentParser(description="MaaDeltaForce Windows 11 Fluent Desktop GUI")
    parser.add_argument(
        "--screenshot-dir",
        default="",
        help="调试用：渲染全部主要页面并导出 PNG 截图后自动退出",
    )
    args = parser.parse_args()

    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName("MaaDeltaForce")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    _preload_theme()

    win = MainWindow()
    win.show()

    if args.screenshot_dir:
        out_dir = Path(args.screenshot_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        pages = [
            ("01_dashboard.png", win.dashboard_page),
            ("02_profit.png", win.profit_page),
            ("03_queue.png", win.queue_page),
            ("04_logs.png", win.log_page),
            ("05_settings.png", win.settings_page),
        ]
        idx = {"i": 0}

        def snap_next() -> None:
            i = idx["i"]
            if i >= len(pages):
                win._quit_app()
                return
            fname, page = pages[i]
            win.switchTo(page)
            app.processEvents()
            QTimer.singleShot(250, lambda fn=fname: _save_and_advance(fn))

        def _save_and_advance(fname: str) -> None:
            win.grab().save(str(out_dir / fname))
            idx["i"] += 1
            snap_next()

        QTimer.singleShot(400, snap_next)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
