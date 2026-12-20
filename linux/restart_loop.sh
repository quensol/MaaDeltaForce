#!/bin/bash
# 重启无人值守循环（改完 linux/ 下的脚本后必须执行，否则运行中的循环仍用旧代码）
#
# bash 在进入 while 循环时就把循环体解析掉了，之后修改 maadf_loop.sh 不会生效。
# 这个脚本负责：停旧循环 -> 结束残留 runner/会话 -> 启动新循环。
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1

VENV="${MAA_VENV:-$ROOT/.venv-linux}"
PY="$VENV/bin/python"
CDP_PORT="${MAA_CDP_PORT:-9222}"
LOOP="${MAA_LOOP_ENTRY:-$ROOT/linux/maadf_loop.sh}"

echo "[restart] 停止旧循环..."
pkill -TERM -f "linux/maadf_loop.sh" 2>/dev/null
sleep 3
if pgrep -f "linux/maadf_loop.sh" > /dev/null; then
  sleep 4
  pkill -KILL -f "linux/maadf_loop.sh" 2>/dev/null
  sleep 1
fi

echo "[restart] 清掉残留 runner（端口 $CDP_PORT）..."
for p in $(pgrep -f "cdp-port $CDP_PORT" 2>/dev/null); do
  kill -TERM "$p" 2>/dev/null
done
sleep 2

echo "[restart] 结束云游戏会话（停止计费）..."
"$PY" -X utf8 "$ROOT/linux/launch_cloud_linux.py" --port "$CDP_PORT" --stop 2>&1 | tail -1 || true

echo "[restart] 启动新循环..."
setsid nohup bash "$LOOP" > /tmp/loop_live.log 2>&1 < /dev/null &
sleep 6
tail -3 /tmp/loop_live.log
ps -ef | grep '[m]aadf_loop' | head -2
echo "[restart] 完成（日志： tail -f debug/linux/loop_$(date +%Y%m%d).log）"
