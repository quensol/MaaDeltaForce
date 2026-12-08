from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from maa.custom_action import CustomAction
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent.actions import BlackSiteCraftOrchestrator
from maa_runner import StaticImageController


ROOT = Path(__file__).resolve().parents[1]


class NativeFeedbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # The native logger keeps its log handle open until process exit on Windows.
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.temp_dir = Path(cls.tmp.name)
        Toolkit.init_option(str(cls.temp_dir))
        Tasker.set_log_dir(str(cls.temp_dir))
        Tasker.set_save_draw(False)
        Tasker.set_save_on_error(False)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def make_tasker(self, frame_name: str = "confirmation.png"):
        # Synthetic frames exercise the real OCR and native callback contract.
        # They do not replace acceptance against the reported game screens.
        image_path = Path(__file__).parent / "fixtures" / frame_name
        controller = StaticImageController(image_path)
        controller.click = Mock(return_value=True)
        controller.touch_down = Mock(return_value=True)
        self.assertTrue(controller.post_connection().wait().succeeded)
        resource = Resource()
        base = Path(os.environ.get("MAADF_TEST_BASE_RESOURCE", str(ROOT / "resource")))
        self.assertTrue(resource.post_bundle(str(base)).wait().succeeded)
        if base.resolve() != (ROOT / "resource").resolve():
            self.assertTrue(resource.post_bundle(str(ROOT / "resource")).wait().succeeded)
        tasker = Tasker()
        self.assertTrue(tasker.bind(resource, controller))
        return tasker, resource, controller

    def test_summary_clicks_the_button_instead_of_the_title(self) -> None:
        tasker, resource, controller = self.make_tasker("session-summary.png")
        job = tasker.post_task("CloudDismissSessionSummary", {
            "CloudDismissSessionSummary": {"post_delay": 0, "timeout": 500}
        }).wait()
        self.assertTrue(job.succeeded)
        _, x, y, _ = controller.touch_down.call_args.args
        self.assertTrue(590 <= x <= 690 and 440 <= y <= 510, (x, y))

    def test_plain_confirmation_does_not_match_a_session_summary(self) -> None:
        tasker, resource, controller = self.make_tasker()
        job = tasker.post_task("CloudDismissSessionSummary", {
            "CloudDismissSessionSummary": {"timeout": 200, "rate_limit": 100}
        }).wait()
        self.assertFalse(job.succeeded)
        controller.click.assert_not_called()
        controller.touch_down.assert_not_called()

    def test_popup_click_uses_the_real_recognition_rectangle(self) -> None:
        tasker, resource, controller = self.make_tasker()
        orchestrator = BlackSiteCraftOrchestrator()

        class DismissAction(CustomAction):
            def run(self, context, argv):
                image = orchestrator._grab_image(context)
                return CustomAction.RunResult(success=orchestrator._dismiss_popup_confirm(context, image))

        resource.register_custom_action("TestDismiss", DismissAction())
        job = tasker.post_task("TestDismissEntry", {
            "TestDismissEntry": {"recognition": "DirectHit", "action": "Custom", "custom_action": "TestDismiss"},
            "BlackSiteDismissPopupConfirm": {"post_delay": 0},
        }).wait()
        self.assertTrue(job.succeeded)
        _, x, y, _ = controller.touch_down.call_args.args
        self.assertTrue(590 <= x <= 690 and 440 <= y <= 510, (x, y))

    def test_cycle_exception_fails_the_native_task(self) -> None:
        tasker, resource, controller = self.make_tasker()
        orchestrator = BlackSiteCraftOrchestrator()
        orchestrator._run_one_cycle = Mock(side_effect=RuntimeError("test capture failure"))
        resource.register_custom_action("TestFailure", orchestrator)
        job = tasker.post_task("TestFailureEntry", {
            "TestFailureEntry": {
                "recognition": "DirectHit", "action": "Custom", "custom_action": "TestFailure",
                "custom_action_param": {},
            }
        }).wait()
        self.assertFalse(job.succeeded)
        controller.click.assert_not_called()
        controller.touch_down.assert_not_called()


if __name__ == "__main__":
    unittest.main()
