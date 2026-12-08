#!/bin/bash
# 把无人值守循环装进 crontab（免 sudo，幂等）
#
#   ./linux/install_cron.sh            # 安装/更新
#   ./linux/install_cron.sh --remove   # 卸载
#
# 安装后会追加两个条目：
#   @reboot        开机自启（延迟 120s，等 tailscale/网络就绪）
#   17 * * * *     每小时守护：若实例不在则拉起（flock 保证不重复）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOOP="$ROOT/linux/maadf_loop.sh"
MARK="# >>> MaaDeltaForce-Linux auto-loop >>>"
MARK_END="# <<< MaaDeltaForce-Linux auto-loop <<<"

chmod +x "$LOOP" "$ROOT/linux/run_maa.sh" 2>/dev/null || true

current="$(crontab -l 2>/dev/null || true)"
cleaned="$(printf '%s\n' "$current" | sed "/$(printf '%s' "$MARK" | sed 's/[][\\.^$*/]/\\&/g')/,/$(printf '%s' "$MARK_END" | sed 's/[][\\.^$*/]/\\&/g')/d")"

if [ "${1:-}" = "--remove" ]; then
  printf '%s\n' "$cleaned" | grep -v '^$' | crontab -
  echo "[install_cron] 已移除 MaaDeltaForce 定时条目"
  crontab -l 2>/dev/null | tail -5 || true
  exit 0
fi

block="$MARK
@reboot sleep 120 && $LOOP
17 * * * * $LOOP
$MARK_END"

printf '%s\n%s\n' "$cleaned" "$block" | grep -v '^$' | crontab -
echo "[install_cron] 已安装："
crontab -l | sed -n "/MaaDeltaForce-Linux/,/<<</p"
echo
echo "查看日志： tail -f $ROOT/debug/linux/loop_\$(date +%Y%m%d).log"
echo "手动启动： $LOOP"
echo "停止：     pkill -f maa_runner.py && pkill -f maadf_loop"
