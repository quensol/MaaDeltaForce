"""Recognize the mobile workshop and perform only verified UI transitions."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Protocol

from agent.craft_service import DEPARTMENT_LABELS, normalize_ocr_text, parse_remain_seconds
from agent.iphone_craft import IDLE, READY, NeedsAttention, Option, QuoteChanged
from agent.profit_service import clean_recipe_name


FRAME_SIZE = (1408, 720)
PAGE_TITLE = (115, 72, 165, 53)
BENCH_ORIGINS = {"tech": (202, 182), "work": (429, 182), "medical": (202, 420), "armor": (429, 420)}
RECIPE_LIST = (91, 180, 352, 499)
RECIPE_DETAIL = (521, 170, 643, 66)
ACTION = (1040, 609, 300, 73)
ACTION_HINT = (1030, 551, 300, 66)
BUY_TITLE = (205, 110, 240, 62)
BUY_TOTAL = (581, 552, 250, 63)
BUY_SOURCES = (373, 181, 273, 340)
DIALOG = (340, 170, 730, 374)
TOAST = (375, 78, 663, 114)
REWARD_FOOTER = (380, 532, 648, 144)
LOBBY_NAV = (298, 632, 468, 55)
LOBBY_READY = (1040, 596, 282, 85)
TIMER = re.compile(r"[0-9]{1,2}\s*[:：]\s*[0-5][0-9]\s*[:：]\s*[0-5][0-9]")
PRICE = re.compile(r"(?:[1-9][0-9]{0,2}(?:,[0-9]{3})+|[1-9][0-9]*)")
DANGER = re.compile(r"安全验证|SECURITY|G\.T\.I\.|扫码验证|交易冻结|交易受限|扫码解锁|请回到游戏内再次尝试", re.I)
PREMIUM = re.compile(r"三角币|三角券|充值|人民币|支付|￥|¥|购买确认|价格变动|价格波动")
UNBUYABLE = re.compile(r"不可购买|无法购买|缺货|已售罄|禁止交易|无法补齐")
STASH_FULL = re.compile(r"空间不足|仓库已满|容量不足|空间不够|无法领取")
START = {"生产", "开始生产", "制造", "开始制造"}
BUSY = {"占用中", "中止", "中止生产", "停止生产", "取消生产", "生产中", "制造中"}
UNAVAILABLE = {"未解锁", "暂未解锁", "等级不足", "无法生产", "材料不可购买"}
REWARDS = {"获得物品", "获得奖励", "领取成功", "恭喜获得", "获取物品"}


@dataclass(frozen=True)
class Hit:
    text: str
    box: tuple[int, int, int, int]

    @property
    def center(self) -> tuple[int, int]:
        x, y, width, height = self.box
        return x + width // 2, y + height // 2


class Screen(Protocol):
    def frame(self): ...
    def read(self, frame, roi, *, only_rec: bool = False) -> list[Hit]: ...
    def timer(self, frame, roi) -> str | None: ...
    def focus(self) -> None: ...
    def tap(self, x: int, y: int) -> None: ...
    def scroll(self, pixels: int) -> None: ...


def parse_status(texts: list[str]) -> int | None:
    signals = set()
    for text in texts:
        text = normalize_ocr_text(text)
        if TIMER.fullmatch(text):
            signals.add(parse_remain_seconds(text))
        elif text in {"空闲中", "空闲"}:
            signals.add(IDLE)
        elif text in {"待领取", "已完成", "制造完成", "生产完成", "可领取", "领取", "点击领取"}:
            signals.add(READY)
    return signals.pop() if len(signals) == 1 else None


def _name(text: str) -> str:
    return "".join(clean_recipe_name(normalize_ocr_text(text)).split()).casefold()


def _title_name(text: str) -> str:
    return _name(re.sub(r"\s*[*＊×x]\s*[0-9]+\s*$", "", text))


def _single(hits: list[Hit], roi) -> Hit | None:
    if len(hits) != 1:
        return None
    x, y, width, height = roi
    px, py = hits[0].center
    return hits[0] if x <= px < x + width and y <= py < y + height else None


class WorkshopUI:
    def __init__(self, screen: Screen):
        self.screen = screen
        self._quoted: tuple[str, str, int] | None = None

    def _texts(self, frame, roi) -> list[str]:
        return [hit.text for hit in self.screen.read(frame, roi)]

    def _title(self, frame) -> str | None:
        titles = self._texts(frame, PAGE_TITLE)
        return titles[0] if len(titles) == 1 else None

    def _guard(self, frame) -> None:
        text = "".join(self._texts(frame, DIALOG)).replace(" ", "")
        if DANGER.search(text) or PREMIUM.search(text):
            raise NeedsAttention("检测到账号验证、交易限制或额外付款确认，已停止。")

    def _wait(self, check, reason):
        for attempt in range(7):
            if attempt:
                time.sleep(0.4)
            frame = self.screen.frame()
            self._guard(frame)
            result = check(frame)
            if result is not None:
                return result
        raise RuntimeError(reason)

    def _card(self, frame, bench: str) -> int | None:
        x, y = BENCH_ORIGINS[bench]
        if DEPARTMENT_LABELS[bench] not in self._texts(frame, (x + 45, y + 4, 123, 36)):
            return None
        texts = self._texts(frame, (x + 8, y + 62, 200, 119))
        timer = self.screen.timer(frame, (x + 38, y + 149, 74, 23))
        if timer:
            texts.append(timer)
        elif not any(TIMER.fullmatch(text) for text in texts):
            timer_x = 237 if x == 202 else 468
            raw = self.screen.read(frame, (timer_x, y + 142, 79, 32), only_rec=True)
            texts.extend(hit.text for hit in raw if TIMER.fullmatch(hit.text))
            texts.extend(self._texts(frame, (x + 16, y + 144, 188, 32)))
        return parse_status(texts)

    def overview(self) -> dict[str, int | None]:
        frame = self.screen.frame()
        if self._title(frame) != "特勤处":
            self._guard(frame)
            raise RuntimeError("未识别到手游特勤处总览，等待镜像恢复或返回总览。")
        states = {bench: self._card(frame, bench) for bench in BENCH_ORIGINS}
        if None in states.values():
            frame = self.screen.frame()
            if self._title(frame) == "特勤处":
                for bench, state in states.items():
                    if state is None:
                        states[bench] = self._card(frame, bench)
        return states

    def _open_card(self, bench: str, required: int | None) -> None:
        self.screen.focus()
        frame = self.screen.frame()
        self._guard(frame)
        if self._title(frame) != "特勤处":
            raise RuntimeError("工位总览已改变，取消本次操作。")
        state = self._card(frame, bench)
        valid = state != READY if required is None else state == required
        if state is None or not valid:
            raise RuntimeError(f"{DEPARTMENT_LABELS[bench]} 状态不符，未点击。")
        x, y = BENCH_ORIGINS[bench]
        self.screen.tap(x + 113, y + 118)

    def _reward_button(self, frame) -> Hit | None:
        if not REWARDS.intersection(self._texts(frame, TOAST) + self._texts(frame, DIALOG)):
            return None
        return _single(
            [
                hit
                for hit in self.screen.read(frame, REWARD_FOOTER)
                if re.fullmatch(r"点击(任意位置|空白处|屏幕)(继续|关闭)|确定", hit.text)
            ],
            REWARD_FOOTER,
        )

    def back(self) -> None:
        """Recover only from known workshop pages, rewards or the game lobby."""
        self._quoted = None
        frame = self.screen.frame()
        self._guard(frame)
        if self._title(frame) == "特勤处":
            return
        if not (
            self._is_quote(frame)
            or self._title(frame) in DEPARTMENT_LABELS.values()
            or self._reward_button(frame)
            or "行前备战" in self._texts(frame, LOBBY_READY)
        ):
            raise RuntimeError("镜像页面未知，等待返回游戏大厅或特勤处。")
        self.screen.focus()
        frame = self.screen.frame()
        self._guard(frame)
        if self._is_quote(frame):
            self.screen.tap(1212, 145)
            frame = self._wait(
                lambda f: f if self._title(f) in DEPARTMENT_LABELS.values() else None,
                "未确认已关闭补料清单。",
            )
        title = self._title(frame)
        if title == "特勤处":
            return
        if title in DEPARTMENT_LABELS.values():
            self.screen.tap(99, 99)
        elif button := self._reward_button(frame):
            self.screen.tap(*button.center)
        elif "行前备战" in self._texts(frame, LOBBY_READY):
            entry = _single([hit for hit in self.screen.read(frame, LOBBY_NAV) if hit.text == "特勤处"], LOBBY_NAV)
            if not entry:
                raise RuntimeError("大厅特勤处入口不明确。")
            self.screen.tap(*entry.center)
        else:
            raise RuntimeError("镜像页面未知，等待返回游戏大厅或特勤处。")
        self._wait(lambda f: True if self._title(f) == "特勤处" else None, "未确认回到特勤处总览。")

    def collect(self, bench: str) -> bool:
        self._open_card(bench, READY)
        dismissed = False

        def result(frame):
            nonlocal dismissed
            if STASH_FULL.search("".join(self._texts(frame, TOAST))):
                raise NeedsAttention("仓库空间不足或无法领取，请手动检查。")
            if self._title(frame) == "特勤处" and self._card(frame, bench) == IDLE:
                return True
            if not dismissed and (button := self._reward_button(frame)):
                self.screen.tap(*button.center)
                dismissed = True
            return None

        return self._wait(result, "领取后未确认工位空闲，暂停本轮。")

    def _matches(self, frame, bench: str, recipe: str) -> bool:
        if self._title(frame) != DEPARTMENT_LABELS[bench]:
            return False
        names = self._texts(frame, RECIPE_DETAIL)
        return bool(_name(recipe)) and any(_title_name(text) == _name(recipe) for text in names)

    def _choose(self, bench: str, recipe: str) -> bool:
        # Check the visible page first, then rewind and scan overlapping pages.
        previous = None
        for page in range(18):
            frame = self.screen.frame()
            self._guard(frame)
            if self._title(frame) != DEPARTMENT_LABELS[bench]:
                raise RuntimeError("配方列表所在工位已改变。")
            if self._matches(frame, bench, recipe):
                return True
            rows = self.screen.read(frame, RECIPE_LIST)
            matches = [hit for hit in rows if _name(hit.text) == _name(recipe)]
            if matches:
                match = _single(matches, RECIPE_LIST)
                if not match:
                    raise RuntimeError("配方匹配结果不唯一或位置无效。")
                self.screen.tap(*match.center)
                self._wait(lambda f: True if self._matches(f, bench, recipe) else None, "未核实所选配方名称。")
                return True
            signature = tuple(hit.text for hit in rows)
            if not signature or (page > 1 and signature == previous):
                return False
            previous = signature
            if page < 17:
                self.screen.scroll(5000 if page == 0 else -330)
        return False

    def _enter(self, bench: str, *, preview: bool = False) -> None:
        self._open_card(bench, None if preview else IDLE)
        label = DEPARTMENT_LABELS[bench]
        self._wait(lambda f: True if self._title(f) == label else None, f"未确认已进入「{label}」。")

    def preview(self, bench: str, recipe: str | None) -> None:
        self._enter(bench, preview=True)
        print(f"已进入 {DEPARTMENT_LABELS[bench]}")
        if recipe:
            if not self._choose(bench, recipe):
                raise RuntimeError(f"未找到配方 {recipe}")
            print(f"已选中配方 {recipe}")

    def _action(self, frame, bench: str, recipe: str) -> tuple[Option, Hit] | None:
        if not self._matches(frame, bench, recipe):
            return None
        button = _single(self.screen.read(frame, ACTION), ACTION)
        hint = "".join(self._texts(frame, ACTION_HINT))
        if not button:
            return None
        if button.text in BUSY or "剩余" in hint or "占用" in hint:
            raise RuntimeError("检测到工位已有在制任务，跳过操作。")
        if button.text in UNAVAILABLE or any(word in hint for word in UNAVAILABLE):
            return Option.UNAVAILABLE, button
        if button.text == "一键补齐":
            return Option.NEEDS_MATERIALS, button
        if button.text in START:
            return Option.CAN_START, button
        return None

    def select(self, bench: str, recipe: str) -> Option:
        self._enter(bench)
        if not self._choose(bench, recipe):
            return Option.UNAVAILABLE
        option, _ = self._wait(lambda f: self._action(f, bench, recipe), "无法核实配方或生产按钮。")
        return option

    def _tap_action(self, bench: str, recipe: str, expected: Option) -> None:
        frame = self.screen.frame()
        self._guard(frame)
        action = self._action(frame, bench, recipe)
        if not action or action[0] != expected:
            raise RuntimeError("工位、配方或按钮已变化，未提交。")
        self.screen.tap(*action[1].center)

    def _is_quote(self, frame) -> bool:
        return self._texts(frame, BUY_TITLE) == ["一键补齐清单"]

    def _price(self, frame) -> tuple[int, Hit] | None:
        if not self._is_quote(frame):
            return None
        sources = self._texts(frame, BUY_SOURCES)
        button = _single(self.screen.read(frame, BUY_TOTAL), BUY_TOTAL)
        if (
            not button
            or "交易行" not in sources
            or PREMIUM.search("".join(sources))
            or UNBUYABLE.search("".join(sources))
        ):
            return None
        amount = button.text.replace("，", ",")
        if not PRICE.fullmatch(amount):
            return None
        return int(amount.replace(",", "")), button

    def quote(self, bench: str, recipe: str) -> int:
        self._quoted = None
        self._tap_action(bench, recipe, Option.NEEDS_MATERIALS)
        price, _ = self._wait(self._price, "无法识别补料清单或交易行总价。")
        self._quoted = (bench, recipe, price)
        return price

    def buy(self, bench: str, recipe: str, expected_price: int) -> None:
        if self._quoted != (bench, recipe, expected_price):
            raise RuntimeError("无匹配的补料报价。")
        self._quoted = None
        frame = self.screen.frame()
        self._guard(frame)
        quote = self._price(frame)
        if not quote or quote[0] != expected_price:
            raise QuoteChanged("补料总价或清单发生变化，未付款。")
        self.screen.tap(*quote[1].center)

        def supplied(frame):
            action = self._action(frame, bench, recipe)
            return True if action and action[0] == Option.CAN_START else None

        self._wait(supplied, "补料结果待核实，保留订单。")

    def start(self, bench: str, recipe: str) -> int:
        self._tap_action(bench, recipe, Option.CAN_START)

        def started(frame):
            if self._title(frame) == "特勤处":
                return True
            if self._matches(frame, bench, recipe) and BUSY.intersection(self._texts(frame, ACTION)):
                return True
            return None

        self._wait(started, "未看到生产开始的标志，保留订单。")
        self.back()

        def timer(frame):
            if self._title(frame) == "特勤处":
                value = self._card(frame, bench)
                if value is not None and value > 0:
                    return value
            return None

        return self._wait(timer, "总览未确认新倒计时，保留订单。")
