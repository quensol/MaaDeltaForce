"""Linux 版云游戏外壳启动器（替代 Windows 的 WebView2 外壳 maaend-cloud.exe）。

设计要点
--------
1. 用 **headless Chrome（含 H.264 私有编解码）** 承载 START 网页版云游戏；
   开源 Chromium 不带 H.264，会导致云游戏黑屏，故优先选用 google-chrome / microsoft-edge。
2. `--window-size=1280,863` 在 headless=new 下得到的 `innerWidth x innerHeight` 恰为
   **1280x720**，与项目资源包（`resource/pipeline/*.json`）里所有 ROI / 坐标标定一致。
   UA 也通过 `--user-agent` 在启动时固定，避免每次导航后用 CDP 重新覆盖。
3. 登录态保存在 `cloud-shell/cache/linux-chrome`（与 Windows 版 cache 目录同构），
   首次扫码后勾选「下次自动登录」即可长期免扫码。
4. 对外只暴露 `ensure_cloud()`：确保 CDP 可用 + 页面停在 START 云游戏页，
   之后交给 `CdpCloudController` 与 Pipeline 接管。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import websocket

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_URL = "https://start.qq.com/game/special-all/?ADTAG=10000000#/game/600185?pass=1"
DEFAULT_PORT = 9222
# headless=new 下 innerHeight = windowHeight - 143，取 863 得到 1280x720 视口
WINDOW_SIZE = "1280,863"
DEFAULT_PROFILE = PROJECT_ROOT / "cloud-shell" / "cache" / "linux-chrome"
DEBUG_DIR = PROJECT_ROOT / "debug" / "linux"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)

# 含 H.264/AAC 私有编解码的浏览器优先
CHROME_CANDIDATES = (
    os.environ.get("MAA_CHROME", ""),
    str(Path.home() / "maa-probe" / "chrome-root" / "opt" / "google" / "chrome" / "chrome"),
    "/opt/google/chrome/chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/usr/bin/microsoft-edge-stable",
    "/usr/bin/microsoft-edge",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
)


# 注入到每个新文档的脚本（移植自项目 Windows 侧的 start_inject.js 思路）：
# 1. window.open / target=_blank 统一在当前标签打开 —— 否则退游后播放器会新开一个
#    /pre-playing/ 标签页，导致 CDP 抓到错误的 page、视口尺寸也不一样。
# 2. 拦截 requestPointerLock —— 播放器进入 pointer lock 后，绝对坐标的 mousedown
#    会被其内部逻辑丢弃（`if (Cr()) return`），表现为"能 hover 但点不中"。
INJECT_JS = r"""
(() => {
  if (window.__maadfInjected) return;
  window.__maadfInjected = true;

  const nav = (url) => {
    if (!url || typeof url !== 'string') return;
    const t = url.trim();
    if (!t || t === 'about:blank' || t.startsWith('javascript:')) return;
    window.location.assign(t);
  };

  const rawOpen = window.open;
  window.open = function (url) {
    if (url) nav(String(url));
    return {
      closed: false, opener: window, focus() {}, blur() {}, close() {},
      get location() { return { href: window.location.href, assign: nav, replace: nav }; },
      set location(v) { nav(String(v)); },
    };
  };
  try { window.open.__maadfPatched = true; } catch (e) {}

  document.addEventListener('click', (ev) => {
    const a = ev.target && ev.target.closest ? ev.target.closest('a[href]') : null;
    if (!a) return;
    const tg = (a.getAttribute('target') || '').toLowerCase();
    if (tg === '_blank' || tg === '_new') {
      ev.preventDefault();
      nav(a.href);
    }
  }, true);

  try {
    Element.prototype.requestPointerLock = function () {
      return Promise.reject(new DOMException('pointer lock disabled for automation', 'NotAllowedError'));
    };
    Object.defineProperty(document, 'pointerLockElement', { get: () => null, configurable: true });
  } catch (e) {}
})();
"""

VIEWPORT_W = 1280
VIEWPORT_H = 720

LOGIN_KEYS = ("扫码登录", "快捷登录", "微信登录", "QQ登录")
START_HOME_KEYS = ("生涯", "客户端下载", "启动")
STARTING_KEYS = ("排队", "预计等待", "正在启动", "正在分配", "正在加载", "加载游戏", "正在连接", "正在登录", "启动中")
LOBBY_KEYS = ("开始游戏", "特勤处", "烽火地带", "全面战场", "黑潮爆破")


# ---------------------------------------------------------------- 基础工具


def find_chrome_binary(explicit: str = "") -> Path:
    for cand in ((explicit,) + CHROME_CANDIDATES):
        if not cand:
            continue
        path = Path(cand).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return path
    raise FileNotFoundError(
        "未找到可用的 Chrome/Edge。请安装 google-chrome 或 microsoft-edge，"
        "或用 --chrome 指定路径、设置环境变量 MAA_CHROME。"
    )


def _http_json(port: int, path: str, timeout: float = 3.0) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    raw = opener.open(f"http://127.0.0.1:{port}{path}", timeout=timeout).read().decode("utf-8")
    return json.loads(raw)


def is_cdp_ready(port: int) -> bool:
    try:
        _http_json(port, "/json/version", timeout=1.5)
        return True
    except Exception:
        return False


def pick_page(port: int) -> dict[str, Any] | None:
    try:
        targets = _http_json(port, "/json/list")
    except Exception:
        return None
    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not pages:
        return None
    # 优先「游戏页」，其次任意 start.qq.com 页，最后第一个
    game = [p for p in pages if "start.qq.com" in (p.get("url") or "")
            and "pre-playing" not in (p.get("url") or "")]
    if game:
        return game[0]
    return next((p for p in pages if "start.qq.com" in (p.get("url") or "")), pages[0])


class PageClient:
    """极简 CDP 客户端（仅启动器自用；自动化由 cdp_controller 负责）。"""

    def __init__(self, port: int, timeout: float = 20.0) -> None:
        self.port = int(port)
        self.timeout = float(timeout)
        self._ws: websocket.WebSocket | None = None
        self._id = 0

    def connect(self) -> "PageClient":
        page = pick_page(self.port)
        if not page:
            raise RuntimeError(f"127.0.0.1:{self.port} 上没有可调试的页面")
        self._ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=self.timeout)
        return self

    def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._ws is None:
            raise RuntimeError("CDP 尚未连接")
        self._id += 1
        rid = self._id
        payload: dict[str, Any] = {"id": rid, "method": method}
        if params:
            payload["params"] = params
        self._ws.send(json.dumps(payload))
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            msg = json.loads(self._ws.recv())
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} 失败: {msg['error']}")
                return msg.get("result", {})
        raise TimeoutError(f"CDP {method} 超时")

    def eval(self, expr: str) -> Any:
        res = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        return res.get("result", {}).get("value")

    def navigate(self, url: str) -> None:
        self.send("Page.navigate", {"url": url})

    def screenshot_bytes(self) -> bytes:
        res = self.send("Page.captureScreenshot", {"format": "png"})
        return base64.b64decode(res["data"])

    def screenshot(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.screenshot_bytes())
        return path

    def close(self) -> None:
        try:
            if self._ws is not None:
                self._ws.close()
        except Exception:
            pass
        self._ws = None

    def install_inject(self) -> None:
        """注册注入脚本（对后续导航生效）并立即在当前文档执行一次。"""
        try:
            self.send("Page.addScriptToEvaluateOnNewDocument", {"source": INJECT_JS})
        except Exception:
            pass
        try:
            self.send("Runtime.evaluate", {"expression": INJECT_JS})
        except Exception:
            pass

    def force_viewport(self) -> tuple[int, int]:
        """强制 1280x720 视口（Pipeline ROI 的标定基准）。导航后需要重新调用。"""
        try:
            self.send("Emulation.setDeviceMetricsOverride", {
                "width": VIEWPORT_W, "height": VIEWPORT_H,
                "deviceScaleFactor": 1, "mobile": False,
            })
        except Exception:
            pass
        try:
            raw = self.eval("JSON.stringify([innerWidth, innerHeight])")
            w, h = json.loads(raw)
            return int(w), int(h)
        except Exception:
            return (0, 0)


STATE_JS = r"""
(() => {
  const v = document.querySelector('video');
  const t = (document.body && document.body.innerText || '').replace(/\s+/g, ' ');
  return JSON.stringify({
    url: location.href,
    title: document.title,
    visibility: document.visibilityState,
    vw: innerWidth, vh: innerHeight,
    video: v ? { w: v.videoWidth, h: v.videoHeight, t: +v.currentTime.toFixed(2), paused: v.paused } : null,
    text: t.slice(0, 400)
  });
})()
"""


def read_state(client: PageClient) -> dict[str, Any]:
    raw = client.eval(STATE_JS)
    info = json.loads(raw) if raw else {}
    text = str(info.get("text", ""))
    video = info.get("video")

    if any(k in text for k in LOGIN_KEYS):
        state = "login_required"
    elif video and video.get("w") and not video.get("paused"):
        state = "streaming"
    elif any(k in text for k in STARTING_KEYS):
        state = "starting"
    elif any(k in text for k in LOBBY_KEYS):
        state = "lobby"
    elif any(k in text for k in START_HOME_KEYS):
        state = "start_home"
    else:
        state = "unknown"

    info["state"] = state
    return info


# ---------------------------------------------------------------- 启动 / 停止


def _readable_render_node() -> str | None:
    """探测可用于 VA-API 硬解的 render 节点（需要用户在 render/video 组）。"""
    for cand in ("/dev/dri/renderD128", "/dev/dri/renderD129"):
        p = Path(cand)
        try:
            if p.exists() and os.access(p, os.R_OK | os.W_OK):
                return cand
        except OSError:
            continue
    return None


def launch_chrome(
    *,
    chrome: Path,
    port: int = DEFAULT_PORT,
    profile: Path = DEFAULT_PROFILE,
    url: str = DEFAULT_URL,
    user_data_dir: str | None = None,
    vaapi: bool | None = None,
    extra_args: list[str] | None = None,
) -> subprocess.Popen:
    profile.mkdir(parents=True, exist_ok=True)
    if user_data_dir:
        Path(user_data_dir).mkdir(parents=True, exist_ok=True)

    # 有 render 节点权限时改用 iGPU 硬解 H.264：软解 1080p 要吃掉 ~3.5 核，
    # 硬解后 CPU 降到 1 核以内，把算力让给 OCR。
    render_node = _readable_render_node()
    use_vaapi = bool(render_node) and vaapi is not False

    args = [
        str(chrome),
        "--headless=new",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        f"--remote-debugging-port={int(port)}",
        "--remote-allow-origins=*",
        f"--user-data-dir={user_data_dir or profile}",
        f"--window-size={WINDOW_SIZE}",
        f"--user-agent={USER_AGENT}",
        "--lang=zh-CN",
        "--hide-scrollbars",
        "--force-device-scale-factor=1",
        # 后台/遮挡时不让页面降频，保证云游戏流持续解码
        "--disable-features=CalculateNativeWinOcclusion",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-background-timer-throttling",
        "--autoplay-policy=no-user-gesture-required",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if use_vaapi:
        args += [
            "--use-gl=angle",
            "--use-angle=gl-egl",
            "--ignore-gpu-blocklist",
            "--disable-gpu-driver-bug-workarounds",
            "--enable-features=VaapiVideoDecoder,VaapiVideoDecodeLinuxGL,AcceleratedVideoDecodeLinuxGL",
        ]
    else:
        # 无 GPU 权限：WebGL/视频走 SwiftShader 软渲染（唯一可行路径）
        args += [
            "--enable-unsafe-swiftshader",
            "--use-gl=angle",
            "--use-angle=swiftshader",
        ]
    args.append(url)

    if extra_args:
        args[1:1] = list(extra_args)

    log_path = DEBUG_DIR / "chrome.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = log_path.open("ab")
    proc = subprocess.Popen(
        args,
        stdout=log,
        stderr=log,
        stdin=subprocess.DEVNULL,
        start_new_session=True,  # 脱离当前会话，父进程退出后继续跑
    )
    return proc


def wait_cdp_ready(port: int, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_cdp_ready(port):
            return True
        time.sleep(0.5)
    return False


def list_pages(port: int) -> list[dict[str, Any]]:
    try:
        targets = _http_json(port, "/json/list")
    except Exception:
        return []
    return [t for t in targets if t.get("type") == "page"]


def close_extra_pages(port: int, keep_game: bool = True, log=None) -> int:
    """只保留一个页面标签。

    START 播放器在退游时会 window.open 出新标签（/webgame/pre-playing/...），
    多标签会让 CDP 连到错误的 page、视口尺寸也会不一致（实测 1280x720 vs 1280x776）。
    返回关闭的标签数。
    """
    pages = list_pages(port)
    if len(pages) <= 1:
        return 0

    def rank(t: dict[str, Any]) -> tuple[int, int]:
        u = str(t.get("url") or "")
        score = 0
        if "/game/" in u or "special-all" in u:
            score -= 2
        if "pre-playing" in u:
            score += 2
        if u.startswith("about:"):
            score += 1
        return (score, 0 if keep_game else 1)

    pages.sort(key=rank)
    keep = pages[0]
    closed = 0
    for t in pages[1:]:
        try:
            tid = t.get("id")
            if tid:
                _http_json(port, f"/json/close/{tid}")
                closed += 1
        except Exception:
            pass
    if closed and log:
        log(f"关闭了 {closed} 个多余标签页，保留: {str(keep.get('url'))[:60]}")
    return closed


def session_frozen(port: int = DEFAULT_PORT, gap: float = 4.0) -> bool:
    """判断云游戏会话是否已"冻结"（远端不再渲染）。

    云平台空闲踢人后会出现：画面停在最后一帧不再更新，OCR 仍能读出弹窗文字，
    但所有点击都不再转发到远端 —— 表现为"识别有、点击无效"的死循环。
    判据：间隔 gap 秒抓两帧，字节完全相同即视为冻结。
    """
    if not is_cdp_ready(port):
        return False
    try:
        client = PageClient(port).connect()
    except Exception:
        return False
    try:
        first = client.screenshot_bytes()
        time.sleep(gap)
        second = client.screenshot_bytes()
        return first == second
    except Exception:
        return False
    finally:
        client.close()


def recover_if_frozen(port: int = DEFAULT_PORT, url: str = DEFAULT_URL,
                      gap: float = 4.0, quiet: bool = False) -> bool:
    """若会话冻结则断流并重新导航拿到新会话。返回是否执行了恢复。"""
    if not session_frozen(port, gap=gap):
        if not quiet:
            print("[CloudLinux] 会话帧仍在更新，未冻结")
        return False
    print("[CloudLinux] ⚠️ 检测到会话冻结（连续两帧完全相同），断流并重建会话...")
    stop_cloud(port)
    time.sleep(2.0)
    try:
        client = PageClient(port).connect()
        try:
            client.navigate(url)
            time.sleep(4.0)
            client.install_inject()
            client.force_viewport()
        finally:
            client.close()
    except Exception as exc:
        print(f"[CloudLinux] 重建会话失败: {exc}")
        return True
    print("[CloudLinux] 已重新导航，新会话正在启动")
    return True


def stop_cloud(port: int = DEFAULT_PORT) -> bool:
    """断开云游戏（页面导航到 about:blank 以立即停止消耗云游戏时长）。"""
    if not is_cdp_ready(port):
        return True
    client = PageClient(port).connect()
    try:
        client.navigate("about:blank")
        time.sleep(1.0)
        return True
    finally:
        client.close()


def kill_chrome(port: int = DEFAULT_PORT) -> int:
    """结束本启动器拉起的 headless Chrome（按调试端口精确匹配）。"""
    pattern = f"remote-debugging-port={int(port)}"
    out = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    pids = [int(x) for x in out.stdout.split() if x.strip().isdigit()]
    for pid in pids:
        try:
            os.kill(pid, 15)
        except Exception:
            pass
    return len(pids)


# ---------------------------------------------------------------- 对外主入口


def ensure_cloud(
    *,
    port: int = DEFAULT_PORT,
    url: str = DEFAULT_URL,
    chrome: str = "",
    profile: Path | str = DEFAULT_PROFILE,
    user_data_dir: str | None = None,
    auto_launch: bool = True,
    vaapi: bool | None = None,
    ready_timeout: float = 180.0,
    page_timeout: float = 45.0,
    save_qr: bool = True,
    quiet: bool = False,
) -> dict[str, Any]:
    """确保云游戏外壳可用且停在 START 页面。

    返回状态字典（含 state / url / video / text）。
    `state == "login_required"` 时抛 RuntimeError，并把二维码截图保存到
    `debug/linux/login_qr.png` 供人工扫码。
    """

    def log(msg: str) -> None:
        if not quiet:
            print(f"[CloudLinux] {msg}", flush=True)

    if not is_cdp_ready(port):
        if not auto_launch:
            raise RuntimeError(f"CDP 端口 {port} 未就绪，且指定了 --no-auto-launch")
        binary = find_chrome_binary(chrome)
        log(f"未检测到 CDP({port})，启动 headless Chrome: {binary}")
        launch_chrome(chrome=binary, port=port, profile=Path(profile), url=url,
                      user_data_dir=user_data_dir, vaapi=vaapi)
        if not wait_cdp_ready(port, timeout=60.0):
            raise RuntimeError(f"headless Chrome 启动后 CDP({port}) 仍未就绪，见 debug/linux/chrome.log")
        log("CDP 已就绪")
    else:
        log(f"复用已运行的 Chrome (CDP {port})")

    close_extra_pages(port, keep_game=True, log=log)

    client = PageClient(port).connect()
    try:
        page = pick_page(port) or {}
        current_url = str(page.get("url") or "")
        # 退游后 START 会把页面换成 /webgame/pre-playing/<id>（且视口尺寸也不同），
        # 那个页面的「启动游戏」在模态弹窗后面、很难稳定点中。直接回游戏页更可靠：
        # 游戏页自带「启动」按钮，Pipeline 的 LauncherClickLaunch 已验证可用。
        if "start.qq.com" not in current_url or "pre-playing" in current_url:
            log(f"页面不在游戏页（{current_url[:70]!r}），导航回 START 云游戏页")
            client.navigate(url)
            time.sleep(4.0)

        client.install_inject()
        vw, vh = client.force_viewport()
        log(f"视口已固定: {vw}x{vh}")
        time.sleep(1.0)

        deadline = time.time() + page_timeout
        info: dict[str, Any] = {}
        while time.time() < deadline:
            info = read_state(client)
            if info.get("state") in ("start_home", "streaming", "starting", "lobby", "login_required"):
                break
            time.sleep(1.0)
        else:
            info = read_state(client)

        state = info.get("state")
        vw, vh = info.get("vw"), info.get("vh")
        log(f"页面状态: {state} | 视口 {vw}x{vh} | title={info.get('title')!r}")
        if info.get("video"):
            log(f"视频流: {info['video']}")

        if "时长已用完" in (str(info.get("text") or "") + str(info.get("state") or "")):
            raise RuntimeError(
                "云游戏时长已用完：请在 START 充值，或用手机做任务兑换时长后再挂机。"
                "（页面提示：您的时长已用完）"
            )

        if state == "login_required":
            qr_path = DEBUG_DIR / "login_qr.png"
            if save_qr:
                try:
                    client.screenshot(qr_path)
                    log(f"需要扫码登录，二维码截图已保存: {qr_path}")
                except Exception:
                    pass
            raise RuntimeError(
                "START 云游戏尚未登录：请打开 debug/linux/login_qr.png 扫码登录（勾选「下次自动登录」），"
                f"登录态会保存在 {profile}，之后可长期免扫码。"
            )

        if (vw, vh) != (1280, 720):
            log(f"⚠️ 视口不是 1280x720（实际 {vw}x{vh}），Pipeline ROI 可能偏移；"
                "请检查是否复用了非本启动器拉起的 Chrome 实例")
        return info
    finally:
        client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Linux 云游戏外壳启动器（headless Chrome + CDP）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"CDP 端口 (默认 {DEFAULT_PORT})")
    parser.add_argument("--url", default=DEFAULT_URL, help="云游戏页面地址")
    parser.add_argument("--chrome", default="", help="Chrome/Edge 可执行文件路径")
    parser.add_argument("--profile", default=str(DEFAULT_PROFILE), help="Chrome 用户数据目录（保存登录态）")
    parser.add_argument("--no-auto-launch", action="store_true", help="CDP 未就绪时不自动拉起浏览器")
    parser.add_argument("--wait-ready", action="store_true", help="等到页面进入可操作状态再返回")
    parser.add_argument("--screenshot", default="", help="把当前画面保存到指定路径")
    parser.add_argument("--state", action="store_true", help="打印页面状态")
    parser.add_argument("--stop", action="store_true", help="把页面导航到 about:blank，结束云游戏会话")
    parser.add_argument("--kill", action="store_true", help="结束本启动器拉起的 headless Chrome")
    parser.add_argument("--recover-frozen", action="store_true",
                        help="检测会话是否冻结（两帧相同），冻结则断流并重建")
    parser.add_argument("--no-vaapi", action="store_true",
                        help="禁用 iGPU 硬解（默认在 /dev/dri/renderD* 可读时自动启用）")
    args = parser.parse_args()

    if args.recover_frozen:
        did = recover_if_frozen(args.port, url=args.url)
        print("已执行冻结恢复" if did else "无需恢复")
        return 0
    if args.stop:
        print("已结束云游戏会话" if stop_cloud(args.port) else "无可用会话")
        return 0
    if args.kill:
        print(f"已结束 {kill_chrome(args.port)} 个 Chrome 进程")
        return 0

    try:
        info = ensure_cloud(
            port=args.port,
            url=args.url,
            chrome=args.chrome,
            profile=Path(args.profile),
            auto_launch=not args.no_auto_launch,
            vaapi=False if args.no_vaapi else None,
        )
    except RuntimeError as exc:
        print(f"[CloudLinux] {exc}", file=sys.stderr)
        return 2

    if args.state or not args.screenshot:
        print(json.dumps({k: info.get(k) for k in ("state", "url", "title", "vw", "vh", "video")},
                         ensure_ascii=False, indent=1))

    if args.screenshot:
        client = PageClient(args.port).connect()
        try:
            path = client.screenshot(Path(args.screenshot).expanduser().resolve())
            print(f"截图已保存: {path}")
        finally:
            client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
