#!/bin/bash
# Linux 无人值守主循环（进程级）。
#
# 为什么不用 `maa_runner.py --loop`：
#   项目自带的 loop 在 CustomAction 内部靠 `context.run_task("EnterBlackSiteEntry")`
#   自己恢复，而这个**嵌套调用在 Linux 上不可靠**（实测反复失败）；顶层调用则稳定
#   （24–42s 进特勤处）。所以这里把循环搬到进程级：每次迭代都是全新进程，
#   入口走顶层任务，天然避开该问题；顺带每次都能重建控制器、校正视口。
#
# 每轮：
#   1) 跑一轮收菜+制造（maa_runner.py --task BlackSiteAutoCraftEntry）
#   2) 读 config/bench_state.json 判断下次该什么时候动
#   3) 有待办 -> 60s 后继续；都在制造中且等待 >= MAA_EXIT_MIN_WAIT -> 断流省时长后休眠
#
# 环境变量：
#   MAA_EXIT_MIN_WAIT  低于该秒数不断流（默认 600，与 user_config 的 cloud_exit_min_wait 一致）
#   MAA_WAKE_LEAD      提前多久唤醒（默认 150，与 cloud_wake_lead_seconds 一致）
#   MAA_VENV           虚拟环境路径
#
# 用法：
#   ./linux/maadf_loop.sh                       # 静态队列模式
#   ./linux/maadf_loop.sh --profit --level all  # 联机最高时薪（推荐）
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1

LOG_DIR="$ROOT/debug/linux"
mkdir -p "$LOG_DIR"
LOCK="$LOG_DIR/maadf_loop.lock"

EXIT_MIN="${MAA_EXIT_MIN_WAIT:-600}"
WAKE_LEAD="${MAA_WAKE_LEAD:-150}"
VENV="${MAA_VENV:-$ROOT/.venv-linux}"
PY="$VENV/bin/python"
# 多账号：每个实例一个 CDP 端口（同一台机器跑第二个号时设成 9223 之类）
CDP_PORT="${MAA_CDP_PORT:-9222}"
# 兜底超时：runner 万一卡死（例如页面停在"时长已用完"），不能让循环跟着挂死
ENTER_TIMEOUT="${MAA_ENTER_TIMEOUT:-1200}"
CRAFT_TIMEOUT="${MAA_CRAFT_TIMEOUT:-2400}"

if [ ! -x "$PY" ]; then
  echo "[maadf_loop] 未找到虚拟环境 $VENV"
  exit 1
fi

# 单实例：避免 cron 与手动启动叠加成多个 runner
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "[maadf_loop] 已有实例在运行，退出"
  exit 0
fi

find "$LOG_DIR" -name 'loop_*.log' -mtime +7 -delete 2>/dev/null || true
LOG="$LOG_DIR/loop_$(date +%Y%m%d).log"
log() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }

# 循环参数：默认利润模式；命令行传入则以传入为准
if [ "$#" -gt 0 ]; then
  RUNNER_ARGS=("$@")
else
  RUNNER_ARGS=(--profit --level all)
fi

log "启动：maa_runner.py --cdp-port ${CDP_PORT} --task BlackSiteAutoCraftEntry ${RUNNER_ARGS[*]}"

while true; do
  # 停机窗口：config/hold_until 里写一个 epoch 秒（或 `date +%s -d '...'` 的结果），
  # 在此之前不登录云游戏（重启后 cron @reboot / 每小时守护都会先看这个文件）。
  HOLD_FILE="$ROOT/config/hold_until"
  if [ -f "$HOLD_FILE" ]; then
    hold_val="$(tr -dc '0-9' < "$HOLD_FILE" 2>/dev/null | head -c 19)"
    if [ -n "$hold_val" ]; then
      now_s=$(date +%s)
      if [ "$hold_val" -gt "$now_s" ]; then
        mins=$(( (hold_val - now_s) / 60 ))
        log "hold_until 生效：${mins} 分钟后（$(date -d "@$hold_val" '+%F %T')）才开始，期间不登录云游戏"
        while [ "$(date +%s)" -lt "$hold_val" ]; do
          sleep 30 9>&-
        done
        log "hold 窗口结束，开始新一轮"
      else
        rm -f "$HOLD_FILE"
        log "hold_until 已过期，已清理"
      fi
    fi
  fi

  # 云游戏软解/硬解之外的浏览器开销，优先级让给 OCR
  for p in $(pgrep -f "remote-debugging-port=$CDP_PORT" 2>/dev/null); do
    renice -n 19 -p "$p" >/dev/null 2>&1 || true
  done

  log "—— 新一轮 ——"
  # 先用**顶层任务**确保在特勤处：CustomAction 内部嵌套的 run_task 在 Linux 上不可靠，
  # 而顶层调用稳定（已在特勤处时会立刻命中 BlackSiteCraftPageReady 快速返回）。
  timeout "$ENTER_TIMEOUT" "$PY" -X utf8 -u maa_runner.py --cdp-port "$CDP_PORT" --task EnterBlackSiteEntry >>"$LOG" 2>&1 9>&-
  enter_code=$?
  log "EnterBlackSiteEntry 退出 code=$enter_code"
  if [ "$enter_code" -ne 0 ]; then
    # 云平台空闲踢人后会话会"冻结"（画面停帧、点击不转发）：
    # 先做冻结自愈（断流 + 重建会话），再重试一次进入。
    log "进入失败，尝试会话冻结自愈..."
    "$PY" -X utf8 "$ROOT/linux/launch_cloud_linux.py" --port "$CDP_PORT" --recover-frozen >>"$LOG" 2>&1 9>&- || true
    sleep 5
    timeout "$ENTER_TIMEOUT" "$PY" -X utf8 -u maa_runner.py --cdp-port "$CDP_PORT" --task EnterBlackSiteEntry >>"$LOG" 2>&1 9>&-
    log "EnterBlackSiteEntry 重试退出 code=$?"
  fi

  timeout "$CRAFT_TIMEOUT" "$PY" -X utf8 -u maa_runner.py --cdp-port "$CDP_PORT" --task BlackSiteAutoCraftEntry "${RUNNER_ARGS[@]}" >>"$LOG" 2>&1 9>&-
  code=$?
  log "runner 退出 code=$code"

  # 云游戏时长记账（此刻会话仍在线，侧边栏能读到「剩余时长」）
  "$PY" -X utf8 "$ROOT/linux/cloud_time.py" --port "$CDP_PORT" >>"$LOG" 2>&1 9>&- || log "时长记账失败（忽略）"

  read -r pending wait_s < <("$PY" "$ROOT/linux/next_wake.py" 2>/dev/null || echo "1 0")
  pending=${pending:-1}
  wait_s=${wait_s:-0}

  if [ "$pending" = "1" ]; then
    # 连续 pending 时退避：正常"该收了"一轮就变 0；若一直 pending 说明卡住
    # （例如所有候选都 price=None / 买不到），不能每 60s 烧一轮云游戏时长。
    PASS_FILE="$ROOT/config/pending_count"
    cnt=$(cat "$PASS_FILE" 2>/dev/null || echo 0)
    case "$cnt" in ''|*[!0-9]*) cnt=0;; esac
    cnt=$(( cnt + 1 ))
    echo "$cnt" > "$PASS_FILE"
    if [ "$cnt" -le 1 ]; then
      wait_s=60
    elif [ "$cnt" -le 3 ]; then
      wait_s=300
    else
      wait_s=1800
    fi
    log "有工作台可操作（空闲/待领取），${wait_s}s 后再来一轮（连续 pending 第 ${cnt} 次）"
    sleep "$wait_s"
    continue
  fi
  echo 0 > "$ROOT/config/pending_count" 2>/dev/null || true

  if [ "$wait_s" -le 0 ]; then
    log "剩余时间异常（${wait_s}s），30s 后重试"
    sleep 30
    continue
  fi

  if [ "$wait_s" -ge "$EXIT_MIN" ]; then
    log "距下次收菜 ${wait_s}s ≥ ${EXIT_MIN}s，自动退出云游戏以节省时长"
    "$PY" -X utf8 "$ROOT/linux/launch_cloud_linux.py" --stop >>"$LOG" 2>&1 || true
    sleep_for=$(( wait_s - WAKE_LEAD ))
    [ "$sleep_for" -lt 30 ] && sleep_for=30
  else
    log "距下次收菜 ${wait_s}s < ${EXIT_MIN}s，保持在线等待"
    sleep_for=$wait_s
  fi

  log "休眠 ${sleep_for}s（预计 $(date -d "+${sleep_for} seconds" '+%F %T') 唤醒）"
  slept=0
  while [ "$slept" -lt "$sleep_for" ]; do
    sleep 30 9>&-
    slept=$(( slept + 30 ))
  done
  log "唤醒，重新上线"
done
