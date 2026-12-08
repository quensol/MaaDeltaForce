from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
SHELL_DIR = BASE_DIR / "cloud-shell"
SHELL_EXE = SHELL_DIR / "maaend-cloud.exe"
DEFAULT_INJECT = SHELL_DIR / "start_inject.js"

ENV_PROFILES = {
    "prod": {
        "title": "DeltaForce CloudShell",
        "user_data_dir": SHELL_DIR / "cache" / "start-qq" / "WebView2",
        "debug_port": 0,
        "url": "https://start.qq.com/game/special-all/?ADTAG=10000000#/game/600185?pass=1",
    },
    "dev": {
        "title": "DeltaForce CloudShell [DEV]",
        "user_data_dir": SHELL_DIR / "cache" / "dev" / "WebView2",
        "debug_port": 9229,
        "url": "https://start.qq.com/game/special-all/?ADTAG=10000000#/game/600185?pass=1",
    },
}


def seed_dev_profile_if_needed(dev_dir: Path, prod_dir: Path, fresh: bool = False) -> None:
    """首次启动 dev 环境时，从 prod 克隆一份独立登录缓存，既免重登又完全隔离后续读写。"""
    if fresh or dev_dir.exists() or not prod_dir.exists():
        return
    print(f"[DEV] 首次初始化隔离缓存，正在从 prod 复制登录态: {prod_dir} -> {dev_dir}")
    dev_dir.parent.mkdir(parents=True, exist_ok=True)
    ignore = shutil.ignore_patterns("LOCK", "Singleton*", "*.tmp", "Crashpad*")
    try:
        shutil.copytree(prod_dir, dev_dir, ignore=ignore, dirs_exist_ok=True)
        print("[DEV] 隔离缓存复制完成（后续读写与 prod 完全独立）")
    except Exception as exc:
        print(f"[DEV] 复制 prod 缓存时部分文件被跳过（不影响启动）: {exc}")


def build_command(args: argparse.Namespace) -> list[str]:
    if not SHELL_EXE.is_file():
        raise FileNotFoundError(f"未找到外壳程序: {SHELL_EXE}")

    profile = ENV_PROFILES[args.env]
    url = args.url or profile["url"]
    title = args.title or profile["title"]
    debug_port = args.debug_port if args.debug_port is not None else profile["debug_port"]
    user_data_dir = Path(args.user_data_dir).resolve() if args.user_data_dir else profile["user_data_dir"].resolve()

    if args.env == "dev" and not args.user_data_dir:
        seed_dev_profile_if_needed(
            user_data_dir,
            ENV_PROFILES["prod"]["user_data_dir"].resolve(),
            fresh=args.fresh_profile,
        )

    user_data_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(SHELL_EXE),
        "--url",
        url,
        "--title",
        title,
        "--width",
        str(args.width),
        "--height",
        str(args.height),
        "--user-data-dir",
        str(user_data_dir),
    ]

    if args.inject and not args.no_inject:
        inject_path = Path(args.inject).resolve()
        if not inject_path.is_file():
            raise FileNotFoundError(f"未找到注入脚本: {inject_path}")
        cmd.extend(["--inject", str(inject_path)])

    if debug_port > 0:
        cmd.extend(["--debug-port", str(debug_port)])

    if args.devtools:
        cmd.append("--devtools")

    return cmd


def find_shell_window(title: str) -> int | None:
    import win32gui

    matches: list[int] = []

    def visit(hwnd: int, _param: object) -> None:
        if win32gui.GetClassName(hwnd) == "MaaEnd.CloudShell" and win32gui.GetWindowText(hwnd) == title:
            matches.append(hwnd)

    win32gui.EnumWindows(visit, None)
    return matches[0] if matches else None


def wait_for_shell_window(proc: subprocess.Popen, title: str, timeout: float = 25.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        hwnd = find_shell_window(title)
        if hwnd is not None:
            return hwnd
        code = proc.poll()
        if code is not None:
            raise RuntimeError(f"云游戏外壳在窗口就绪前退出 (exit={code})，请检查 WebView2 Runtime 是否安装完整")
        time.sleep(0.25)
    raise RuntimeError("云游戏外壳进程已启动，但 25 秒内未找到窗口，请检查 WebView2 Runtime 和安全软件拦截记录")


def main() -> int:
    parser = argparse.ArgumentParser(description="启动 DeltaForceSS 云游戏套壳浏览器（支持 prod / dev 环境隔离）")
    parser.add_argument("--env", choices=["prod", "dev"], default="prod", help="运行环境：prod=生产(无调试端口), dev=开发(开启 CDP 9229 + 独立缓存)")
    parser.add_argument("--url", default="", help="目标网址（留空则使用当前环境默认值）")
    parser.add_argument("--title", default="", help="窗口标题（留空则按环境自动区分）")
    parser.add_argument("--width", type=int, default=1280, help="客户区宽度 (默认: 1280)")
    parser.add_argument("--height", type=int, default=720, help="客户区高度 (默认: 720)")
    parser.add_argument("--user-data-dir", default="", help="自定义 WebView2 用户数据目录")
    parser.add_argument("--fresh-profile", action="store_true", help="dev 环境下不从 prod 复制登录态，使用全新空白缓存")
    parser.add_argument(
        "--inject",
        default=str(DEFAULT_INJECT),
        help=f"自定义注入 JS 路径 (默认: {DEFAULT_INJECT})",
    )
    parser.add_argument("--no-inject", action="store_true", help="不传 --inject（使用外壳默认脚本）")
    parser.add_argument("--debug-port", type=int, default=None, help="覆盖远程调试端口（prod 默认 0，dev 默认 9229）")
    parser.add_argument("--devtools", action="store_true", help="启动时打开 DevTools")
    parser.add_argument("--wait", action="store_true", help="阻塞等待外壳窗口关闭后再退出")
    parser.add_argument("--reuse-existing", action="store_true", help="复用当前环境已打开的默认外壳窗口")
    args = parser.parse_args()

    cmd = build_command(args)
    title = args.title or ENV_PROFILES[args.env]["title"]
    existing = find_shell_window(title) if args.reuse_existing else None
    if existing is not None:
        print(f"[{args.env.upper()}] 已复用云游戏外壳窗口 (HWND={existing})")
        if args.wait:
            while find_shell_window(title) is not None:
                time.sleep(0.25)
        return 0
    print(f"[{args.env.upper()}] 启动命令:", subprocess.list2cmdline(cmd))

    proc = subprocess.Popen(cmd, cwd=str(SHELL_DIR))
    try:
        hwnd = wait_for_shell_window(proc, title)
    except RuntimeError as exc:
        print(f"[{args.env.upper()}] 启动失败: {exc}", file=sys.stderr)
        return 1
    print(f"[{args.env.upper()}] 云游戏外壳窗口已就绪 (PID={proc.pid}, HWND={hwnd})")

    if args.wait:
        return proc.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
