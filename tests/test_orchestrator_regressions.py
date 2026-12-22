from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent.actions import BlackSiteCraftOrchestrator, SecurityVerifyRequiredError


class OrchestratorRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.action = BlackSiteCraftOrchestrator()
        self.context = Mock()
        self.context.tasker.stopping = False
        self.context.run_recognition.return_value = SimpleNamespace(hit=False, box=None, best_result=None)
        self.argv = SimpleNamespace(custom_action_param="{}")

    def test_cycle_exception_returns_failure_instead_of_escaping(self) -> None:
        self.action._run_one_cycle = Mock(side_effect=RuntimeError("capture failed"))
        self.assertFalse(self.action.run(self.context, self.argv).success)

    def test_default_native_null_params_are_accepted(self) -> None:
        self.argv.custom_action_param = "null"
        self.action._run_one_cycle = Mock(return_value=([], set(), set()))
        self.assertTrue(self.action.run(self.context, self.argv).success)

    def test_invalid_dry_run_screen_fails(self) -> None:
        self.argv.custom_action_param = json.dumps({"dry_run": True})
        self.action._resolve_department_candidates = Mock(return_value=({}, True))
        self.action._grab_image = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(return_value=False)
        self.assertFalse(self.action.run(self.context, self.argv).success)

    def test_failed_click_raises(self) -> None:
        self.context.run_action.return_value = SimpleNamespace(success=False)
        with self.assertRaisesRegex(RuntimeError, "点击失败"):
            self.action._click(self.context, 640, 502)

    def test_popup_confirm_passes_recognized_box_and_checks_result(self) -> None:
        box = (550, 420, 180, 45)
        self.context.run_recognition.side_effect = lambda node, image: SimpleNamespace(
            hit=(node == "BlackSiteDismissPopupConfirm"),
            box=box,
            best_result=None,
        )
        self.context.run_action.return_value = SimpleNamespace(success=True)
        self.action._grab_image = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(side_effect=[False, True])
        self.action._is_outside_blacksite = Mock(return_value=False)
        with patch("agent.actions.time.sleep"):
            self.action._ensure_back_on_craft_page(self.context)
        self.context.run_action.assert_called_once_with("BlackSiteDismissPopupConfirm", box=box)

    def test_security_verify_aborts_before_clicking_popup_confirm(self) -> None:
        self.context.run_recognition.side_effect = lambda node, image: SimpleNamespace(
            hit=(node == "BlackSiteDetectSecurityVerify"),
            box=(400, 360, 200, 40),
            best_result=SimpleNamespace(text="G.T.I. SECURITY"),
        )
        with self.assertRaises(SecurityVerifyRequiredError):
            self.action._dismiss_popup_confirm(self.context, object())
        self.context.run_action.assert_not_called()

    def test_failed_production_does_not_consume_queue(self) -> None:
        self.action._grab_image = Mock(return_value=object())
        self.action._read_action_button_and_hint = Mock(return_value=("生产", (1120, 633), ""))
        self.action._click = Mock()
        self.action._ensure_back_on_craft_page = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(return_value=True)
        self.action._scan_department_status = Mock(return_value=(-2, "free='空闲中'"))
        with patch("agent.actions.consume_queue_item") as consume:
            ok = self.action._execute_selected_item_craft(
                self.context, "armor", "精英防弹背心", consume_config=True
            )
        self.assertFalse(ok)
        consume.assert_not_called()

    def test_confirmed_production_consumes_queue(self) -> None:
        self.action._grab_image = Mock(return_value=object())
        self.action._read_action_button_and_hint = Mock(return_value=("生产", (1120, 633), ""))
        self.action._click = Mock()
        self.action._ensure_back_on_craft_page = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(return_value=True)
        self.action._scan_department_status = Mock(return_value=(28796, "timer='07:59:56'"))
        with patch("agent.actions.consume_queue_item") as consume:
            ok = self.action._execute_selected_item_craft(
                self.context, "armor", "精英防弹背心", consume_config=True
            )
        self.assertTrue(ok)
        consume.assert_called_once_with("armor")

    def test_price_fluctuation_confirm_is_dismissed_and_retried(self) -> None:
        self.action._grab_image = Mock(return_value=object())
        self.action._read_action_button_and_hint = Mock(
            side_effect=[("一键补齐", (1120, 633), ""), ("一键补齐", (1120, 633), ""), ("生产", (1120, 633), "")]
        )
        popup_open = [False]
        dismissals = []

        def click(context, x, y, post_delay_ms=250):
            if (x, y) == (640, 502) and not dismissals:
                popup_open[0] = True

        def recognize(node, image, **kwargs):
            if node == "BlackSiteBuyModalTitle":
                return SimpleNamespace(hit=not popup_open[0], box=None, best_result=None)
            if node == "BlackSiteScanPrice":
                return SimpleNamespace(hit=True, box=None, best_result=SimpleNamespace(text="49,169", box=None))
            if node == "BlackSiteDismissPopupConfirm":
                return SimpleNamespace(hit=popup_open[0], box=(550, 420, 180, 45), best_result=None)
            return SimpleNamespace(hit=False, box=None, best_result=None)

        def run_action(node, **kwargs):
            if node == "BlackSiteDismissPopupConfirm":
                dismissals.append(kwargs.get("box"))
                popup_open[0] = False
            return SimpleNamespace(success=True)

        self.action._click = Mock(side_effect=click)
        self.action._ensure_back_on_craft_page = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(return_value=True)
        self.action._scan_department_status = Mock(return_value=(28796, "timer='07:59:56'"))
        self.context.run_recognition.side_effect = recognize
        self.context.run_action.side_effect = run_action

        with patch("agent.actions.time.sleep"):
            ok = self.action._execute_selected_item_craft(
                self.context, "work", "4.6x30mm AP SX", consume_config=False
            )
        self.assertTrue(ok)
        self.assertEqual(dismissals, [(550, 420, 180, 45)])

    def test_navigation_failure_schedules_bounded_short_retry(self) -> None:
        statuses = {
            "tech": (16188, "timer"),
            "work": (10539, "timer"),
            "medical": (24943, "timer"),
            "armor": (-2, "free"),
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
            remains1, _, failed1 = self.action._run_one_cycle(self.context, {}, 0)
            remains2, _, _ = self.action._run_one_cycle(self.context, {}, 1)
            remains3, _, _ = self.action._run_one_cycle(self.context, {}, 2)

        self.assertIn("armor", failed1)
        self.assertEqual(min(remains1), 30)
        self.assertEqual(min(remains2), 30)
        # 超过连续 2 次后不再 60 秒高频空转
        self.assertEqual(min(remains3), 10539)

    def test_anti_cheat_notice_dismissed_before_craft_and_on_return(self) -> None:
        box = (518, 459, 29, 16)
        self.context.run_recognition.side_effect = [
            SimpleNamespace(hit=False, box=None, best_result=None),  # BlackSiteDetectSecurityVerify
            SimpleNamespace(hit=True, box=box, best_result=None),  # PopupDismissAntiCheatNotice
            SimpleNamespace(hit=False, box=None, best_result=None),  # BlackSiteDetectSecurityVerify (after close)
            SimpleNamespace(hit=False, box=None, best_result=None),  # PopupDismissAntiCheatNotice (after close)
        ]
        self.context.run_action.return_value = SimpleNamespace(success=True)
        self.action._grab_image = Mock(return_value=object())
        # Even if craft page text were dimly visible behind modal, anti-cheat modal is dismissed first
        self.action._is_on_craft_page = Mock(return_value=True)
        with patch("agent.actions.time.sleep"):
            self.action._ensure_back_on_craft_page(self.context)
        self.context.run_action.assert_called_once_with("PopupDismissAntiCheatNotice", box=box)

    def test_anti_cheat_notice_dismissed_at_cycle_start_when_not_dry_run(self) -> None:
        box = (518, 459, 29, 16)
        statuses = {
            "tech": (3600, "timer"),
            "work": (3600, "timer"),
            "medical": (3600, "timer"),
            "armor": (3600, "timer"),
        }
        self.action._resolve_department_candidates = Mock(return_value=({d: [] for d in statuses}, True))
        self.action._grab_image = Mock(side_effect=[object(), object(), object()])
        anti_cheat_hits = [True]

        def recognize(node, image):
            if node == "PopupDismissAntiCheatNotice" and anti_cheat_hits:
                anti_cheat_hits.pop()
                return SimpleNamespace(hit=True, box=box, best_result=None)
            return SimpleNamespace(hit=False, box=None, best_result=None)

        self.context.run_recognition.side_effect = recognize
        self.context.run_action.return_value = SimpleNamespace(success=True)
        self.action._is_on_craft_page = Mock(return_value=True)
        self.action._scan_all_departments = Mock(return_value=statuses)
        self.action._save_bench_state = Mock()
        self.action._clear_stash_alert_if_resolved = Mock()

        with patch("agent.actions.load_user_config", return_value={}), patch("agent.actions.time.sleep"):
            self.action._run_one_cycle(self.context, {"dry_run": False}, 0)

        self.context.run_action.assert_called_once_with("PopupDismissAntiCheatNotice", box=box)
        self.assertEqual(self.action._grab_image.call_count, 3)

    def test_runner_managed_sleep_and_security_stop_handoffs(self) -> None:
        self.action._run_one_cycle = Mock(return_value=([3600], set(), set()))
        self.action._exit_cloud_game_for_wait = Mock(return_value=True)
        argv_loop = SimpleNamespace(
            custom_action_param=json.dumps(
                {
                    "loop": True,
                    "dry_run": False,
                    "runner_handles_shell_sleep": True,
                    "auto_exit_cloud_on_wait": True,
                    "cycle_idx": 1,
                }
            )
        )
        res = self.action.run(self.context, argv_loop)
        self.assertTrue(res.success)
        self.assertIsNotNone(self.action.last_sleep_request)
        self.assertEqual(self.action.last_sleep_request["action"], "close_shell_and_sleep")

        self.action._run_one_cycle = Mock(side_effect=SecurityVerifyRequiredError("G.T.I. SECURITY"))
        res_sec = self.action.run(self.context, argv_loop)
        self.assertFalse(res_sec.success)
        self.assertEqual(self.action.last_sleep_request["action"], "close_shell_and_stop")

        self.action._run_one_cycle = Mock(side_effect=RuntimeError("MaaFramework 截图失败（返回 None）"))
        res_rebind = self.action.run(self.context, argv_loop)
        self.assertTrue(res_rebind.success)
        self.assertEqual(self.action.last_sleep_request["action"], "rebind_shell_and_retry")

    def test_per_bench_realtime_bench_state_saves_without_drift(self) -> None:
        initial_statuses = {
            "tech": (-1, "completed"),
            "work": (10800, "timer"),
            "medical": (20000, "timer"),
            "armor": (15000, "timer"),
        }
        final_statuses = {
            "tech": (16200, "timer"),
            "work": (10760, "timer"),
            "medical": (19960, "timer"),
            "armor": (14960, "timer"),
        }
        candidates = {dep: [] for dep in initial_statuses}
        candidates["tech"] = [(None, "高级子弹", "profit")]

        self.action._resolve_department_candidates = Mock(return_value=(candidates, False))
        self.action._grab_image = Mock(return_value=object())
        self.action._ensure_back_on_craft_page = Mock(return_value=object())
        self.action._is_on_craft_page = Mock(return_value=True)
        self.action._scan_all_departments = Mock(side_effect=[initial_statuses, final_statuses])
        self.action._clear_stash_alert_if_resolved = Mock()
        self.action._claim_completed_department = Mock(return_value=(True, ""))
        self.action._enter_department_list = Mock(return_value=True)

        def fake_craft(*_args, **_kwargs):
            self.action._last_confirmed_craft = ("tech", 16200, "timer", 1040.0)
            return True

        self.action._craft_in_list = Mock(side_effect=fake_craft)

        snapshots: list[tuple[dict, dict]] = []

        def record_save(status, stash_full_deps=None, finish_ts_map=None):
            snapshots.append((dict(status), dict(finish_ts_map or {})))

        self.action._save_bench_state = Mock(side_effect=record_save)

        with patch("agent.actions.load_user_config", return_value={}), patch(
            "agent.actions.time.time", side_effect=[1000.0, 1020.0, 1040.0, 1050.0]
        ):
            self.action._run_one_cycle(self.context, {}, 0)

        # 应该保存 4 次：初始扫描 -> 领取技术中心后 -> 技术中心开工确认后 -> 最终全量复扫
        self.assertEqual(len(snapshots), 4)
        self.assertEqual(snapshots[0][0]["tech"][0], -1)
        self.assertEqual(snapshots[1][0]["tech"][0], -2)
        self.assertEqual(snapshots[2][0]["tech"][0], 16200)
        # 未变动的 work 工作台 finish_ts 保持精确无漂移
        self.assertEqual(snapshots[0][1]["work"], snapshots[1][1]["work"])
        self.assertEqual(snapshots[1][1]["work"], snapshots[2][1]["work"])


if __name__ == "__main__":
    unittest.main()
