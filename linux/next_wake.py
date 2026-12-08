#!/usr/bin/env python3
"""计算下一次需要动作的时间，供 maadf_loop.sh 决定休眠/断流。

读取 agent 每轮写出的 config/bench_state.json：
    {"benches": {"tech": {"status": "crafting", "finish_ts": 1796740963.0}, ...}}

输出一行：`<pending> <wait_seconds>`
    pending=1  表示有工作台空闲/待领取 —— 应立刻再跑一轮
    pending=0  表示都在制造中，wait_seconds 是距最早完工的秒数
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "config" / "bench_state.json"
# 满仓告警：某个工作台的产物领不出来（仓库满）时，agent 会把它记在这里。
# 这种"已完成"是假的——重试也没用，必须等到人工清仓或 stash_full_retry 间隔。
ALERT = ROOT / "config" / "stash_alert.json"
USER_CFG = ROOT / "user_config.yaml"

PENDING_STATUS = {"idle", "completed", "free", "empty", ""}


def _blocked_departments() -> set[str]:
    try:
        data = json.loads(ALERT.read_text(encoding="utf-8"))
        blocked = data.get("blocked_departments") or {}
        return {str(k) for k in blocked}
    except Exception:
        return set()


def _stash_full_retry() -> int:
    try:
        import yaml

        cfg = yaml.safe_load(USER_CFG.read_text(encoding="utf-8")) or {}
        return int(cfg.get("stash_full_retry_interval") or 1800)
    except Exception:
        return 1800


def main() -> int:
    now = time.time()
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        # 没有状态文件（首轮/异常）：立刻开工
        print("1 0")
        return 0

    benches = data.get("benches") or {}
    if not benches:
        print("1 0")
        return 0

    blocked = _blocked_departments()
    retry_interval = _stash_full_retry()

    waits: list[float] = []
    for dep, b in benches.items():
        if not isinstance(b, dict):
            print("1 0")
            return 0
        status = str(b.get("status") or "").strip().lower()
        finish_ts = float(b.get("finish_ts") or 0.0)

        if dep in blocked:
            # 满仓跳过的工作台：等 retry 间隔后再试，且不算"可操作"
            waits.append(float(retry_interval))
            continue

        if status in PENDING_STATUS or finish_ts <= now:
            # 有可做的事（空闲/待领取/已过期）—— 立刻再跑一轮
            print("1 0")
            return 0
        waits.append(finish_ts - now)

    wait = int(min(waits)) if waits else 0
    print(f"0 {max(wait, 0)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
