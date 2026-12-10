"""Run bounded workshop passes with a fresh controller after every wait."""

from __future__ import annotations

import sys
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Callable

from agent.iphone_craft import CraftCycle, NeedsAttention, PendingOrders
from agent.iphone_mirroring import run_on_mirror
from agent.profit_service import fetch_best_hourly_plan


@contextmanager
def exclusive_input(path: Path):
    import fcntl

    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise NeedsAttention("另一个 iPhone 操作进程正在运行。") from exc
        yield


def poll(run_once: Callable, interval: int | None, *, sleep: Callable = time.sleep) -> int:
    retry = 10
    while True:
        print(f"\n[iPhone] {datetime.now():%Y-%m-%d %H:%M:%S} 开始检查")
        try:
            states = run_once()
            if interval is None:
                return 0
            retry = 10
            timers = [value + 1 for value in states.values() if value is not None and value > 0]
            delay = min([interval, *timers])
            if 0 in states.values() or None in states.values():
                delay = min(delay, 15)
        except NeedsAttention:
            raise
        except (RuntimeError, OSError) as exc:
            print(f"[iPhone] 本轮暂停，{exc}", file=sys.stderr)
            if interval is None:
                return 1
            delay = min(interval, retry)
            retry = min(60, retry * 2)
        print(f"[iPhone] {delay} 秒后复查，按 Ctrl+C 停止")
        sleep(delay)


def run_iphone(args, root: Path, connect: Callable) -> int:
    live = args.profit and not args.dry_run
    config = root / "config"
    try:
        lock = exclusive_input(config / "iphone.lock") if live or args.iphone_preview else nullcontext()
        with lock:
            pending = PendingOrders(config / "iphone_pending.json") if live else None

            def load_plan():
                try:
                    plan = fetch_best_hourly_plan(level=args.level, top_n=5, save_path=None)
                except Exception as exc:
                    raise RuntimeError(f"获取行情失败，{exc}") from exc
                print(f"[iPhone] 行情时间 {plan['generated_at_text']}，工位等级 {args.level}")
                return plan

            cycle = CraftCycle(load_plan, pending)

            def process(ui):
                if args.iphone_preview:
                    ui.preview(args.iphone_preview, args.iphone_recipe)
                    return {}
                if live:
                    ui.back()
                if args.profit:
                    return cycle.run(ui, dry_run=not live)
                return cycle.scan(ui)

            def run_once():
                return run_on_mirror(connect(args), root / "resource", process)

            if live:
                print("[iPhone] 正式模式，允许领取、使用哈夫币补料和开工，单笔上限为预计材料成本。")
            elif not args.iphone_preview:
                print("[iPhone] 只读模式，禁用输入、窗口激活和主动重连。")
            return poll(run_once, args.keepalive if args.loop else None)
    except KeyboardInterrupt:
        print("[iPhone] 已停止。")
        return 130
    except (NeedsAttention, OSError, ImportError) as exc:
        print(f"[iPhone] {exc}", file=sys.stderr)
        return 1
