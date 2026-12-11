from __future__ import annotations

import base64
import io
import json
import time
import urllib.request
from typing import Any

import numpy as np
import websocket
from PIL import Image
from maa.controller import CustomController


VK_TO_CDP_KEY: dict[int, tuple[str, str, int]] = {
    9: ("Tab", "Tab", 9),
    13: ("Enter", "Enter", 13),
    16: ("Shift", "ShiftLeft", 16),
    17: ("Control", "ControlLeft", 17),
    18: ("Alt", "AltLeft", 18),
    27: ("Escape", "Escape", 27),
    32: (" ", "Space", 32),
    37: ("ArrowLeft", "ArrowLeft", 37),
    38: ("ArrowUp", "ArrowUp", 38),
    39: ("ArrowRight", "ArrowRight", 39),
    40: ("ArrowDown", "ArrowDown", 40),
    160: ("Shift", "ShiftLeft", 16),
    161: ("Shift", "ShiftRight", 16),
    162: ("Control", "ControlLeft", 17),
    163: ("Control", "ControlRight", 17),
    164: ("Alt", "AltLeft", 18),
    165: ("Alt", "AltRight", 18),
}

# CDP Input.dispatchKeyEvent modifiers bitmask: Alt=1, Ctrl=2, Meta=4, Shift=8
VK_TO_MODIFIER_BIT: dict[int, int] = {
    16: 8,
    160: 8,
    161: 8,
    17: 2,
    162: 2,
    163: 2,
    18: 1,
    164: 1,
    165: 1,
}

CONTACT_TO_BUTTON: dict[int, tuple[str, int]] = {
    0: ("left", 1),
    1: ("right", 2),
    2: ("middle", 4),
}


class CdpCloudController(CustomController):
    """
    开发调试用 MaaFramework CustomController：
    直接通过 localhost CDP (Chrome DevTools Protocol) 连接 maaend-cloud.exe (--debug-port)。
    完整实现 MaaFramework v5/v6 的 touch_down/move/up、key_down/up、scroll、input_text，
    并自动换算物理截图坐标与 CSS 视口坐标（兼容任意 Windows DPI 缩放）。
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 9229, timeout: float = 15.0) -> None:
        super().__init__()
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self._ws: websocket.WebSocket | None = None
        self._msg_id: int = 0
        self._last_css_x: float = 100.0
        self._last_css_y: float = 100.0
        # 真实截图尺寸未知时用 0 表示，_to_css 会按 1:1 处理（绝不能硬编码猜测值）
        self._raw_w: int = 0
        self._raw_h: int = 0
        self._css_w: float = 0.0
        self._css_h: float = 0.0
        self._active_buttons: int = 0
        self._active_modifiers: int = 0
        self._target_url: str = ""
        self._target_title: str = ""

    def _discover_ws_url(self) -> str:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        url = f"http://{self.host}:{self.port}/json/list"
        raw = opener.open(url, timeout=5).read().decode("utf-8")
        targets = json.loads(raw)
        pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        if not pages:
            raise RuntimeError(f"在 {url} 未找到可调试的 page 目标: {targets}")
        # 优先「游戏页」：退游后 START 会留下 /webgame/pre-playing/ 标签，
        # 连到那个页面会得到错误的视口尺寸与坐标。
        game_pages = [
            p for p in pages
            if "start.qq.com" in (p.get("url") or "")
            and "pre-playing" not in (p.get("url") or "")
        ]
        chosen = game_pages[0] if game_pages else next(
            (p for p in pages if "start.qq.com" in (p.get("url") or "")), pages[0]
        )
        self._target_url = chosen.get("url", "")
        self._target_title = chosen.get("title", "")
        return chosen["webSocketDebuggerUrl"]

    def _send_cdp(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._ws is None:
            raise RuntimeError("CDP WebSocket 尚未连接")
        self._msg_id += 1
        req_id = self._msg_id
        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = params
        self._ws.send(json.dumps(payload))

        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            raw = self._ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} 失败: {msg['error']}")
                return msg.get("result", {})
        raise TimeoutError(f"CDP {method} 响应超时 ({self.timeout}s)")

    def _refresh_viewport_metrics(self) -> None:
        try:
            res = self._send_cdp(
                "Runtime.evaluate",
                {
                    "expression": "JSON.stringify({w: window.innerWidth, h: window.innerHeight, dpr: window.devicePixelRatio})",
                    "returnByValue": True,
                },
            )
            val = res.get("result", {}).get("value")
            if val:
                meta = json.loads(val)
                if meta.get("w") and meta.get("h"):
                    self._css_w = float(meta["w"])
                    self._css_h = float(meta["h"])
        except Exception:
            pass

    def _to_css(self, raw_x: int, raw_y: int) -> tuple[float, float]:
        """把截图（设备像素）坐标换算成 CDP 输入坐标。

        `_raw_*` 只能是**真实抓到的截图尺寸**（由 screencap() 写入）。若尚未抓过图，
        则按 1:1 处理 —— 旧实现把它硬编码成 1920x1080，一旦第一次点击发生在首次
        截图之前，就会把所有坐标按 1920→1280 缩小 1/1.5，点击全部偏移，
        表现为"点得到 hover、点不中按钮"。
        """
        if self._raw_w > 0 and self._raw_h > 0 and self._css_w > 0 and self._css_h > 0:
            cx = float(raw_x) * (self._css_w / float(self._raw_w))
            cy = float(raw_y) * (self._css_h / float(self._raw_h))
            return round(cx, 2), round(cy, 2)
        return float(raw_x), float(raw_y)

    def _notify_shell_expect(self, css_x: float | None = None, css_y: float | None = None) -> None:
        expr = (
            "window.__maaShellExpect&&window.__maaShellExpect()"
            if css_x is None or css_y is None
            else f"window.__maaShellExpect&&window.__maaShellExpect({int(round(css_x))},{int(round(css_y))})"
        )
        try:
            self._send_cdp("Runtime.evaluate", {"expression": expr})
        except Exception:
            pass

    def connect(self) -> bool:
        try:
            ws_url = self._discover_ws_url()
            self._ws = websocket.create_connection(ws_url, timeout=self.timeout, http_proxy_host=None)
            self._refresh_viewport_metrics()
            self._force_viewport()
            print(
                f"[CDP] 已连接 {ws_url} | css={int(self._css_w)}x{int(self._css_h)} "
                f"| title={self._target_title!r} | url={self._target_url}"
            )
            return True
        except Exception as exc:
            print(f"[CDP] 连接失败 ({self.host}:{self.port}): {exc}")
            return False

    def request_uuid(self) -> str:
        return f"cdp-{self.host}-{self.port}"

    TARGET_W = 1280
    TARGET_H = 720

    def _force_viewport(self) -> None:
        """强制 1280x720 视口。

        START 播放器在退游/重连时可能把页面放进 popup 窗口（headless 下
        innerHeight 会变成 776 之类的值），或者在导航后丢掉 Emulation 覆盖。
        一旦视口不是 1280x720，Pipeline 的 ROI 会整体偏移、识别全灭，
        所以每次截图都校正一次。
        """
        try:
            self._send_cdp("Emulation.setDeviceMetricsOverride", {
                "width": self.TARGET_W, "height": self.TARGET_H,
                "deviceScaleFactor": 1, "mobile": False,
            })
            self._refresh_viewport_metrics()
        except Exception:
            pass

    def _decode(self, res: dict) -> np.ndarray:
        data = base64.b64decode(res["data"])
    def _decode(self, res: dict) -> np.ndarray:
        data = base64.b64decode(res["data"])
        try:
            with Image.open(io.BytesIO(data)) as pil_img:
                rgb = np.asarray(pil_img.convert("RGB"), dtype=np.uint8)
            return np.ascontiguousarray(rgb[:, :, ::-1])
        except Exception as exc:
            raise RuntimeError(f"CDP 截图 PNG 解码失败: {exc}") from exc

    def screencap(self) -> np.ndarray:
        self._refresh_viewport_metrics()
        img = self._decode(self._send_cdp("Page.captureScreenshot", {"format": "png"}))
        if img.shape[1] != self.TARGET_W or img.shape[0] != self.TARGET_H:
            # 视口漂了（popup 窗口 / 覆盖被重置）：纠正后重新抓一帧
            self._force_viewport()
            img = self._decode(self._send_cdp("Page.captureScreenshot", {"format": "png"}))
        self._raw_h, self._raw_w = img.shape[:2]
        return img

    def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
        button, mask = CONTACT_TO_BUTTON.get(int(contact), ("left", 1))
        cx, cy = self._to_css(x, y)
        self._last_css_x, self._last_css_y = cx, cy
        self._notify_shell_expect(cx, cy)
        self._send_cdp(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": cx, "y": cy, "button": "none", "buttons": self._active_buttons},
        )
        time.sleep(0.02)
        self._active_buttons |= mask
        self._notify_shell_expect(cx, cy)
        self._send_cdp(
            "Input.dispatchMouseEvent",
            {
                "type": "mousePressed",
                "x": cx,
                "y": cy,
                "button": button,
                "buttons": self._active_buttons,
                "clickCount": 1,
            },
        )
        return True

    def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
        button, _ = CONTACT_TO_BUTTON.get(int(contact), ("left", 1))
        cx, cy = self._to_css(x, y)
        self._last_css_x, self._last_css_y = cx, cy
        self._notify_shell_expect(cx, cy)
        self._send_cdp(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseMoved",
                "x": cx,
                "y": cy,
                "button": button if self._active_buttons else "none",
                "buttons": self._active_buttons,
            },
        )
        return True

    def touch_up(self, contact: int) -> bool:
        button, mask = CONTACT_TO_BUTTON.get(int(contact), ("left", 1))
        self._active_buttons &= ~mask
        self._notify_shell_expect(self._last_css_x, self._last_css_y)
        self._send_cdp(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseReleased",
                "x": self._last_css_x,
                "y": self._last_css_y,
                "button": button,
                "buttons": self._active_buttons,
                "clickCount": 1,
            },
        )
        return True

    def click(self, x: int, y: int) -> bool:
        self.touch_down(0, x, y, 1)
        time.sleep(0.05)
        self.touch_up(0)
        return True

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
        steps = max(2, int(duration / 30))
        self.touch_down(0, x1, y1, 1)
        for i in range(1, steps + 1):
            t = i / steps
            self.touch_move(0, int(round(x1 + (x2 - x1) * t)), int(round(y1 + (y2 - y1) * t)), 1)
            time.sleep(max(0.01, (duration / 1000.0) / steps))
        self.touch_up(0)
        return True

    def scroll(self, dx: int, dy: int) -> bool:
        # Windows WHEEL_DELTA 负值向下滚；CDP mouseWheel deltaY 正值向下滚
        self._notify_shell_expect(self._last_css_x, self._last_css_y)
        self._send_cdp(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseWheel",
                "x": self._last_css_x,
                "y": self._last_css_y,
                "deltaX": int(-dx),
                "deltaY": int(-dy),
            },
        )
        return True

    def _resolve_key(self, keycode: int) -> tuple[str, str, int]:
        vk = int(keycode)
        if vk in VK_TO_CDP_KEY:
            return VK_TO_CDP_KEY[vk]
        ch = chr(vk) if 32 <= vk <= 126 else ""
        return ch, f"Key{ch.upper()}" if ch else "", vk

    def key_down(self, keycode: int) -> bool:
        vk = int(keycode)
        key_str, code_str, native_vk = self._resolve_key(vk)
        mod_bit = VK_TO_MODIFIER_BIT.get(vk, 0)
        if mod_bit:
            self._active_modifiers |= mod_bit
        self._notify_shell_expect()
        self._send_cdp(
            "Input.dispatchKeyEvent",
            {
                "type": "rawKeyDown",
                "modifiers": self._active_modifiers,
                "windowsVirtualKeyCode": native_vk,
                "nativeVirtualKeyCode": native_vk,
                "key": key_str,
                "code": code_str,
            },
        )
        return True

    def key_up(self, keycode: int) -> bool:
        vk = int(keycode)
        key_str, code_str, native_vk = self._resolve_key(vk)
        mod_bit = VK_TO_MODIFIER_BIT.get(vk, 0)
        if mod_bit:
            self._active_modifiers &= ~mod_bit
        self._send_cdp(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "modifiers": self._active_modifiers,
                "windowsVirtualKeyCode": native_vk,
                "nativeVirtualKeyCode": native_vk,
                "key": key_str,
                "code": code_str,
            },
        )
        return True

    def click_key(self, keycode: int) -> bool:
        self.key_down(keycode)
        time.sleep(0.05)
        self.key_up(keycode)
        return True

    def input_text(self, text: str) -> bool:
        self._notify_shell_expect()
        self._send_cdp("Input.insertText", {"text": str(text)})
        return True

    def start_app(self, intent: str) -> bool:
        if intent.startswith("http://") or intent.startswith("https://"):
            self._send_cdp("Page.navigate", {"url": intent})
        return True

    def stop_app(self, intent: str) -> bool:
        return True
