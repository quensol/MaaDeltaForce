from __future__ import annotations

import argparse
import importlib.util
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import agent.accounts as accounts_mod
import launch_cloud_shell
from agent.accounts import (
    DEFAULT_ACCOUNT_ID,
    CloudAccount,
    create_account,
    delete_account,
    get_account_paths,
    list_all_cloud_shell_window_regex,
    load_account_bench_summary,
    load_accounts_registry,
    load_effective_user_config,
    save_account_department_queue,
    set_active_account,
    update_account,
)
from agent.actions import BlackSiteCraftOrchestrator, SecurityVerifyRequiredError
from gui.log_formatter import format_log_entry
from maa_runner import pick_next_rotation_account


ROOT = Path(__file__).resolve().parents[1]
HAS_QT_GUI = bool(importlib.util.find_spec("PySide6") and importlib.util.find_spec("qfluentwidgets"))


class MultiAccountIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.td = Path(self.tmp.name)
        self.reg_path = self.td / "config" / "accounts.json"
        self.cfg_root = self.td / "config" / "accounts"
        self.cache_root = self.td / "cloud-shell" / "cache" / "accounts"
        self.global_yaml = self.td / "user_config.yaml"
        self.global_yaml.write_text(
            "tech:\n  - [\"主号物品\", -1]\n"
            "work:\nmedical:\narmor:\n"
            "notify_webhook_url: \"https://example.invalid/hook\"\n"
            "auto_exit_cloud_on_wait: true\n"
            "cloud_exit_min_wait: 600\n",
            encoding="utf-8",
        )

        self._patches = [
            patch.object(accounts_mod, "ACCOUNTS_REGISTRY_PATH", self.reg_path),
            patch.object(accounts_mod, "ACCOUNTS_CONFIG_ROOT", self.cfg_root),
            patch.object(accounts_mod, "ACCOUNTS_CACHE_ROOT", self.cache_root),
            patch.object(accounts_mod, "USER_CONFIG_PATH", self.global_yaml),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self.tmp.cleanup()

    def test_registry_crud_and_legacy_default_paths(self) -> None:
        active_id, accs = load_accounts_registry(self.reg_path)
        self.assertEqual(active_id, DEFAULT_ACCOUNT_ID)
        self.assertEqual(len(accs), 1)

        def_paths = get_account_paths(DEFAULT_ACCOUNT_ID, env_name="prod", registry_path=self.reg_path)
        self.assertEqual(def_paths.shell_title, "DeltaForce CloudShell")
        self.assertTrue(re.search(def_paths.shell_window_regex, "DeltaForce CloudShell"))
        self.assertFalse(re.search(def_paths.shell_window_regex, "DeltaForce CloudShell [DEV]"))
        self.assertTrue(str(def_paths.user_data_dir).endswith(str(Path("start-qq") / "WebView2")))

        alt = create_account("微信小号1", profit_level="2", plan_mode="queue", path=self.reg_path)
        self.assertTrue(alt.id.startswith("acc_"))
        alt_paths = get_account_paths(alt.id, env_name="prod", registry_path=self.reg_path)
        alt_dev_paths = get_account_paths(alt.id, env_name="dev", registry_path=self.reg_path)
        self.assertIn(alt.id, alt_paths.shell_title)
        self.assertTrue(re.search(alt_paths.shell_window_regex, alt_paths.shell_title))
        self.assertFalse(re.search(alt_paths.shell_window_regex, alt_dev_paths.shell_title))
        self.assertFalse(re.search(def_paths.shell_window_regex, alt_paths.shell_title))
        self.assertTrue(re.search(list_all_cloud_shell_window_regex("prod"), alt_paths.shell_title))
        self.assertTrue(re.search(list_all_cloud_shell_window_regex("prod"), def_paths.shell_title))
        self.assertFalse(re.search(list_all_cloud_shell_window_regex("prod"), alt_dev_paths.shell_title))

        # 独立队列隔离 + 共享全局 Webhook/休眠配置
        save_account_department_queue(alt.id, "tech", [("小号专属配件", 3)], registry_path=self.reg_path)
        eff_alt = load_effective_user_config(alt.id, global_path=self.global_yaml, registry_path=self.reg_path)
        eff_def = load_effective_user_config(DEFAULT_ACCOUNT_ID, global_path=self.global_yaml, registry_path=self.reg_path)
        self.assertEqual(eff_alt["notify_webhook_url"], "https://example.invalid/hook")
        self.assertEqual(eff_alt["tech"], [["小号专属配件", 3]])
        self.assertEqual(eff_def["tech"], [["主号物品", -1]])

        # 重命名与激活切换
        updated = update_account(alt.id, name="改名小号", enabled=False, path=self.reg_path)
        self.assertEqual(updated.name, "改名小号")
        self.assertFalse(updated.enabled)
        set_active_account(alt.id, path=self.reg_path)
        cur_active, _ = load_accounts_registry(self.reg_path)
        self.assertEqual(cur_active, alt.id)

        # 删除保护与清理
        with self.assertRaises(ValueError):
            delete_account(DEFAULT_ACCOUNT_ID, path=self.reg_path)
        self.assertTrue(delete_account(alt.id, delete_cache=True, path=self.reg_path))
        cur_active2, accs2 = load_accounts_registry(self.reg_path)
        self.assertEqual(cur_active2, DEFAULT_ACCOUNT_ID)
        self.assertEqual(len(accs2), 1)
        self.assertFalse(alt_paths.user_config_path.exists())

    def test_launch_cloud_shell_builds_isolated_user_data_dir_and_title(self) -> None:
        alt = create_account("小号A", path=self.reg_path)
        args = argparse.Namespace(
            env="prod",
            account=alt.id,
            url="",
            title="",
            width=1280,
            height=720,
            user_data_dir="",
            fresh_profile=False,
            inject=str(launch_cloud_shell.DEFAULT_INJECT),
            no_inject=False,
            debug_port=None,
            devtools=False,
        )
        cmd = launch_cloud_shell.build_command(args)
        title_val = cmd[cmd.index("--title") + 1]
        data_dir_val = cmd[cmd.index("--user-data-dir") + 1]
        self.assertIn("小号A", title_val)
        self.assertIn(alt.id, title_val)
        self.assertIn(alt.id, data_dir_val)

    def test_rotation_scheduler_picks_earliest_and_skips_blocked(self) -> None:
        a1 = CloudAccount(id="default", name="主号", enabled=True)
        a2 = CloudAccount(id="acc_1", name="小号1", enabled=True)
        a3 = CloudAccount(id="acc_2", name="小号2", enabled=False)
        now = 10000.0
        sched = {
            "default": {"next_run_ts": now + 1800, "blocked": False},
            "acc_1": {"next_run_ts": now + 900, "blocked": False},
            "acc_2": {"next_run_ts": 0.0, "blocked": False},
        }
        # 跳过未启用的 a3，选出最早的 a2，剩余 900s (> wake_lead 150s)
        acc, rem = pick_next_rotation_account([a1, a2, a3], sched, now=now, wake_lead=150)
        self.assertIsNotNone(acc)
        self.assertEqual(acc.id, "acc_1")
        self.assertAlmostEqual(rem, 900.0, places=1)

        # 进入提前唤醒窗口（剩余 100s <= 150s）立即返回 rem=0
        acc2, rem2 = pick_next_rotation_account([a1, a2, a3], sched, now=now + 800, wake_lead=150)
        self.assertEqual(acc2.id, "acc_1")
        self.assertEqual(rem2, 0.0)

        # a2 触发安全验证被跳过，自动转选 a1
        sched["acc_1"]["blocked"] = True
        acc3, rem3 = pick_next_rotation_account([a1, a2, a3], sched, now=now, wake_lead=150)
        self.assertEqual(acc3.id, "default")
        self.assertAlmostEqual(rem3, 1800.0, places=1)

        # 全部启用账号被安全验证熔断 -> 返回 None
        sched["default"]["blocked"] = True
        acc4, _ = pick_next_rotation_account([a1, a2, a3], sched, now=now, wake_lead=150)
        self.assertIsNone(acc4)

    def test_orchestrator_multi_account_rotation_handoff_and_isolated_bench_state(self) -> None:
        alt = create_account("轮换小号", path=self.reg_path)
        action = BlackSiteCraftOrchestrator()
        action._run_one_cycle = Mock(return_value=([2400], set(), set()))
        context = SimpleNamespace(tasker=SimpleNamespace(stopping=False))
        argv = SimpleNamespace(
            custom_action_param=json.dumps(
                {
                    "controller_mode": "cloud",
                    "loop": False,
                    "multi_account_rotation": True,
                    "runner_handles_shell_sleep": True,
                    "account_id": alt.id,
                    "account_name": alt.name,
                }
            )
        )
        with patch("agent.actions.load_user_config", return_value={"auto_exit_cloud_on_wait": True}):
            res = action.run(context, argv)
        self.assertTrue(res.success)
        self.assertIsNotNone(action.last_sleep_request)
        self.assertEqual(action.last_sleep_request["action"], "account_cycle_done")
        self.assertEqual(action.last_sleep_request["account_id"], alt.id)
        self.assertEqual(action.last_sleep_request["wait_sec"], 2430)

        # 安全验证场景在多账号轮换下返回 close_shell_and_stop 供调度器跳过该号
        action._run_one_cycle = Mock(side_effect=SecurityVerifyRequiredError("G.T.I. SECURITY"))
        action._exit_cloud_game_for_wait = Mock(return_value=True)
        with patch("agent.actions.load_user_config", return_value={"auto_exit_cloud_on_wait": True}):
            res_sec = action.run(context, argv)
        self.assertFalse(res_sec.success)
        self.assertEqual(action.last_sleep_request["action"], "close_shell_and_stop")
        self.assertEqual(action.last_sleep_request["account_id"], alt.id)

        # 工作台状态落盘到该账号独立 bench_state.json
        action._account_id = alt.id
        action._account_name = alt.name
        action._save_bench_state(
            {"tech": (3600, "timer"), "work": (-2, "free"), "medical": (-1, "done"), "armor": (7200, "timer")}
        )
        summary = load_account_bench_summary(alt.id, registry_path=self.reg_path)
        self.assertEqual(summary["benches"]["tech"]["status"], "crafting")
        self.assertEqual(summary["benches"]["work"]["status"], "idle")
        self.assertEqual(summary["benches"]["medical"]["status"], "completed")
        self.assertTrue(summary["has_actionable"])

    def test_multi_account_log_formatter(self) -> None:
        e1 = format_log_entry("[Runner][MultiAccount] 切换至账号【小号1】(acc_123456) [模式=profit, 等级=2]")
        self.assertEqual(e1.level, "phase")
        self.assertIn("小号1", e1.user_text or "")

        e2 = format_log_entry(
            "[MaaCraft] 多账号全部制造中，已退出云游戏并关闭外壳省时长，休眠 1:20:00 （预计 22:00:00 提前 150s 唤醒【小号1】并收菜）"
        )
        self.assertEqual(e2.level, "success")
        self.assertIn("22:00:00", e2.user_text or "")

    @unittest.skipUnless(HAS_QT_GUI, "需要 PySide6 与 qfluentwidgets 桌面 GUI 依赖")
    def test_multi_account_gui_switch_isolation(self) -> None:
        from PySide6.QtWidgets import QApplication
        import agent.craft_service as craft_service
        import gui.state as gui_state
        from gui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        tmp_gs = self.td / "config" / "gui_settings.json"
        tmp_gs.parent.mkdir(parents=True, exist_ok=True)
        tmp_gs.write_text(
            json.dumps(
                {
                    "controller": "cloud",
                    "onboarding_completed": True,
                    "auto_check_update": False,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with patch.object(gui_state, "USER_CONFIG_PATH", self.global_yaml), patch.object(
            gui_state, "load_user_config", side_effect=lambda: craft_service.load_user_config(self.global_yaml)
        ), patch.object(gui_state, "GUI_SETTINGS_PATH", tmp_gs), patch.object(
            gui_state, "has_native_display_backup", return_value=False
        ):
            win = MainWindow()
            win.show()
            app.processEvents()
            self.assertFalse(win.state.is_native_mode)
            self.assertTrue(win.dashboard_page.combo_account.isVisible())
            self.assertTrue(win.dashboard_page.chk_multi_account.isVisible())

            # 新增 2 个小号并切换，验证队列、等级、排除列表严格隔离
            acc1 = win.state.create_cloud_account("小号1", profit_level="2", plan_mode="queue", enabled=True)
            acc2 = win.state.create_cloud_account("小号2", profit_level="1", plan_mode="profit", enabled=True)
            app.processEvents()
            self.assertEqual(win.dashboard_page.combo_account.count(), 3)
            self.assertEqual(len(win.accounts_page._cards), 3)

            win.state.switch_active_account(acc1.id, silent=True)
            app.processEvents()
            self.assertEqual(win.state.active_account_id, acc1.id)
            self.assertEqual(win.profit_page.combo_level.currentIndex(), 2)  # Lv.2
            win.state.save_department_queue("tech", [("小号1物品", 2)])
            win.state.add_exclude_item("小号1排除项", dep="tech")

            win.state.switch_active_account(acc2.id, silent=True)
            app.processEvents()
            self.assertEqual(win.profit_page.combo_level.currentIndex(), 1)  # Lv.1
            self.assertNotIn("小号1排除项", win.state.excludes)
            self.assertIsNone(win.state.get_user_config().get("tech"))

            # 切回 acc1 数据完整保留
            win.state.switch_active_account(acc1.id, silent=True)
            app.processEvents()
            self.assertIn("小号1排除项", win.state.excludes)
            self.assertEqual(win.state.get_user_config().get("tech"), [["小号1物品", 2]])

            # 模拟轮换日志切换正在执行的账号
            win.state._running_multi_account = True
            win.state._parse_log_line(f"[Runner][MultiAccount] 切换至账号【小号2】({acc2.id}) [模式=profit, 等级=1]")
            app.processEvents()
            self.assertEqual(win.state.running_account_id, acc2.id)

            win._force_quit = True
            win.close()
            win.native_overlay.close()


if __name__ == "__main__":
    unittest.main()
