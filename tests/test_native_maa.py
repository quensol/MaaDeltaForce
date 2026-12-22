from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from PIL import Image, ImageDraw, ImageFont
from maa.custom_action import CustomAction
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent.actions import BlackSiteCraftOrchestrator
from maa_runner import StaticImageController


ROOT = Path(__file__).resolve().parents[1]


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


def _make_synthetic_frame(path: Path, lines: list[tuple[int, int, str, int]]) -> Path:
    im = Image.new("RGB", (1280, 720), color=(24, 28, 34))
    draw = ImageDraw.Draw(im)
    for x, y, text, sz in lines:
        draw.text((x, y), text, fill=(240, 244, 248), font=_load_cjk_font(sz))
    im.save(str(path), format="PNG")
    return path


class NativeMaaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.temp_dir = Path(cls.tmp.name)
        Toolkit.init_option(str(cls.temp_dir))
        Tasker.set_log_dir(str(cls.temp_dir))
        Tasker.set_save_draw(False)
        Tasker.set_save_on_error(False)

        cls.confirm_img = _make_synthetic_frame(
            cls.temp_dir / "confirm.png",
            [(520, 360, "购买失败，价格已变动", 26), (610, 455, "确定", 28)],
        )
        cls.security_img = _make_synthetic_frame(
            cls.temp_dir / "security.png",
            [(460, 360, "G.T.I. SECURITY", 36), (430, 430, "安全验证", 28)],
        )
        cls.observation_img = _make_synthetic_frame(
            cls.temp_dir / "observation.png",
            [(340, 240, "检测到当前设备存在安全风险，已进入观察期", 26), (610, 460, "确定", 28)],
        )
        cls.anticheat_img = _make_synthetic_frame(
            cls.temp_dir / "anticheat.png",
            [
                (335, 184, "安装反作弊预启动模式", 24),
                (416, 285, "后续将启用腾讯游戏反作弊预启动模式", 18),
                (517, 458, "取消", 22),
                (730, 458, "安装", 22),
            ],
        )
        cls.ready_craft_img = _make_synthetic_frame(
            cls.temp_dir / "ready_craft.png",
            [(130, 165, "技术中心", 26)],
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def make_tasker(self, image_path: Path):
        controller = StaticImageController(image_path)
        controller.set_screenshot_target_short_side(720)
        controller.click = Mock(return_value=True)
        controller.touch_down = Mock(return_value=True)
        self.assertTrue(controller.post_connection().wait().succeeded)
        resource = Resource()
        self.assertTrue(resource.post_bundle(str(ROOT / "resource")).wait().succeeded)
        tasker = Tasker()
        self.assertTrue(tasker.bind(resource, controller))
        return tasker, resource, controller

    def test_popup_confirm_clicks_recognized_rectangle(self) -> None:
        tasker, resource, controller = self.make_tasker(self.confirm_img)
        orchestrator = BlackSiteCraftOrchestrator()

        class DismissAction(CustomAction):
            def run(self, context, argv):
                image = orchestrator._grab_image(context)
                return CustomAction.RunResult(success=orchestrator._dismiss_popup_confirm(context, image))

        resource.register_custom_action("TestDismiss", DismissAction())
        job = tasker.post_task(
            "TestDismissEntry",
            {
                "TestDismissEntry": {"recognition": "DirectHit", "action": "Custom", "custom_action": "TestDismiss"},
                "BlackSiteDismissPopupConfirm": {"post_delay": 0},
            },
        ).wait()
        self.assertTrue(job.succeeded)
        _, x, y, _ = controller.touch_down.call_args.args
        self.assertTrue(580 <= x <= 700 and 435 <= y <= 515, (x, y))

    def test_security_verify_node_detects_gti_security(self) -> None:
        tasker, resource, _ = self.make_tasker(self.security_img)
        orchestrator = BlackSiteCraftOrchestrator()
        seen: list[str | None] = []

        class ProbeSec(CustomAction):
            def run(self, context, argv):
                image = orchestrator._grab_image(context)
                seen.append(orchestrator._check_security_verify(context, image))
                return CustomAction.RunResult(success=bool(seen[-1]))

        resource.register_custom_action("ProbeSec", ProbeSec())
        job = tasker.post_task(
            "ProbeSecEntry",
            {"ProbeSecEntry": {"recognition": "DirectHit", "action": "Custom", "custom_action": "ProbeSec"}},
        ).wait()
        self.assertTrue(job.succeeded, f"Security verify missed: {seen}")

    def test_observation_notice_clicks_confirm_and_ignores_plain_confirm(self) -> None:
        tasker_obs, _, ctrl_obs = self.make_tasker(self.observation_img)
        job_obs = tasker_obs.post_task(
            "PopupDismissObservationNotice",
            {"PopupDismissObservationNotice": {"post_delay": 0, "timeout": 500}},
        ).wait()
        self.assertTrue(job_obs.succeeded)
        _, x, y, _ = ctrl_obs.touch_down.call_args.args
        self.assertTrue(580 <= x <= 700 and 440 <= y <= 520, (x, y))

        tasker_plain, _, ctrl_plain = self.make_tasker(self.confirm_img)
        job_plain = tasker_plain.post_task(
            "PopupDismissObservationNotice",
            {"PopupDismissObservationNotice": {"timeout": 200, "rate_limit": 100}},
        ).wait()
        self.assertFalse(job_plain.succeeded)
        ctrl_plain.touch_down.assert_not_called()

    def test_cycle_exception_fails_native_task(self) -> None:
        tasker, resource, controller = self.make_tasker(self.confirm_img)
        orchestrator = BlackSiteCraftOrchestrator()
        orchestrator._run_one_cycle = Mock(side_effect=RuntimeError("boom"))
        resource.register_custom_action("TestFail", orchestrator)
        job = tasker.post_task(
            "TestFailEntry",
            {
                "TestFailEntry": {
                    "recognition": "DirectHit",
                    "action": "Custom",
                    "custom_action": "TestFail",
                    "custom_action_param": {},
                }
            },
        ).wait()
        self.assertFalse(job.succeeded)
        controller.touch_down.assert_not_called()

    def test_cloud_exit_summary_modal_clicks_close_even_when_left_aligned(self) -> None:
        summary_img = _make_synthetic_frame(
            self.temp_dir / "cloud_exit_summary_left.png",
            [
                (40, 12, "端游版 · 2026-12-08 周二", 24),
                (535, 6, "×", 34),
                (195, 100, "完成游戏", 36),
                (190, 160, "本次体验2min", 26),
                (30, 285, "意犹未尽？再开一把", 24),
            ],
        )
        tasker, _resource, controller = self.make_tasker(summary_img)
        detail = tasker.post_task(
            "CloudDismissExitSummaryClickClose",
            {"CloudDismissExitSummaryClickClose": {"post_delay": 0}},
        ).wait().get()
        self.assertIsNotNone(detail)
        self.assertTrue(detail.nodes and detail.nodes[0].recognition.hit)
        controller.touch_down.assert_called_once()
        _contact, x, y, _pressure = controller.touch_down.call_args.args
        self.assertTrue(515 <= x <= 575 and 0 <= y <= 55, (x, y))

    def test_anti_cheat_notice_clicks_cancel_and_unblocks_entry(self) -> None:
        tasker_ac, _, ctrl_ac = self.make_tasker(self.anticheat_img)
        job_ac = tasker_ac.post_task(
            "PopupDismissAntiCheatNotice",
            {"PopupDismissAntiCheatNotice": {"post_delay": 0, "timeout": 500}},
        ).wait()
        self.assertTrue(job_ac.succeeded)
        _, x, y, _ = ctrl_ac.touch_down.call_args.args
        self.assertTrue(480 <= x <= 580 and 430 <= y <= 500, (x, y))

        plain_cancel = _make_synthetic_frame(
            self.temp_dir / "plain_cancel.png",
            [(420, 260, "确认购买当前物品", 24), (517, 458, "取消", 22), (730, 458, "确定", 22)],
        )
        tasker_plain, _, ctrl_plain = self.make_tasker(plain_cancel)
        job_plain = tasker_plain.post_task(
            "PopupDismissAntiCheatNotice",
            {"PopupDismissAntiCheatNotice": {"timeout": 200, "rate_limit": 100}},
        ).wait()
        self.assertFalse(job_plain.succeeded)
        ctrl_plain.touch_down.assert_not_called()

        # 模拟 EnterBlackSiteEntry / CloudStartEntry / NativeEnterBlackSiteEntry 在点击「取消」后恢复到可用界面
        ready_ctrl_tmp = StaticImageController(self.ready_craft_img)
        ready_bgr = ready_ctrl_tmp._img.copy()
        for entry in ("EnterBlackSiteEntry", "CloudStartEntry", "NativeEnterBlackSiteEntry"):
            tasker_entry, _, ctrl_entry = self.make_tasker(self.anticheat_img)
            clicks: list[tuple[int, int]] = []

            def _swap_on_click(_contact: int, cx: int, cy: int, _pressure: int, _ctrl=ctrl_entry, _clicks=clicks) -> bool:
                _clicks.append((cx, cy))
                _ctrl._img = ready_bgr.copy()
                return True

            ctrl_entry.touch_down = Mock(side_effect=_swap_on_click)
            job_entry = tasker_entry.post_task(
                entry,
                {"PopupDismissAntiCheatNotice": {"post_delay": 0}, entry: {"timeout": 5000}},
            ).wait()
            self.assertTrue(job_entry.succeeded, f"{entry} failed to recover after anti-cheat modal")
            self.assertEqual(len(clicks), 1)
            self.assertTrue(480 <= clicks[0][0] <= 580 and 430 <= clicks[0][1] <= 500, clicks)

    def test_cloud_game_exited_modal_clicks_confirm_not_feedback(self) -> None:
        exited_img = _make_synthetic_frame(
            self.temp_dir / "cloud_game_exited.png",
            [
                (535, 315, "游戏已退出(3-20003-22005)", 22),
                (535, 372, "确定", 24),
                (700, 372, "反馈", 24),
                (580, 560, "游戏加载中...", 24),
            ],
        )
        tasker, _resource, controller = self.make_tasker(exited_img)
        detail = tasker.post_task(
            "CloudStartDismissGameExited",
            {"CloudStartDismissGameExited": {"post_delay": 0}},
        ).wait().get()
        self.assertIsNotNone(detail)
        self.assertTrue(detail.nodes and detail.nodes[0].recognition.hit)
        controller.touch_down.assert_called_once()
        _contact, x, y, _pressure = controller.touch_down.call_args.args
        self.assertTrue(510 <= x <= 600 and 355 <= y <= 415, (x, y))


if __name__ == "__main__":
    unittest.main()
