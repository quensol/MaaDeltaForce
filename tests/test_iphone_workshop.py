from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import iphone_workshop as ui
from agent.craft_service import DEPARTMENT_LABELS
from agent.iphone_craft import CraftCycle, NeedsAttention, Option, PendingOrders


class SimulatedScreen:
    """A deterministic mobile UI that rejects unexpected clicks."""

    def __init__(self):
        self.page = "overview"
        self.state = "待领取"
        self.button = "一键补齐"
        self.product = "配方甲"
        self.price = "10,000"
        self.source = "交易行"
        self.dialog = ""
        self.toast = ""
        self.events = []
        self.rows = ["配方乙"]
        self.reward = "点击空白处关闭"

    def focus(self):
        pass

    def frame(self):
        return self.page

    def timer(self, frame, roi):
        return None

    def read(self, frame, roi, *, only_rec=False):
        def hits(*texts):
            return [ui.Hit(text, roi) for text in texts if text]

        if roi == ui.DIALOG:
            return hits(self.dialog)
        if roi == ui.TOAST:
            return hits(self.toast or ("获得物品" if frame == "reward" else ""))
        if frame == "overview":
            if roi == ui.PAGE_TITLE:
                return hits("特勤处")
            for bench, (x, y) in ui.BENCH_ORIGINS.items():
                if roi == (x + 45, y + 4, 123, 36):
                    return hits(DEPARTMENT_LABELS[bench])
                if roi == (x + 8, y + 62, 200, 119):
                    return hits(self.state if bench == "medical" else "01:00:00")
        elif frame == "reward" and roi == ui.REWARD_FOOTER:
            return hits(self.reward)
        elif frame == "bench":
            if roi == ui.RECIPE_LIST:
                return hits(*self.rows)
            return hits(
                {
                    ui.PAGE_TITLE: "制药台",
                    ui.RECIPE_DETAIL: self.product + " * 3",
                    ui.ACTION: self.button,
                    ui.ACTION_HINT: "08:00:00",
                }.get(roi)
            )
        elif frame == "quote":
            return hits(
                {
                    ui.BUY_TITLE: "一键补齐清单",
                    ui.BUY_TOTAL: self.price,
                    ui.BUY_SOURCES: self.source,
                }.get(roi)
            )
        return []

    def tap(self, x, y):
        def center(roi):
            return ui.Hit("", roi).center

        if self.page == "overview" and (x, y) == (315, 538):
            if self.state == "待领取":
                self.events.append("claim")
                self.page = "reward"
            elif self.state == "空闲中":
                self.events.append("enter")
                self.page = "bench"
            else:
                raise AssertionError("Tapped an active bench")
        elif self.page == "reward" and (x, y) == center(ui.REWARD_FOOTER):
            self.events.append("dismiss")
            self.page, self.state = "overview", "空闲中"
        elif self.page == "bench" and (x, y) == center(ui.RECIPE_LIST):
            self.events.append("select")
            self.product = "配方乙"
        elif self.page == "bench" and (x, y) == center(ui.ACTION):
            if self.button == "一键补齐":
                self.events.append("quote")
                self.page = "quote"
            elif self.button == "生产":
                self.events.append("start")
                self.button, self.state = "中止", "08:00:00"
            else:
                raise AssertionError("Tapped an unsafe action")
        elif self.page == "quote" and (x, y) == center(ui.BUY_TOTAL):
            self.events.append("buy")
            self.page, self.button = "bench", "生产"
        elif self.page == "quote" and (x, y) == (1212, 145):
            self.events.append("close")
            self.page = "bench"
        elif self.page == "bench" and (x, y) == (99, 99):
            self.events.append("back")
            self.page = "overview"
        else:
            raise AssertionError((self.page, x, y))

    def scroll(self, pixels):
        self.events.append("scroll")


class WorkshopTests(unittest.TestCase):
    def setUp(self):
        self.screen = SimulatedScreen()
        self.ui = ui.WorkshopUI(self.screen)
        self.enterContext(patch("agent.iphone_workshop.time.sleep"))

    def test_full_cycle_uses_only_target_bench_and_verifies_new_timer(self):
        plan = {
            "generated_at": time.time() * 1000,
            "departments": {
                "medical": [{"game_name": "配方乙", "profit_per_hour": 1200, "estimated_material_cost": 10000}]
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            journal = PendingOrders(Path(directory) / "pending.json")
            states = CraftCycle(lambda: plan, journal).run(self.ui, dry_run=False)
            self.assertEqual(states, {"tech": 3600, "work": 3600, "medical": 28800, "armor": 3600})
            self.assertEqual(journal.orders, {})
        self.assertEqual(
            self.screen.events, ["claim", "dismiss", "enter", "select", "quote", "buy", "start", "back"]
        )

    def test_live_state_must_still_match_before_opening(self):
        for value in ("06:30:19", "00:00:00", "未完成", ""):
            self.screen.state = value
            with self.assertRaises(RuntimeError):
                self.ui.collect("medical")
            with self.assertRaises(RuntimeError):
                self.ui.select("medical", "配方甲")
        self.assertEqual(self.screen.events, [])

    def test_no_confirmation_of_unknown_dialog_or_stash_full(self):
        self.screen.reward = "确认购买"
        with self.assertRaises(RuntimeError):
            self.ui.collect("medical")
        self.assertEqual(self.screen.events, ["claim"])
        self.screen.page = "overview"
        self.screen.toast = "仓库已满"
        with self.assertRaises(NeedsAttention):
            self.ui.collect("medical")
        self.assertNotIn("dismiss", self.screen.events)

    def test_busy_or_wrong_recipe_blocks_start(self):
        self.screen.page = "bench"
        for button in ("占用中", "中止", "取消生产", "开始", "确认购买"):
            self.screen.button = button
            with self.assertRaises(RuntimeError):
                self.ui.start("medical", "配方甲")
        self.screen.button = "生产"
        with self.assertRaises(RuntimeError):
            self.ui.start("medical", "配方乙")
        self.assertEqual(self.screen.events, [])

    def test_price_change_or_unexpected_currency_blocks_payment(self):
        for price in ("10,001", "0", "1O,OOO", "100,00", "￥10000", "10.00", "1,000K"):
            self.screen.page = "bench"
            self.screen.price = "10,000"
            self.assertEqual(self.ui.quote("medical", "配方甲"), 10000)
            self.screen.price = price
            with self.assertRaises(RuntimeError):
                self.ui.buy("medical", "配方甲", 10000)
        self.screen.price, self.screen.source = "10,000", "三角币"
        self.assertIsNone(self.ui._price("quote"))
        self.assertNotIn("buy", self.screen.events)

    def test_security_dialog_stops_without_any_generic_confirmation(self):
        self.screen.page = "bench"
        self.ui.quote("medical", "配方甲")
        self.screen.dialog = "G.T.I. SECURITY"
        with self.assertRaises(NeedsAttention):
            self.ui.buy("medical", "配方甲", 10000)
        self.assertEqual(self.screen.events, ["quote"])

    def test_recovery_closes_known_quote_without_buying(self):
        self.screen.page = "quote"
        self.ui.back()
        self.assertEqual(self.screen.events, ["close", "back"])

    def test_search_does_not_accept_partial_or_ambiguous_names(self):
        self.screen.state = "空闲中"
        self.assertEqual(self.ui.select("medical", "配方"), Option.UNAVAILABLE)
        self.assertLessEqual(self.screen.events.count("scroll"), 2)
        self.screen.rows = ["配方乙", "配方乙"]
        with self.assertRaises(RuntimeError):
            self.ui._choose("medical", "配方乙")
        self.assertNotIn("select", self.screen.events)

    def test_suspicious_timer_jump_is_not_a_completion_signal(self):
        cycle = CraftCycle(lambda: {}, None)
        self.screen.state = "06:10:30"
        self.assertEqual(cycle.scan(self.ui)["medical"], 22230)
        self.screen.state = "08:10:29"
        self.assertIsNone(cycle.scan(self.ui)["medical"])
        self.screen.state = "08:10:28"
        self.assertIsNone(cycle.scan(self.ui)["medical"])
        self.screen.state = "06:10:27"
        self.assertEqual(cycle.scan(self.ui)["medical"], 22227)
        self.assertEqual(self.screen.events, [])
