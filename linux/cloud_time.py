#!/home/zhouweirun/MaaDeltaForce/.venv-linux/bin/python
"""读取云游戏「剩余时长」并记账，供长期运维监控用量。

做法：会话在线时按 Shift+Tab 打开侧边栏，读出「剩余时长：X小时Y分钟」，
写入 config/cloud_time.csv，并按阈值告警（默认低于 60 分钟）。

用法：
    .venv-linux/bin/python linux/cloud_time.py            # 读一次并记账
    .venv-linux/bin/python linux/cloud_time.py --show     # 只看最近记录

注意：必须在**云游戏会话在线时**调用（会话断了就没有侧边栏可读）。
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSV_PATH = ROOT / "config" / "cloud_time.csv"
STATE_PATH = ROOT / "config" / "cloud_time_alert.json"
DEFAULT_WARN_MIN = 60

sys.path.insert(0, str(ROOT))

TEXT_JS = "(() => (document.body && document.body.innerText || '').replace(/\\s+/g, ' '))()"


def _parse_remaining(text: str) -> int | None:
    m = re.search(r"剩余时长[：:]\s*(?:([0-9]+)\s*小时)?\s*(?:([0-9]+)\s*分钟)?", text)
    if not m or (m.group(1) is None and m.group(2) is None):
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    return hours * 60 + minutes


def _shift_tab(send) -> None:
    seq = [
        ("rawKeyDown", 16, "Shift", "ShiftLeft", 8),
        ("rawKeyDown", 9, "Tab", "Tab", 8),
        ("keyUp", 9, "Tab", "Tab", 8),
        ("keyUp", 16, "Shift", "ShiftLeft", 0),
    ]
    for typ, vk, key, code, mod in seq:
        send("Input.dispatchKeyEvent", {
            "type": typ, "modifiers": mod,
            "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk,
            "key": key, "code": code,
        })
        time.sleep(0.08)


def read_remaining(port: int = 9222, attempts: int = 3) -> int | None:
    """读侧边栏「剩余时长」。多次尝试（侧边栏可能是开着的/动画未稳）。"""
    from linux.launch_cloud_linux import PageClient, read_state

    client = PageClient(port).connect()
    try:
        for i in range(attempts):
            st = read_state(client)
            _shift_tab(client.send)          # 切换侧边栏
            time.sleep(2.2)
            text = client.eval(TEXT_JS) or ""
            remaining = _parse_remaining(text)
            if remaining is None:
                # 侧边栏可能停在「通用设置」等子页（文本里有全屏开关/音量设置但没有
                # 「剩余时长」），ESC 退不回去 —— 直接重载页面把玩家 UI 状态重置。
                print("[CloudTime] 侧边栏不在主页，重载页面重置 UI 后重试...", flush=True)
                client.send("Page.reload", {})
                time.sleep(8.0)
                _shift_tab(client.send)
                time.sleep(2.2)
                text = client.eval(TEXT_JS) or ""
                remaining = _parse_remaining(text)
            if remaining is not None:
                _shift_tab(client.send)      # 关掉侧边栏
                time.sleep(0.6)
                return remaining
            # 没读到：打一条文本片段，便于判断是"没打开"还是"不在这一屏"
            print(f"[CloudTime] 第 {i + 1} 次未读到 | state={st.get('state')} "
                  f"| text={(text[:60] or '(空)')!r}", flush=True)
            time.sleep(1.0)
        return None
    finally:
        client.close()


def record(remaining: int, warn_min: int) -> None:
    now = datetime.now()
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    new_file = not CSV_PATH.is_file()
    prev = None
    if not new_file:
        try:
            with CSV_PATH.open("r", encoding="utf-8", newline="") as f:
                rows = list(csv.reader(f))
            if len(rows) > 1:
                prev = int(rows[-1][1])
        except Exception:
            prev = None

    with CSV_PATH.open("a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["timestamp", "remaining_minutes", "consumed_since_last_minutes"])
        consumed = (prev - remaining) if prev is not None else ""
        w.writerow([now.isoformat(timespec="seconds"), remaining, consumed])

    line = f"[CloudTime] 剩余 {remaining // 60}小时{remaining % 60}分钟"
    if prev is not None:
        line += f"（较上次消耗 {prev - remaining} 分钟）"
    print(line, flush=True)

    if remaining <= warn_min:
        msg = f"云游戏时长告急：仅剩 {remaining // 60}小时{remaining % 60}分钟"
        print(f"[CloudTime] ⚠️ {msg}", flush=True)
        try:
            STATE_PATH.write_text(
                json.dumps({"updated_at": now.isoformat(timespec="seconds"),
                            "remaining_minutes": remaining, "message": msg},
                           ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass


def show() -> None:
    if not CSV_PATH.is_file():
        print("暂无记录")
        return
    with CSV_PATH.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    head = rows[0]
    data = rows[1:]
    print("\t".join(head))
    for r in data[-12:]:
        print("\t".join(r))
    if len(data) >= 2:
        first, last = int(data[0][1]), int(data[-1][1])
        print(f"\n记录区间内共消耗 {first - last} 分钟 / {len(data)} 次采样")


def main() -> int:
    ap = argparse.ArgumentParser(description="读取并记录云游戏剩余时长")
    ap.add_argument("--port", type=int, default=9222)
    ap.add_argument("--warn-min", type=int,
                    default=int(__import__("os").environ.get("MAA_CLOUD_TIME_WARN_MIN",
                                                              DEFAULT_WARN_MIN)))
    ap.add_argument("--show", action="store_true")
    args = ap.parse_args()

    if args.show:
        show()
        return 0

    remaining = read_remaining(args.port)
    if remaining is None:
        print("[CloudTime] 未读到剩余时长（会话可能未在线 / 侧边栏未响应）")
        return 1
    record(remaining, args.warn_min)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
