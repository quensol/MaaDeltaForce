from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, call

from agent.iphone_craft import (
    IDLE,
    READY,
    CraftCycle,
    NeedsAttention,
    Option,
    PendingOrders,
    QuoteChanged,
    Workshop,
    ranked_recipes,
)


def recipe(name="A", hourly=10, cost=100):
    return {"game_name": name, "profit_per_hour": hourly, "estimated_material_cost": cost}


def plan(*items):
    return {"generated_at": time.time() * 1000, "departments": {"medical": list(items)}}


class CraftCycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "pending.json"
        self.market = Mock(return_value=plan(recipe()))
        self.ui = Mock(spec=Workshop)
        self.ui.overview.return_value = {"tech": 1600, "work": None, "medical": IDLE, "armor": 0}
        self.ui.select.return_value = Option.NEEDS_MATERIALS
        self.ui.quote.return_value = 100
        self.ui.start.return_value = 28800

    def run_cycle(self):
        return CraftCycle(self.market, PendingOrders(self.path)).run(self.ui, dry_run=False)

    def test_dry_run_reads_market_but_never_opens_ready_or_idle_benches(self):
        self.ui.overview.return_value["tech"] = READY
        CraftCycle(self.market, None).run(self.ui, dry_run=True)
        self.assertEqual(self.ui.mock_calls, [call.overview()])
        self.market.assert_called_once_with()
        self.assertFalse(self.path.exists())

    def test_unknown_busy_and_zero_never_count_as_finished(self):
        self.ui.overview.return_value["medical"] = 1
        self.run_cycle()
        self.assertEqual(self.ui.mock_calls, [call.overview()])
        self.market.assert_not_called()

    def test_claim_requires_confirmation_and_precedes_market_lookup(self):
        self.ui.overview.return_value["medical"] = READY
        self.ui.collect.return_value = False
        self.run_cycle()
        self.market.assert_not_called()
        self.assertEqual(self.ui.mock_calls, [call.overview(), call.collect("medical")])
        self.ui.collect.return_value = True
        self.market.side_effect = RuntimeError("offline")
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.run_cycle()
        self.assertEqual(self.ui.collect.call_count, 2)
        self.ui.buy.assert_not_called()

    def test_ranked_fallback_rejects_unavailable_and_over_budget(self):
        self.market.return_value = plan(recipe("C"), recipe("B", 20), recipe("A", 30))
        self.ui.select.side_effect = [Option.UNAVAILABLE, Option.NEEDS_MATERIALS, Option.CAN_START]
        self.ui.quote.return_value = 101
        self.assertEqual(self.run_cycle()["medical"], 28800)
        self.assertEqual(self.ui.select.call_args_list, [call("medical", name) for name in "ABC"])
        self.ui.buy.assert_not_called()
        self.ui.start.assert_called_once_with("medical", "C")

    def test_exclude_invalid_and_nonprofitable_options(self):
        snapshot = plan(
            recipe("A", 0),
            recipe("B", -1),
            recipe("C", float("nan")),
            recipe("D", 15, None),
            recipe("E", 2),
            recipe("F", 3),
            recipe("", 100),
        )
        self.assertEqual([r.name for r in ranked_recipes(snapshot, "medical")], ["F", "E"])

    def test_stale_or_future_market_never_reaches_selection(self):
        for skew in (-901, 90):
            self.market.return_value["generated_at"] = (time.time() + skew) * 1000
            with self.assertRaises(RuntimeError):
                self.run_cycle()
        self.ui.select.assert_not_called()

    def test_market_expires_while_reading_total(self):
        def expire(*args):
            self.market.return_value["generated_at"] = 0
            return 10

        self.ui.quote.side_effect = expire
        with self.assertRaises(RuntimeError):
            self.run_cycle()
        self.ui.buy.assert_not_called()

    def test_reconnect_after_uncertain_payment_never_pays_twice(self):
        def disconnect(*args):
            self.assertEqual(PendingOrders(self.path).orders, {"medical": "A"})
            raise RuntimeError("lost window")

        self.ui.buy.side_effect = disconnect
        with self.assertRaisesRegex(RuntimeError, "lost window"):
            self.run_cycle()
        self.market.return_value = plan(recipe("B", 80))
        self.run_cycle()
        self.ui.buy.assert_called_once_with("medical", "A", 100)
        self.ui.start.assert_not_called()
        self.ui.select.return_value = Option.CAN_START
        self.run_cycle()
        self.ui.start.assert_called_once_with("medical", "A")
        self.assertEqual(PendingOrders(self.path).orders, {})

    def test_price_change_before_click_does_not_leave_a_false_payment_record(self):
        self.ui.buy.side_effect = QuoteChanged("price changed before click")
        self.run_cycle()
        self.assertEqual(PendingOrders(self.path).orders, {})
        self.ui.start.assert_not_called()
        self.ui.back.assert_called_once_with()

    def test_lost_start_is_reconciled_only_by_positive_timer(self):
        self.ui.start.return_value = 0
        with self.assertRaises(RuntimeError):
            self.run_cycle()
        self.ui.overview.return_value["medical"] = 0
        self.run_cycle()
        self.assertTrue(PendingOrders(self.path).orders)
        self.ui.overview.return_value["medical"] = 3600
        self.run_cycle()
        self.assertEqual(PendingOrders(self.path).orders, {})
        self.ui.start.assert_called_once()
        self.ui.buy.assert_called_once()

    def test_invalid_journal_refuses_to_issue_orders(self):
        for content in ("{", "[]", '{"other":"A"}'):
            self.path.write_text(content, encoding="utf-8")
            with self.assertRaises(NeedsAttention):
                self.run_cycle()
        self.ui.overview.assert_not_called()
