#!/usr/bin/env python3
"""计算下一次需要动作的时间，供 maadf_loop.sh 决定休眠/断流。

读取 agent 每轮写出的 config/bench_state.json：
    {"benches": {"tech": {"status": "crafting", "finish_ts": 1796740963.0}, ...}}

输出一行：`<pending> <wait_seconds>`
    pending=1  表示现在就该跑一轮
    pending=0  表示都在制造中，wait_seconds 是距"该收一次"的秒数

收菜节奏（避免"一完工就上线"的机器人感）：
    默认只看**门控部门**（工作台=子弹、防具台=护甲）—— 等到这两个都完工，
    才上线统一领取并补造一次。这样节奏大约是 8 小时一次。
    可用 user_config.yaml 的 collect_gate_departments 或环境变量
    MAA_COLLECT_GATES 覆盖（例如 "work,armor" 或 "all"）。

    非门控部门（技术中心/制药台）即使先完工也不触发上线，会等下一次统一收菜时
    一起领取 —— 这正是不想频繁上线要的取舍。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "config" / "bench_state.json"
# 满仓告警：某个工作台的产物领不出来（仓库满）时，agent 会把它记在这里。
# 这种"已完成"是假的——重试也没用，必须等到人工清仓或 stash_full_retry 间隔。
ALERT = ROOT / "config" / "stash_alert.json"
USER_CFG = ROOT / "user_config.yaml"

PENDING_STATUS = {"idle", "completed", "free", "empty", ""}
CRAFTING_STATUS = {"crafting"}
DEFAULT_GATES = ("work", "armor")  # 子弹 / 护甲


def _blocked_departments() -> set[str]:
    try:
        data = json.loads(ALERT.read_text(encoding="utf-8"))
        blocked = data.get("blocked_departments") or {}
        return {str(k) for k in blocked}
    except Exception:
        return set()


def _user_cfg() -> dict:
    try:
        import yaml

        return yaml.safe_load(USER_CFG.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def _gate_departments(benches: dict) -> list[str]:
    """决定"什么时候收一次"的门控部门。"""
    raw = os.environ.get("MAA_COLLECT_GATES")
    gates: list[str] = []
    if raw:
        gates = [g.strip() for g in raw.split(",") if g.strip()]
    else:
        cfg_gates = _user_cfg().get("collect_gate_departments")
        if isinstance(cfg_gates, (list, tuple)) and cfg_gates:
            gates = [str(g).strip() for g in cfg_gates]
    if not gates:
        gates = list(DEFAULT_GATES)
    if any(g.lower() == "all" for g in gates):
        gates = list(benches)
    selected = [g for g in gates if g in benches]
    # 配置里写了不存在的部门时，退回全部（宁可多收一次也不要卡死不动作）
    return selected or list(benches)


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
    retry_interval = int(_user_cfg().get("stash_full_retry_interval") or 1800)

    def bench_wait(dep: str) -> float | None:
        """返回该台还要多少秒完工；0/负数表示现在就绪。"""
        b = benches.get(dep) or {}
        status = str(b.get("status") or "").strip().lower()
        finish_ts = float(b.get("finish_ts") or 0.0)
        if status in PENDING_STATUS or finish_ts <= now:
            return 0.0
        return finish_ts - now

    # 全都在满仓阻塞或全都没有在制造 -> 立刻动作（否则会长时间空转）
    active = [d for d, b in benches.items()
              if str((b or {}).get("status") or "").strip().lower() in CRAFTING_STATUS
              and d not in blocked]
    if not active:
        print("1 0")
        return 0

    gates = _gate_departments(benches)
    waits: list[float] = []
    for dep in gates:
        if dep in blocked:
            # 满仓跳过的台：等 retry 间隔再试，且不算"可以收"
            waits.append(float(retry_interval))
            continue
        w = bench_wait(dep)
        if w is None or w <= 0:
            # 门控台已就绪（待领取/空闲）—— 现在就去收一次
            print("1 0")
            return 0
        waits.append(w)

    # 等最后一个门控台完工（"子弹和护甲都好了再收"）
    wait = int(max(waits)) if waits else retry_interval
    print(f"0 {max(wait, 0)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
