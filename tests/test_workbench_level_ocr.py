from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from maa.custom_action import CustomAction
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent.actions import BlackSiteCraftOrchestrator
from agent.craft_service import DEPARTMENTS, parse_workbench_level
from agent.profit_service import fetch_best_hourly_plan
from maa_runner import StaticImageController


ROOT = Path(__file__).resolve().parents[1]
REAL_BLACKSITE_IMG = ROOT / "captures" / "dev" / "exit_step0_20261206_140750.png"


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for p in (
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts" / "msyh.ttc",
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts" / "arial.ttf",
    ):
        if p.is_file():
            try:
                return ImageFont.truetype(str(p), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


class WorkbenchLevelOcrTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.temp_dir = Path(cls.tmp.name)
        Toolkit.init_option(str(cls.temp_dir))
        Tasker.set_log_dir(str(cls.temp_dir))
        Tasker.set_save_draw(False)
        Tasker.set_save_on_error(False)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_parse_workbench_level_variants(self) -> None:
        self.assertEqual(parse_workbench_level("Lv.3"), 3)
        self.assertEqual(parse_workbench_level("Lv.2 ^^"), 2)
        self.assertEqual(parse_workbench_level("LV 1"), 1)
        self.assertEqual(parse_workbench_level("Lv.0"), 0)
        self.assertEqual(parse_workbench_level("技术中心 Lv.2"), 2)
        self.assertEqual(parse_workbench_level("未解锁"), 0)
        self.assertEqual(parse_workbench_level("未建造"), 0)
        self.assertEqual(parse_workbench_level("2级"), 2)
        self.assertIsNone(parse_workbench_level("05:17:05"))
        self.assertIsNone(parse_workbench_level(""))

    def _run_level_scan_on_image(self, img_path: Path) -> dict[str, int | None]:
        ctrl = StaticImageController(img_path)
        ctrl.set_screenshot_target_short_side(720)
        self.assertTrue(ctrl.post_connection().wait().succeeded)
        res = Resource()
        self.assertTrue(res.post_bundle(str(ROOT / "resource")).wait().succeeded)

        orch = BlackSiteCraftOrchestrator()
        captured: dict[str, int | None] = {}

        class _ScanAction(CustomAction):
            def run(self, context, argv):
                img = context.tasker.controller.post_screencap().wait().get()
                captured.update(orch._scan_all_department_levels(context, img))
                return CustomAction.RunResult(success=True)

        res.register_custom_action("_TestScanLevels", _ScanAction())
        tasker = Tasker()
        self.assertTrue(tasker.bind(res, ctrl))
        self.assertTrue(
            tasker.post_task(
                "_TestScanEntry",
                {"_TestScanEntry": {"action": "Custom", "custom_action": "_TestScanLevels"}},
            )
            .wait()
            .succeeded
        )
        return captured

    def test_real_blacksite_screenshot_ocr_detects_all_four_levels(self) -> None:
        if not REAL_BLACKSITE_IMG.is_file():
            self.skipTest("缺少本地特勤处真实截图")
        levels = self._run_level_scan_on_image(REAL_BLACKSITE_IMG)
        self.assertEqual(levels, {"tech": 3, "work": 3, "medical": 3, "armor": 3})

    def test_mixed_unmaxed_levels_ocr_including_lv0(self) -> None:
        im = Image.new("RGB", (1280, 720), color=(36, 40, 44))
        draw = ImageDraw.Draw(im)
        font = _load_font(18)
        draw.text((130, 187), "Lv.2", fill=(220, 226, 232), font=font)
        draw.text((364, 187), "Lv.3", fill=(220, 226, 232), font=font)
        draw.text((130, 422), "Lv.1", fill=(220, 226, 232), font=font)
        draw.text((364, 422), "Lv.0", fill=(220, 226, 232), font=font)
        syn_path = self.temp_dir / "mixed_levels.png"
        im.save(str(syn_path), format="PNG")

        levels = self._run_level_scan_on_image(syn_path)
        self.assertEqual(levels, {"tech": 2, "work": 3, "medical": 1, "armor": 0})

    def test_fetch_best_hourly_plan_filters_per_department_level_and_skips_lv0(self) -> None:
        fake_snapshot = {
            "generated_at": 1765000000000,
            "recipes": [
                # tech: Lv.3 利润高但应被 Lv.2 过滤；Lv.2 按 2 级耗时折算
                {
                    "id": 1,
                    "place": "tech",
                    "output_display_name": "三级枪配件",
                    "required_level": 3,
                    "estimated_profit": 90000,
                    "period_hours": 1.0,
                    "durations_by_level": {"3": {"duration_seconds": 3600}},
                    "missing_price_count": 0,
                },
                {
                    "id": 2,
                    "place": "tech",
                    "output_display_name": "二级枪配件",
                    "required_level": 2,
                    "estimated_profit": 40000,
                    "period_hours": 2.0,
                    "durations_by_level": {
                        "2": {"duration_seconds": 7200},
                        "3": {"duration_seconds": 3600},
                    },
                    "missing_price_count": 0,
                },
                # work: Lv.3 保留
                {
                    "id": 3,
                    "place": "workbench",
                    "output_display_name": "三级金弹",
                    "required_level": 3,
                    "estimated_profit": 120000,
                    "period_hours": 2.0,
                    "durations_by_level": {"3": {"duration_seconds": 7200}},
                    "missing_price_count": 0,
                },
                # medical: 仅保留 Lv.1
                {
                    "id": 4,
                    "place": "pharmacy",
                    "output_display_name": "二级医疗包",
                    "required_level": 2,
                    "estimated_profit": 80000,
                    "period_hours": 1.0,
                    "durations_by_level": {"2": {"duration_seconds": 3600}},
                    "missing_price_count": 0,
                },
                {
                    "id": 5,
                    "place": "pharmacy",
                    "output_display_name": "一级止痛药",
                    "required_level": 1,
                    "estimated_profit": 20000,
                    "period_hours": 1.0,
                    "durations_by_level": {"1": {"duration_seconds": 3600}},
                    "missing_price_count": 0,
                },
                # armor: Lv.0 应全部清空
                {
                    "id": 6,
                    "place": "armory",
                    "output_display_name": "一级防弹衣",
                    "required_level": 1,
                    "estimated_profit": 50000,
                    "period_hours": 1.0,
                    "durations_by_level": {"1": {"duration_seconds": 3600}},
                    "missing_price_count": 0,
                },
            ],
        }
        save_p = self.temp_dir / "plan.json"
        exc_p = self.temp_dir / "exc.json"
        with patch("agent.profit_service.fcp.fetch_snapshot", return_value=fake_snapshot):
            plan = fetch_best_hourly_plan(
                level="all",
                department_levels={"tech": 2, "work": 3, "medical": 1, "armor": 0},
                save_path=save_p,
                exclude_path=exc_p,
            )

        self.assertEqual([c["game_name"] for c in plan["departments"]["tech"]], ["二级枪配件"])
        self.assertEqual(plan["departments"]["tech"][0]["profit_per_hour"], 20000.0)
        self.assertEqual([c["game_name"] for c in plan["departments"]["work"]], ["三级金弹"])
        self.assertEqual([c["game_name"] for c in plan["departments"]["medical"]], ["一级止痛药"])
        self.assertEqual(plan["departments"]["armor"], [])
        self.assertEqual(plan["department_levels"], {"tech": 2, "work": 3, "medical": 1, "armor": 0})

    def test_orchestrator_passes_ocr_levels_and_skips_unbuilt_lv0_bench(self) -> None:
        orch = BlackSiteCraftOrchestrator()
        fake_img = np.zeros((720, 1280, 3), dtype=np.uint8)
        orch._grab_image = Mock(return_value=fake_img)
        orch._is_on_craft_page = Mock(return_value=True)
        orch._ensure_back_on_craft_page = Mock(return_value=fake_img)
        orch._scan_all_department_levels = Mock(return_value={"tech": 2, "work": 3, "medical": 1, "armor": 0})
        # armor 未建造时主界面无“空闲/倒计时”，原始状态可能返回 -1；但因 Lv.0 必须跳过且不点击、不返回 0 倒计时
        orch._scan_all_departments = Mock(
            return_value={
                "tech": (3600, "timer"),
                "work": (7200, "timer"),
                "medical": (1800, "timer"),
                "armor": (-1, "completed(no free/timer)"),
            }
        )
        orch._claim_completed_department = Mock()
        orch._resolve_department_candidates = Mock(
            return_value=({d: [] for d in DEPARTMENTS}, False)
        )

        bench_file = self.temp_dir / "bench_state.json"
        fake_paths = SimpleNamespace(bench_state_path=bench_file, stash_alert_path=self.temp_dir / "stash.json")
        orch._account_paths = Mock(return_value=fake_paths)

        ctx = SimpleNamespace(
            tasker=SimpleNamespace(stopping=False),
            run_recognition=Mock(return_value=SimpleNamespace(hit=False, box=None, best_result=None)),
        )
        with patch("agent.actions.load_user_config", return_value={}):
            remain, stash_full, failed = orch._run_one_cycle(
                ctx,
                {"use_profit_plan": True, "profit_level": "all", "dry_run": False},
                0,
            )

        orch._claim_completed_department.assert_not_called()
        self.assertEqual(remain, [3600, 7200, 1800])
        self.assertEqual(stash_full, set())
        self.assertEqual(failed, set())
        self.assertEqual(
            orch._resolve_department_candidates.call_args.kwargs["department_levels"],
            {"tech": 2, "work": 3, "medical": 1, "armor": 0},
        )
        saved = json.loads(bench_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["benches"]["armor"]["status"], "unbuilt")
        self.assertEqual(saved["benches"]["armor"]["level"], 0)
        self.assertEqual(saved["benches"]["tech"]["level"], 2)

        # 验证手动上限 profit_level='2' 与实测等级合并取较小值
        merged = orch._merge_effective_levels("2", {"tech": 2, "work": 3, "medical": 1, "armor": 0})
        self.assertEqual(merged, {"tech": 2, "work": 2, "medical": 1, "armor": 0})


if __name__ == "__main__":
    unittest.main()
