"""CLI adapter for the iPhone Mirroring controller."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Callable

from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent.craft_service import DEPARTMENTS
from agent.profit_service import fetch_best_hourly_plan, print_profit_plan


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--iphone-preview", choices=DEPARTMENTS, help="从手游特勤处总览点进指定工位")
    parser.add_argument("--iphone-recipe", help="查找并预览工位中的指定配方（完整名称）")


def validate(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.iphone_recipe and not args.iphone_preview:
        parser.error("--iphone-recipe 需要 --iphone-preview")
    if args.iphone_preview and args.controller != "iphone":
        parser.error("--iphone-preview 需要 --controller iphone")
    if args.controller != "iphone":
        return
    if args.task in ("BlackSiteProfitCraftEntry", "BlackSiteProfitLoopEntry"):
        args.profit = True
        args.loop = args.loop or args.task == "BlackSiteProfitLoopEntry"
    elif args.task == "BlackSiteFetchProfitsEntry":
        if args.iphone_preview or args.test_image:
            parser.error("iPhone 行情查询不能与游戏预览或截图测试同时使用")
    elif args.task != "BlackSiteAutoCraftEntry":
        parser.error("iPhone 镜像仅支持工位识别、预览、收益查询和收益制造")
    if args.sync_user_config or args.level not in ("all", "1", "2", "3"):
        parser.error("iPhone 不同步用户配置，--level 支持 all / 1 / 2 / 3")
    if args.loop and args.keepalive <= 0:
        parser.error("--keepalive 必须大于 0")
    if args.iphone_preview and (args.test_image or args.dry_run):
        parser.error("--iphone-preview 需要可操作的实时 iPhone 镜像")
    if (args.iphone_preview or args.test_image) and (args.loop or args.profit):
        parser.error("iPhone 预览或静态截图不能与循环或联机制造同时使用")


def create_controller(args: argparse.Namespace | None = None):
    from agent.iphone_mirroring import create_mirror_controller

    if args is None:
        return create_mirror_controller()
    live = args.profit and not args.dry_run
    return create_mirror_controller(
        interactive=live or (bool(args.iphone_preview) and not args.dry_run),
        reconnect=live and not args.no_auto_launch,
    )


def run_profit_report(level: str, refresh_interval: int | None) -> int:
    try:
        while True:
            try:
                plan = fetch_best_hourly_plan(level=level)
                print_profit_plan(plan)
            except Exception as exc:
                print(f"[ProfitPlan] 本轮行情获取失败: {exc}", file=sys.stderr)
                if refresh_interval is None:
                    return 1

            if refresh_interval is None:
                return 0
            print(f"[ProfitPlan] {refresh_interval} 秒后刷新，按 Ctrl+C 停止")
            time.sleep(refresh_interval)
    except KeyboardInterrupt:
        return 130


def run(args: argparse.Namespace, root: Path, connect: Callable) -> int:
    if args.task == "BlackSiteFetchProfitsEntry":
        return run_profit_report(args.level, args.keepalive if args.loop else None)

    from agent.iphone_runner import run_iphone

    log_dir = root / "debug" / args.env
    log_dir.mkdir(parents=True, exist_ok=True)
    try:
        Toolkit.init_option(str(root))
    except (FileNotFoundError, OSError) as exc:
        print(f"[iPhone] 无法加载 MaaFramework，请检查 Python 环境和 requirements.txt。{exc}", file=sys.stderr)
        return 1
    Tasker.set_log_dir(str(log_dir))
    Tasker.set_save_draw(False)
    Tasker.set_save_on_error(False)
    return run_iphone(args, root, connect)
