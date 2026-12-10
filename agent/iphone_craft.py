"""Profit-driven workshop decisions, independent of macOS and MaaFramework."""

from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Callable, Protocol

from agent.craft_service import DEPARTMENTS, DEPARTMENT_LABELS


IDLE = -2
READY = -1
MAX_PLAN_AGE = 15 * 60


class NeedsAttention(RuntimeError):
    """Stop the local loop when continuing requires human intervention."""


class QuoteChanged(RuntimeError):
    """The final price check failed before any payment input was sent."""


class Option(Enum):
    UNAVAILABLE = auto()
    NEEDS_MATERIALS = auto()
    CAN_START = auto()


class Workshop(Protocol):
    def overview(self) -> dict[str, int | None]: ...
    def collect(self, bench: str) -> bool: ...
    def select(self, bench: str, recipe: str) -> Option: ...
    def quote(self, bench: str, recipe: str) -> int: ...
    def buy(self, bench: str, recipe: str, expected_price: int) -> None: ...
    def start(self, bench: str, recipe: str) -> int: ...
    def back(self) -> None: ...


@dataclass(frozen=True)
class Recipe:
    name: str
    hourly: float
    cost: int


def ranked_recipes(plan: dict, bench: str) -> list[Recipe]:
    candidates = []
    for item in plan["departments"].get(bench, []):
        hourly = item.get("profit_per_hour")
        cost = item.get("estimated_material_cost")
        name = item.get("game_name")
        if not isinstance(name, str) or not name.strip():
            continue
        if type(hourly) not in (float, int) or not math.isfinite(hourly) or hourly <= 0:
            continue
        if type(cost) not in (float, int) or not math.isfinite(cost) or cost < 0:
            continue
        candidates.append(Recipe(name, hourly, int(cost)))
    return sorted(candidates, key=lambda recipe: recipe.hourly, reverse=True)


def check_freshness(plan: dict) -> None:
    generated = plan.get("generated_at")
    if not isinstance(generated, (int, float)) or not -60 <= time.time() - generated / 1000 <= MAX_PLAN_AGE:
        raise RuntimeError("行情快照已过期或缺少时间，等待下次刷新。")


class PendingOrders:
    """Remember the intended recipe before sending a potentially irreversible input."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.orders = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, ValueError) as exc:
            raise NeedsAttention(f"无法读取未完成订单文件 {path}") from exc
        if not isinstance(self.orders, dict) or any(
            key not in DEPARTMENTS or not isinstance(value, str) or not value for key, value in self.orders.items()
        ):
            raise NeedsAttention(f"请检查未完成订单文件 {path}")

    def record(self, bench: str, recipe: str | None) -> None:
        if self.orders.get(bench) == recipe:
            return
        updated = self.orders.copy()
        if recipe is None:
            updated.pop(bench)
        else:
            updated[bench] = recipe
        output = NamedTemporaryFile(dir=self.path.parent, delete=False)
        temp = Path(output.name)
        try:
            with output:
                output.write(json.dumps(updated, ensure_ascii=False).encode("utf-8"))
                output.flush()
                os.fsync(output.fileno())
            temp.replace(self.path)
        finally:
            temp.unlink(missing_ok=True)
        self.orders = updated


def describe(status: int | None) -> str:
    if status is None:
        return "状态未知"
    if status == IDLE:
        return "空闲"
    if status == READY:
        return "待领取"
    hours, remainder = divmod(status, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"剩余 {hours:02d}:{minutes:02d}:{seconds:02d}"


class CraftCycle:
    def __init__(self, load_plan: Callable[[], dict], pending: PendingOrders | None):
        self.load_plan = load_plan
        self.pending = pending
        self._timers: dict[str, tuple[float, int]] = {}

    def scan(self, workshop: Workshop) -> dict[str, int | None]:
        states = workshop.overview().copy()
        now = time.monotonic()
        for bench, state in states.items():
            previous = self._timers.get(bench)
            if previous is not None and state is not None:
                seen, seconds = previous
                expected = max(0, seconds - (now - seen))
                # A timer is evidence of occupancy only. Never synthesize completion.
                # Keep the last consistent reading across a burst of bad OCR.
                if now - seen < 600 and abs(max(0, state) - expected) > 8:
                    print(f"{DEPARTMENT_LABELS[bench]} 倒计时跳变，跳过本轮并重新核实")
                    states[bench] = state = None
            if state is not None and state > 0:
                self._timers[bench] = (now, state)
            elif state is not None:
                self._timers.pop(bench, None)
            print(f"{DEPARTMENT_LABELS[bench]}  {describe(state)}")
        return states

    def run(self, workshop: Workshop, *, dry_run: bool) -> dict[str, int | None]:
        states = self.scan(workshop)
        if dry_run:
            plan = self.load_plan()
            check_freshness(plan)
            for bench in DEPARTMENTS:
                options = ranked_recipes(plan, bench)
                if options:
                    best = options[0]
                    print(f"  {DEPARTMENT_LABELS[bench]} 下轮首选 {best.name}，预估每小时净利 {best.hourly:,.0f}")
            return states

        if self.pending is None:
            raise NeedsAttention("正式制造需要本地订单记录。")

        # Claims are independent of the availability of the market service.
        for bench, state in states.items():
            if state is not None and state > 0:
                self.pending.record(bench, None)
            elif state == READY:
                if workshop.collect(bench):
                    states[bench] = IDLE
                    self.pending.record(bench, None)
                    print(f"{DEPARTMENT_LABELS[bench]} 已领取并确认空闲")
                else:
                    print(f"{DEPARTMENT_LABELS[bench]} 未确认领取，稍后复查")

        if IDLE not in states.values():
            return states
        plan = self.load_plan()
        check_freshness(plan)
        for bench, state in states.items():
            if state != IDLE:
                continue
            remaining = self._produce(workshop, bench, plan)
            if remaining is not None:
                states[bench] = remaining
                self._timers[bench] = (time.monotonic(), remaining)
        return states

    def _produce(self, workshop: Workshop, bench: str, plan: dict) -> int | None:
        assert self.pending is not None
        label = DEPARTMENT_LABELS[bench]
        pending = self.pending.orders.get(bench)
        candidates = ranked_recipes(plan, bench)
        if pending:
            # After a disconnect the game may have accepted the last payment.
            # Only resume that recipe with materials already present.
            candidates = [Recipe(pending, 0, 0)]
        for recipe in candidates:
            check_freshness(plan)
            print(f"{label} 核对配方 {recipe.name}")
            option = workshop.select(bench, recipe.name)
            if option == Option.UNAVAILABLE:
                workshop.back()
                continue
            if option == Option.NEEDS_MATERIALS:
                if pending:
                    print(f"{label} 上次提交结果待核实，保留订单并跳过重复补料")
                    workshop.back()
                    return None
                price = workshop.quote(bench, recipe.name)
                if not 0 < price <= recipe.cost:
                    print(f"{label} 补料总价 {price:,} 超出允许范围，预计成本 {recipe.cost:,}")
                    workshop.back()
                    continue
                check_freshness(plan)
                self.pending.record(bench, recipe.name)
                try:
                    workshop.buy(bench, recipe.name, price)
                except QuoteChanged as exc:
                    self.pending.record(bench, None)
                    print(f"{label} {exc}")
                    workshop.back()
                    continue
                print(f"{label} 已确认材料齐全，补料报价 {price:,}")
            elif option != Option.CAN_START:
                raise RuntimeError(f"{label} 生产按钮状态未知")

            self.pending.record(bench, recipe.name)
            remaining = workshop.start(bench, recipe.name)
            if remaining <= 0:
                raise RuntimeError(f"{label} 未确认开工，保留订单供下轮复核")
            self.pending.record(bench, None)
            print(f"{label} 已确认开工 {recipe.name}，{describe(remaining)}")
            return remaining
        print(f"{label} 暂无可执行的正收益配方，稍后复查")
        return None
