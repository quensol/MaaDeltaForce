"""macOS window selection, reconnection and MaaFramework I/O for iPhone Mirroring."""

from __future__ import annotations

import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from threading import Event
from typing import Callable

import numpy as np
from PIL import Image, ImageOps
from maa.controller import MacOSController, MaaMacOSInputMethodEnum
from maa.custom_action import CustomAction
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

from agent.craft_service import normalize_ocr_text
from agent.iphone_craft import NeedsAttention
from agent.iphone_workshop import FRAME_SIZE, Hit, WorkshopUI


MIRROR_BUNDLE_ID = "com.apple.ScreenContinuity"
MIRROR_TITLES = {"iphone镜像", "iphone鏡像", "iphone鏡像輸出", "iphonemirroring"}
CONNECT_BUTTONS = {"连接", "重新连接", "重试", "連接", "重新連接", "Connect", "Reconnect", "Try Again"}
TIME_DIGITS = re.compile(r"([0-9]{2})[ .:：]?([0-5][0-9])[ .:：]?([0-5][0-9])")


def find_mirror_window(windows) -> int:
    ids = {
        window.hwnd
        for window in windows
        if window.hwnd
        and window.class_name == MIRROR_BUNDLE_ID
        and "".join((window.window_name or "").split()).casefold() in MIRROR_TITLES
    }
    if len(ids) != 1:
        raise RuntimeError("请保持一个已连接的 iPhone 镜像主窗口。")
    return ids.pop()


def _activate() -> None:
    try:
        subprocess.run(["/usr/bin/open", "-b", MIRROR_BUNDLE_ID], check=True, timeout=8)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("无法将 iPhone 镜像切到前台。") from exc


def _attribute(element, name):
    import ApplicationServices as ax

    error, value = ax.AXUIElementCopyAttributeValue(element, name, None)
    return value if not error else None


def _connect_button(root, attribute):
    # Restrict AX traversal to the native main window, excluding settings and sheets.
    matches = []
    queue = [root]
    for _ in range(64):
        if not queue:
            break
        element = queue.pop()
        role = attribute(element, "AXRole")
        if role == "AXButton":
            title = attribute(element, "AXTitle") or attribute(element, "AXDescription")
            if title in CONNECT_BUTTONS and attribute(element, "AXEnabled"):
                matches.append(element)
        elif role in ("AXWindow", "AXGroup", "AXScrollArea", "AXSplitGroup"):
            queue.extend(attribute(element, "AXChildren") or [])
    return matches[0] if len(matches) == 1 and not queue else None


def try_reconnect() -> None:
    import AppKit
    import ApplicationServices as ax

    apps = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(MIRROR_BUNDLE_ID)
    if not apps:
        _activate()
        raise RuntimeError("已启动 iPhone 镜像，等待连接。")
    if len(apps) != 1:
        raise RuntimeError("无法唯一定位 iPhone 镜像进程。")
    app = ax.AXUIElementCreateApplication(apps[0].processIdentifier())
    windows = _attribute(app, "AXWindows") or []
    main = [w for w in windows if _attribute(w, "AXIdentifier") == "iphone-mirroring-main"]
    if not main:
        _activate()
        raise RuntimeError("等待 iPhone 镜像主窗口就绪。")
    if len(main) != 1:
        raise RuntimeError("镜像主窗口不唯一。")
    button = _connect_button(main[0], _attribute)
    if button is not None:
        if ax.AXUIElementPerformAction(button, "AXPress") != 0:
            raise RuntimeError("镜像重连请求失败。")
        raise RuntimeError("已请求重新连接，请保持 iPhone 锁定，稍后重新检测。")


def create_mirror_controller(*, interactive: bool = False, reconnect: bool = False) -> MacOSController:
    if sys.platform != "darwin":
        raise NeedsAttention("iPhone 镜像控制器需要 macOS。")

    import AppKit
    import ApplicationServices as ax
    import Quartz

    if not AppKit.NSApplicationLoad():
        raise NeedsAttention("无法初始化 macOS AppKit。")
    if not Quartz.CGPreflightScreenCaptureAccess():
        raise NeedsAttention("请为运行脚本的应用开启 macOS 的屏幕录制权限。")
    if interactive and not ax.AXIsProcessTrusted():
        raise NeedsAttention("请为运行脚本的应用开启 macOS 的设备控制和数据访问权限。")
    if interactive and reconnect:
        try_reconnect()

    window_id = find_mirror_window(Toolkit.find_desktop_windows())
    input_method = MaaMacOSInputMethodEnum.GlobalEvent if interactive else MaaMacOSInputMethodEnum.Null
    controller = MacOSController(window_id, input_method=input_method)
    controller.mirror_window_id = window_id
    controller.allow_input = interactive
    controller.set_screenshot_target_short_side(720)
    return controller


def _visible_point(window_id: int, x: int, y: int) -> tuple[float, float]:
    import ApplicationServices as ax
    import Quartz

    windows = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionIncludingWindow, window_id)
    if not windows or not windows[0].get("kCGWindowIsOnscreen"):
        raise RuntimeError("镜像窗口当前不可见。")
    window = windows[0]
    bounds = window["kCGWindowBounds"]
    width, height = FRAME_SIZE
    if abs(bounds["Width"] / bounds["Height"] - width / height) > 0.005:
        raise RuntimeError("镜像窗口布局已改变。")
    point = bounds["X"] + bounds["Width"] * x / width, bounds["Y"] + bounds["Height"] * y / height
    system = ax.AXUIElementCreateSystemWide()
    error, element = ax.AXUIElementCopyElementAtPosition(system, *point, None)
    if error or ax.AXUIElementGetPid(element, None) != (0, window["kCGWindowOwnerPID"]):
        raise RuntimeError("其他窗口遮挡了镜像操作位置。")
    owner = element if _attribute(element, "AXRole") == "AXWindow" else _attribute(element, "AXWindow")
    if not owner or _attribute(owner, "AXIdentifier") != "iphone-mirroring-main":
        raise RuntimeError("操作位置不属于镜像主窗口。")
    return point


class MaaScreen:
    def __init__(self, context, controller, cancelled: Event):
        self.context = context
        self.controller = controller
        self.cancelled = cancelled
        self.focused = False

    def frame(self):
        if self.cancelled.is_set():
            raise NeedsAttention("任务已停止。")
        job = self.controller.post_screencap().wait()
        frame = job.get() if job.succeeded else None
        if frame is None:
            raise RuntimeError("iPhone 镜像截图失败。")
        height, width = frame.shape[:2]
        if (width, height) != FRAME_SIZE:
            raise RuntimeError(f"当前镜像为 {width} × {height}，等待游戏恢复到 1408 × 720 横屏。")
        return frame

    def read(self, frame, roi, *, only_rec=False) -> list[Hit]:
        node = "IPhoneMirrorOCR"
        detail = self.context.run_recognition(
            node,
            frame,
            {node: {"recognition": "OCR", "roi": roi, "only_rec": only_rec}},
        )
        if not detail:
            return []
        return [
            Hit(normalize_ocr_text(r.text), tuple(r.box))
            for r in detail.all_results or []
            if r.text and r.score >= 0.80
        ]

    def timer(self, frame, roi) -> str | None:
        # Narrow timer crops lose punctuation on some colored backgrounds.
        # Require three agreeing reads before restoring either separator.
        x, y, w, h = roi
        crop = frame[y : y + h, x : x + w]
        votes = Counter()
        for channel, scale, threshold in ((1, 5.4, 0), (2, 4, 95), (0, 5.4, 95), (0, 4, 0), (0, 4, 120)):
            image = ImageOps.autocontrast(Image.fromarray(crop[:, :, channel]), cutoff=1)
            image = image.resize((round(w * scale), h * 4), Image.Resampling.LANCZOS)
            if threshold:
                image = image.point(lambda p: 255 if p > threshold else 0)
            hits = self.read(np.asarray(image.convert("RGB")), (0, 0, *image.size), only_rec=True)
            match = TIME_DIGITS.fullmatch(hits[0].text) if len(hits) == 1 else None
            if match:
                digits = ":".join(match.groups())
                votes[digits] += 1
                if votes[digits] >= 3:
                    return digits
        return None

    def focus(self) -> None:
        if self.cancelled.is_set():
            raise NeedsAttention("任务已停止。")
        if not getattr(self.controller, "allow_input", False):
            raise NeedsAttention("只读模式禁止操作镜像。")
        if not self.focused:
            _activate()
            time.sleep(0.4)
            self.focused = True

    def _target(self, x, y):
        self.focus()
        if self.cancelled.is_set() or self.context.tasker.stopping:
            raise NeedsAttention("任务已停止。")
        if not (0 <= x < FRAME_SIZE[0] and 0 <= y < FRAME_SIZE[1]):
            raise RuntimeError("操作位置超出镜像。")
        window_id = self.controller.mirror_window_id
        if find_mirror_window(Toolkit.find_desktop_windows()) != window_id:
            raise RuntimeError("镜像窗口已切换，等待重新绑定。")
        return _visible_point(window_id, x, y)

    def tap(self, x: int, y: int) -> None:
        self._target(x, y)
        if self.cancelled.is_set():
            raise NeedsAttention("任务已停止。")
        down = self.controller.post_touch_down(x, y).wait()
        try:
            time.sleep(0.12)
        finally:
            up = self.controller.post_touch_up().wait()
        if not down.succeeded or not up.succeeded:
            raise RuntimeError("镜像点击失败。")
        time.sleep(0.35)

    def scroll(self, pixels: int) -> None:
        import Quartz

        # Maa posts the scroll at the current cursor rather than the OCR box.
        point = self._target(265, 415)
        move = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, point, 0)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, move)
        time.sleep(0.1)
        expected = self._target(265, 415)
        cursor = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        if max(abs(cursor.x - expected[0]), abs(cursor.y - expected[1])) > 3:
            raise RuntimeError("鼠标已移出配方列表，取消滚动。")
        if not self.controller.post_scroll(0, pixels).wait().succeeded:
            raise RuntimeError("镜像配方列表滚动失败。")
        time.sleep(0.65)


class MirrorAction(CustomAction):
    def __init__(self, controller, operation: Callable):
        super().__init__()
        self.controller = controller
        self.operation = operation
        self.result = None
        self.error = None
        self.cancelled = Event()

    def run(self, context, argv):
        try:
            self.result = self.operation(WorkshopUI(MaaScreen(context, self.controller, self.cancelled)))
        except Exception as exc:
            self.error = exc
        return self.RunResult(success=self.error is None)


def run_on_mirror(controller, resource_dir: Path, operation: Callable):
    action = MirrorAction(controller, operation)
    resource = Resource()
    if not resource.post_bundle(str(resource_dir)).wait().succeeded:
        raise NeedsAttention(f"加载识别资源失败：{resource_dir}")
    if not resource.register_custom_action("InspectIPhoneMirror", action):
        raise NeedsAttention("无法注册 iPhone 镜像任务。")
    tasker = Tasker()
    if not tasker.bind(resource, controller):
        raise RuntimeError("无法绑定 iPhone 镜像控制器与识别资源。")
    job = tasker.post_task(
        "InspectIPhoneMirror",
        {"InspectIPhoneMirror": {"action": "Custom", "custom_action": "InspectIPhoneMirror"}},
    )
    try:
        while not job.done:
            time.sleep(0.1)
    except KeyboardInterrupt:
        # Let a touch-up finish, but reject all subsequent input.
        action.cancelled.set()
        job.wait()
        raise
    if action.error:
        raise action.error
    if not job.succeeded:
        raise RuntimeError("iPhone 镜像任务失败。")
    return action.result
