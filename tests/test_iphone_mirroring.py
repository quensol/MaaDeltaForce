from __future__ import annotations

import unittest
from types import SimpleNamespace

from agent.iphone_mirroring import find_mirror_window
from agent.iphone_workshop import parse_status


def _window(hwnd: int, title: str, owner: str = "com.apple.ScreenContinuity") -> SimpleNamespace:
    return SimpleNamespace(hwnd=hwnd, class_name=owner, window_name=title)


class MirrorWindowTests(unittest.TestCase):
    def test_selects_only_the_main_window_of_the_mirroring_app(self) -> None:
        for title in ("iPhone镜像", "iPhone 镜像", "iPhone Mirroring"):
            with self.subTest(title=title):
                windows = [
                    _window(11, title, "com.apple.Safari"),
                    _window(12, "Welcome to iPhone Mirroring"),
                    _window(13, title),
                    _window(14, "欢迎使用 iPhone 镜像"),
                ]
                self.assertEqual(find_mirror_window(windows), 13)

    def test_missing_main_window_raises(self) -> None:
        for windows in (
            [],
            [_window(11, "iPhone镜像", "com.apple.ScreenContinuity.helper")],
            [_window(12, "Welcome to iPhone Mirroring"), _window(13, "")],
        ):
            with self.subTest(windows=windows), self.assertRaises(RuntimeError):
                find_mirror_window(windows)

    def test_multiple_main_windows_raise(self) -> None:
        with self.assertRaises(RuntimeError):
            find_mirror_window([_window(11, "iPhone镜像"), _window(12, "iPhone Mirroring")])


class MirrorStatusTests(unittest.TestCase):
    def test_timer_returns_seconds_including_zero(self) -> None:
        for timer, seconds in (
            ("0:00:00", 0),
            ("1:02:03", 3723),
            ("12:34:56", 45296),
            ("09：59：59", 35999),
        ):
            with self.subTest(timer=timer):
                self.assertEqual(parse_status(["制造中", timer]), seconds)

    def test_explicit_idle_and_completed_labels(self) -> None:
        for label, status in (("空闲中", -2), ("待领取", -1), ("已完成", -1)):
            with self.subTest(label=label):
                self.assertEqual(parse_status([label]), status)

    def test_missing_or_misleading_text_stays_unknown(self) -> None:
        for texts in ([], [""], ["制造中"], ["未完成"], ["暂无待领取物品"], ["已完成任务 0/3"]):
            with self.subTest(texts=texts):
                self.assertIsNone(parse_status(texts))

    def test_invalid_timers_stay_unknown(self) -> None:
        for timer in ("1:60:00", "00：00：60", "1:2:03", "01:02:3", "120:00:00", "01:02:345"):
            with self.subTest(timer=timer):
                self.assertIsNone(parse_status([timer]))

    def test_conflicting_signals_stay_unknown_in_either_order(self) -> None:
        for first, second in (
            ("空闲中", "待领取"),
            ("空闲中", "1:02:03"),
            ("已完成", "00:00:00"),
            ("1:02:03", "1:02:04"),
        ):
            with self.subTest(first=first, second=second):
                self.assertIsNone(parse_status([first, second]))
                self.assertIsNone(parse_status([second, first]))


if __name__ == "__main__":
    unittest.main()
