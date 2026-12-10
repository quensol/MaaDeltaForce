#!/bin/zsh
set -eu
cd -- "$(dirname -- "$0")"
python_bin=.venv/bin/python
if [[ ! -x "$python_bin" ]]; then
    python_bin=python3
fi

if (( $# == 0 )); then
    print '1  只读检查工位和行情（默认）'
    print '2  正式运行，允许前台点击、重连镜像、领取、使用哈夫币补料并开工'
    read -r 'choice?请选择模式 [1] ' || exit 1
    case "$choice" in
        ""|1) set -- --dry-run ;;
        2) set -- --live ;;
        *) print -u2 '未选择有效模式，已退出。'; exit 2 ;;
    esac
fi
mode=()
case "$1" in
    --dry-run) mode=(--dry-run) ;;
    --live) ;;
    *) print -u2 '用法：start_iphone.command --dry-run 或 --live [--level 3] [--keepalive 180]'; exit 2 ;;
esac
shift
level=3
interval=180
while (( $# )); do
    if (( $# < 2 )); then
        print -u2 "缺少参数值 $1"
        exit 2
    fi
    case "$1" in
        --level) level=$2 ;;
        --keepalive) interval=$2 ;;
        *) print -u2 "未知选项 $1"; exit 2 ;;
    esac
    shift 2
done

exec "$python_bin" -X utf8 -u maa_runner.py --controller iphone --profit --loop \
    --level "$level" --keepalive "$interval" "$mode[@]"
