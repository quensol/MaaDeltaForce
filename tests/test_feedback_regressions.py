from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent.actions import BlackSiteCraftOrchestrator


class FeedbackRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.action = BlackSiteCraftOrchestrator()
        self.context = Mock()
        self.context.tasker.stopping = False
        self.context.run_recognition.return_value = SimpleNamespace(hit=False)
        self.argv = SimpleNamespace(custom_action_param="{}")

    def test_cycle_exception_is_reported_as_failure(self) -> None:
        self.action._run_one_cycle = Mock(side_effect=RuntimeError("capture failed"))
        self.assertFalse(self.action.run(self.context, self.argv).success)

    def test_default_native_null_params_are_accepted(self) -> None:
        self.argv.custom_action_param = "null"
        self.action._run_one_cycle = Mock(return_value=([], set(), set()))
        self.assertTrue(self.action.run(self.context, self.argv).success)

    def test_invalid_dry_run_screen_is_not_successful(self) -> None:
        self.argv.custom_action_param = json.dumps({"dry_run": True})
        self.action._resolve_department_candidates = Mock(return_value=({}, True))
        self.action._grab_image = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(return_value=False)
        self.assertFalse(self.action.run(self.context, self.argv).success)

    def test_popup_action_receives_recognized_rectangle(self) -> None:
        box = (550, 420, 180, 45)
        self.context.run_recognition.side_effect = lambda node, image: SimpleNamespace(
            hit=node == "BlackSiteDismissPopupConfirm", box=box
        )
        self.context.run_action.return_value = SimpleNamespace(success=True)
        self.action._grab_image = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(side_effect=[False, True])
        self.action._is_outside_blacksite = Mock(return_value=False)
        with patch("agent.actions.time.sleep"):
            self.action._ensure_back_on_craft_page(self.context)
        self.context.run_action.assert_called_once_with("BlackSiteDismissPopupConfirm", box=box)

    def test_security_verification_stops_before_clicking_confirmation(self) -> None:
        self.context.run_recognition.return_value = SimpleNamespace(hit=True)
        with self.assertRaisesRegex(RuntimeError, "手动完成扫码验证"):
            self.action._dismiss_popup_confirm(self.context, object())
        self.context.run_action.assert_not_called()

    def test_summary_overlay_is_not_treated_as_an_exited_homepage(self) -> None:
        self.context.run_recognition.return_value = SimpleNamespace(hit=True)
        self.assertFalse(self.action._is_cloud_exited(self.context, object()))
        self.assertEqual(self.context.run_recognition.call_count, 1)

    def test_failed_native_click_is_not_silently_ignored(self) -> None:
        self.context.run_action.return_value = SimpleNamespace(success=False)
        with self.assertRaisesRegex(RuntimeError, "点击失败"):
            self.action._click(self.context, 640, 502)

    def test_failed_bench_caps_wait_even_when_other_benches_are_busy(self) -> None:
        self.argv.custom_action_param = json.dumps({"loop": True, "auto_exit_cloud_on_wait": False})
        self.action._run_one_cycle = Mock(return_value=([10539, 16188, 24943], set(), {"armor"}))
        waits = []

        def sleep(context, seconds, interval):
            waits.append(seconds)
            context.tasker.stopping = True

        self.action._sleep_with_keepalive = Mock(side_effect=sleep)
        with patch("agent.actions.load_user_config", return_value={"stash_full_retry_interval": 1800}):
            self.action.run(self.context, self.argv)
        self.assertEqual(waits, [1800])

    def test_full_bench_caps_wait_even_when_other_benches_are_busy(self) -> None:
        self.argv.custom_action_param = json.dumps({"loop": True, "auto_exit_cloud_on_wait": False})
        self.action._run_one_cycle = Mock(return_value=([28800], {"armor"}, set()))
        self.action._sleep_with_keepalive = Mock(
            side_effect=lambda *args: setattr(self.context.tasker, "stopping", True)
        )
        with patch("agent.actions.load_user_config", return_value={"stash_full_retry_interval": 1800}):
            self.action.run(self.context, self.argv)
        self.assertEqual(self.action._sleep_with_keepalive.call_args.args[1], 1800)

    def test_navigation_failure_schedules_short_retry(self) -> None:
        statuses = {
            "tech": (16188, "timer"), "work": (10539, "timer"),
            "medical": (24943, "timer"), "armor": (-2, "free"),
        }
        candidates = {dep: [] for dep in statuses}
        candidates["armor"] = [(None, "精英防弹背心", "user_config")]
        self.action._resolve_department_candidates = Mock(return_value=(candidates, True))
        self.action._grab_image = Mock(return_value=object())
        self.action._ensure_back_on_craft_page = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(return_value=True)
        self.action._scan_all_departments = Mock(return_value=statuses)
        self.action._save_bench_state = Mock()
        self.action._clear_stash_alert_if_resolved = Mock()
        self.action._enter_department_list = Mock(return_value=False)
        with patch("agent.actions.load_user_config", return_value={}):
            remains, _, failed = self.action._run_one_cycle(self.context, {}, 0)
        self.assertIn("armor", failed)
        self.assertLessEqual(min(remains) + 30, 60)

    def test_failed_production_does_not_consume_queue(self) -> None:
        self.action._grab_image = Mock(return_value=object())
        self.action._read_action_button_and_hint = Mock(return_value=("生产", (1120, 633), ""))
        self.action._click = Mock()
        self.action._ensure_back_on_craft_page = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(return_value=True)
        self.action._scan_department_status = Mock(return_value=(-2, "free"))
        with patch("agent.actions.consume_queue_item") as consume:
            result = self.action._execute_selected_item_craft(
                self.context, "armor", "精英防弹背心", consume_config=True
            )
        self.assertFalse(result)
        consume.assert_not_called()

    def test_confirmed_production_consumes_queue(self) -> None:
        self.action._grab_image = Mock(return_value=object())
        self.action._read_action_button_and_hint = Mock(return_value=("生产", (1120, 633), ""))
        self.action._click = Mock()
        self.action._ensure_back_on_craft_page = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(return_value=True)
        self.action._scan_department_status = Mock(return_value=(28796, "timer"))
        with patch("agent.actions.consume_queue_item") as consume:
            result = self.action._execute_selected_item_craft(
                self.context, "armor", "精英防弹背心", consume_config=True
            )
        self.assertTrue(result)
        consume.assert_called_once_with("armor")

    def test_purchase_confirmation_is_dismissed_before_button_is_read(self) -> None:
        self.action._grab_image = Mock(return_value=object())
        self.action._read_action_button_and_hint = Mock(
            side_effect=[("一键补齐", (1120, 633), ""), ("生产", (1120, 633), "")]
        )
        popup_open = [False]
        dismissals = []

        def click(context, x, y, post_delay_ms=250):
            if (x, y) == (640, 502):
                popup_open[0] = True

        def recognize(node, image, **kwargs):
            if node == "BlackSiteBuyModalTitle":
                return SimpleNamespace(hit=not popup_open[0])
            if node == "BlackSiteScanPrice":
                return SimpleNamespace(hit=True, best_result=SimpleNamespace(text="49,169", box=None))
            if node == "BlackSiteDismissPopupConfirm":
                return SimpleNamespace(hit=popup_open[0], box=(550, 420, 180, 45))
            return SimpleNamespace(hit=False)

        def run_action(node, **kwargs):
            if node == "BlackSiteDismissPopupConfirm":
                dismissals.append(kwargs.get("box"))
                popup_open[0] = False
            return SimpleNamespace(success=True)

        self.action._click = Mock(side_effect=click)
        self.action._ensure_back_on_craft_page = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(return_value=True)
        self.action._scan_department_status = Mock(return_value=(28796, "timer"))
        self.context.run_recognition.side_effect = recognize
        self.context.run_action.side_effect = run_action
        with patch("agent.actions.time.sleep"):
            self.action._execute_selected_item_craft(
                self.context, "work", "4.6x30mm AP SX", consume_config=False
            )
        self.assertEqual(dismissals, [(550, 420, 180, 45)])


if __name__ == "__main__":
    unittest.main()
