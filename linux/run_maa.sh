#!/bin/bash
# Linux 一键入口：确保 headless Chrome + START 云游戏页就绪，然后跑 MaaFramework 任务
# 用法：
#   ./linux/run_maa.sh                             # 单轮：进特勤处收菜并制造
#   ./linux/run_maa.sh --loop                      # 无人值守循环（含断流省时长）
#   ./linux/run_maa.sh --task CloudStartEntry      # 仅启动并进入游戏
#   ./linux/run_maa.sh --profit --level all        # 联机最高时薪规划
#   ./linux/run_maa.sh --task BlackSiteProfitLoopEntry --loop
# 说明：非 Windows 平台 maa_runner.py 默认即 controller=linux，无需额外指定。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

VENV="${MAA_VENV:-$ROOT/.venv-linux}"
PY="$VENV/bin/python"
if [ ! -x "$PY" ]; then
  echo "[run_maa] 未找到虚拟环境 $VENV"
  echo "[run_maa] 请先执行：python3 -m venv .venv-linux && .venv-linux/bin/pip install -r requirements-linux.txt"
  exit 1
fi

if [ "$#" -eq 0 ]; then
  set -- --task BlackSiteAutoCraftEntry
fi

exec "$PY" -X utf8 -u maa_runner.py "$@"
