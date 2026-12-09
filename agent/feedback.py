"""MaaDeltaForce 快捷问题反馈与自动脱敏诊断打包模块（零外部系统媒体库依赖，截图脱敏使用内置 Pillow）。

核心能力：
1. 自动脱敏：抹除游戏 CNUID / CN-UID、Windows 用户名、本地绝对路径、Webhook/Token 密钥、邮箱与游戏内聊天文本；
   对附带截图自动涂黑左上角 CN-UID 水印与左下角游戏聊天框；
2. 全链路不截断打包：
   - `maafw_digest_sanitized.log`：扫描高达 40 MB 完整 maafw.log（含 .bak 轮转日志），过滤纯噪声并折叠连续重复帧，保留全时段关键识别、节点流转与全部错误；
   - `maafw_tail_sanitized.log`：保留最近 6 MB 原始细节日志用于微观排查；
   - `gui_log_sanitized.txt`：合并内存与持久化 `debug/gui_session.log`，重启软件后反馈也不丢日志；
   - `cloud_shell_sanitized.log`：附带云游戏外壳日志便于排查白屏与窗口异常；
   - `screenshots/*.jpg`：附带最近 1-3 张自动打码的报错/实时截图；
   - 严格排除 `cloud-shell/cache/`（云游戏登录态）与原始个人密钥，并自动控制 ZIP ≤ 4.2 MB；
3. 支持一键直传至 Cloudflare Worker 反馈服务（国内直连、客户端零密钥），同时支持本地导出 ZIP 与预填 GitHub Issue。
"""

from __future__ import annotations

import json
import os
import platform
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from agent.craft_service import PROJECT_ROOT
from agent.updater import (
    GITHUB_REPO,
    build_url_opener,
    detect_install_mode,
    detect_local_http_proxy,
    get_current_version,
)

DEFAULT_FEEDBACK_ENDPOINT = "https://maadf-feedback.quensol.com/api/feedback"
USER_AGENT = "MaaDeltaForce-Feedback/1.1"
MAX_MAAFW_DIGEST_SCAN_BYTES = 40 * 1024 * 1024  # 智能摘要最多扫描最近 40 MB（含轮转前日志），覆盖数小时完整链路
MAX_MAAFW_DIGEST_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_MAAFW_TAIL_BYTES = 6 * 1024 * 1024  # 原始末尾细节保留 6 MB（高压缩约 300 KB）
MAX_MAAFW_LOG_BYTES = MAX_MAAFW_TAIL_BYTES  # 向后兼容旧常量名
MAX_CLOUD_SHELL_LOG_BYTES = 512 * 1024
MAX_GUI_SESSION_LOG_BYTES = 1024 * 1024
MAX_SCREENSHOT_COUNT = 3
MAX_SCREENSHOT_AGE_SEC = 24 * 3600
MAX_UPLOAD_ZIP_BYTES = 5 * 1024 * 1024
TARGET_SAFE_ZIP_BYTES = int(4.2 * 1024 * 1024)

GUI_SESSION_LOG_REL = Path("debug") / "gui_session.log"

FEEDBACK_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("bug", "功能异常 / 识别失败"),
    ("cloud", "云游戏启动 / 退出问题"),
    ("ui", "界面显示 / 交互体验"),
    ("suggestion", "功能建议 / 优化想法"),
    ("other", "其他问题"),
)

# ---------- 脱敏规则 ----------

_RE_CNUID = re.compile(r"(?i)\bCN[-\s]?UID\s*[:=：]?\s*\d+(?:_\d+)?")
_RE_WIN_USER_BS = re.compile(r"(?i)([A-Za-z]:\\Users\\)([^\\/\s\"'<>|]+)")
_RE_WIN_USER_FS = re.compile(r"(?i)([A-Za-z]:/Users/)([^\\/\s\"'<>|]+)")
_RE_WEBHOOK_URL = re.compile(
    r"https?://[^\s\"'<>]*(?:open\.feishu\.cn|open\.larksuite\.com|oapi\.dingtalk\.com|qyapi\.weixin\.qq\.com|discord(?:app)?\.com/api/webhooks|hooks\.slack\.com|webhook)[^\s\"'<>]*",
    re.IGNORECASE,
)
_RE_SECRET_PARAM = re.compile(
    r"(?i)\b(access_token|token|secret|apikey|api_key|password|passwd|cookie|authorization|sig|key)=([^&\s\"'<>]+)"
)
_RE_YAML_WEBHOOK = re.compile(r"(?im)^(\s*notify_webhook_(?:url|keyword)\s*:\s*)(.+)$")
_RE_GAME_CHAT = re.compile(r"\[(?:世界|私聊|队伍|好友|公屏)\][^\"'\r\n]{1,80}")
_RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

# ---------- maafw 智能摘要过滤规则 ----------

_RE_MAA_LOG_LINE = re.compile(r"^\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\]\[([A-Z]{3})\]")
_RE_MAA_DEDUP_STRIP = re.compile(r"^\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+\]\[[A-Z]{3}\]\[Px\d+\]\[Tx\d+\]")
_RE_MAA_VOLATILE = re.compile(r"(?:\[(?:id|cost|node_id|reco_id|action_id|task_id_?)=[^\]]+\]|\"(?:node_id|reco_id|action_id|task_id)\":\d+)")

_INF_KEEP_MARKERS = (
    "task start:",
    "task stop",
    "reco hit",
    "PipelineTask node done",
    "RecognitionTask node done",
    "ActionTask",
    "Actuator::",
    "MessageInput::",
    "Win32ControlUnit",
    "PrintWindow",
    "PseudoMinimize",
    "Resolution changed",
    "calc_target_image_size",
    "perfer_gpu",
    "Best gpu selected",
    "Library version:",
    "post_task",
    "Logger] ---",
)


def sanitize_text(text: str, *, app_root: Path = PROJECT_ROOT) -> str:
    """对日志或配置文本执行统一脱敏处理。"""
    if not text:
        return ""
    out = text

    # 1. 替换项目根目录（兼容正反斜杠与 JSON 双反斜杠）
    root_str = str(app_root.resolve())
    for variant in (
        root_str.replace("\\", "\\\\"),
        root_str,
        root_str.replace("\\", "/"),
    ):
        if variant and variant in out:
            out = out.replace(variant, "<APP_DIR>")

    # 2. 替换当前系统用户名路径与其他 Windows Users 路径
    out = _RE_WIN_USER_BS.sub(r"\1<USER>", out)
    out = _RE_WIN_USER_FS.sub(r"\1<USER>", out)

    # 3. 抹除游戏账号 UID 水印、游戏世界聊天、Webhook URL、查询密钥与邮箱
    out = _RE_CNUID.sub("CNUID:<REDACTED>", out)
    out = _RE_GAME_CHAT.sub("[游戏聊天:<REDACTED>]", out)
    out = _RE_WEBHOOK_URL.sub("<WEBHOOK_REDACTED>", out)
    out = _RE_SECRET_PARAM.sub(r"\1=<REDACTED>", out)
    out = _RE_YAML_WEBHOOK.sub(r'\1"<REDACTED>"', out)
    out = _RE_EMAIL.sub("<EMAIL_REDACTED>", out)
    return out


def _read_tail_text(path: Path, max_bytes: int = MAX_MAAFW_TAIL_BYTES) -> str:
    size = path.stat().st_size
    with path.open("rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
            # 丢弃可能截断的首行残片
            f.readline()
            prefix = f"[... 已自动截取末尾 {max_bytes / (1024 * 1024):.1f} MB，原始大小 {size / (1024 * 1024):.1f} MB ...]\n"
        else:
            prefix = ""
        raw = f.read()
    return prefix + raw.decode("utf-8", errors="replace")


def _should_keep_maafw_digest_line(line: str) -> bool:
    """判断 maafw.log 单行是否对故障定位有价值，过滤掉纯噪声与重复缓存重放。"""
    if not line:
        return False
    m = _RE_MAA_LOG_LINE.match(line)
    if not m:
        # 保留非标准格式行（如 Python traceback / 异常堆栈）
        return True
    lvl = m.group(2)
    if lvl == "ERR":
        return True
    if lvl == "WRN":
        if "handle_cached] cache is empty" in line or "Wrong ocr_result size" in line:
            return False
        return True
    if lvl == "TRC":
        # 仅保留关键动作触发，丢弃高频 enter/leave 追踪
        return "Actuator::run]" in line
    if lvl == "INF":
        if "EventDispatcher::notify" in line:
            return False
        return any(mk in line for mk in _INF_KEEP_MARKERS)
    if lvl == "DBG":
        if "Logger] ---" in line:
            return True
        if "OCRer::analyze" in line or "TemplateMatcher::analyze" in line or "ColorMatcher::analyze" in line:
            # 跳过空结果以及 batch cache 的二次重放，只保留每帧首次完整识别结果
            if "all_results_=[]" in line or "cache_=[" in line:
                return False
            return True
        return False
    return False


def _maafw_dedup_signature(line: str) -> str:
    sig = _RE_MAA_DEDUP_STRIP.sub("", line)
    sig = _RE_MAA_VOLATILE.sub("", sig)
    return sig[:220]


def build_maafw_digest(
    log_paths: list[Path],
    *,
    max_scan_bytes: int = MAX_MAAFW_DIGEST_SCAN_BYTES,
    max_output_bytes: int = MAX_MAAFW_DIGEST_OUTPUT_BYTES,
) -> str:
    """从 maafw.log（及轮转备份）提取全链路高信噪比摘要，并折叠连续重复帧，避免有用历史被截断。"""
    existing = [p for p in log_paths if p.is_file() and p.stat().st_size > 0]
    if not existing:
        return ""

    total_raw_bytes = sum(p.stat().st_size for p in existing)
    # 按时间先后顺序读取（旧备份在前，当前 maafw.log 在后），若总大小超过 max_scan_bytes 则只取最新部分
    plan: list[tuple[Path, int]] = []
    remaining_budget = max_scan_bytes
    for p in reversed(existing):
        sz = p.stat().st_size
        if remaining_budget <= 0:
            break
        start_offset = max(0, sz - remaining_budget)
        plan.append((p, start_offset))
        remaining_budget -= (sz - start_offset)
    plan.reverse()

    out_lines: list[str] = [
        f"[MaaDeltaForce 全链路智能摘要 | 扫描 {len(plan)} 个文件 | 原始总大小 {total_raw_bytes / (1024 * 1024):.2f} MB | 已过滤 TRC/空OCR/缓存重放并折叠连续重复行]"
    ]
    prev_sig: str | None = None
    repeat_count = 0
    last_repeat_ts = ""
    scanned_lines = 0
    kept_lines = 0

    def _flush_repeat() -> None:
        nonlocal repeat_count, last_repeat_ts
        if repeat_count > 0:
            ts_note = f"，末次 {last_repeat_ts}" if last_repeat_ts else ""
            out_lines.append(f"  ... [上述日志模式连续重复 {repeat_count} 次{ts_note}] ...")
            repeat_count = 0
            last_repeat_ts = ""

    for path, offset in plan:
        if len(plan) > 1:
            _flush_repeat()
            prev_sig = None
            out_lines.append(f"--- 文件: {path.name} (offset={offset}) ---")
        with path.open("rb") as f:
            if offset > 0:
                f.seek(offset)
                f.readline()  # 丢弃可能截断的首行残片
            for raw_line in f:
                scanned_lines += 1
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not _should_keep_maafw_digest_line(line):
                    continue
                sig = _maafw_dedup_signature(line)
                if prev_sig is not None and sig == prev_sig:
                    repeat_count += 1
                    m_ts = _RE_MAA_LOG_LINE.match(line)
                    if m_ts:
                        last_repeat_ts = m_ts.group(1)
                    continue
                _flush_repeat()
                prev_sig = sig
                out_lines.append(line)
                kept_lines += 1

    _flush_repeat()
    out_lines.append(f"[摘要统计: 扫描 {scanned_lines} 行 -> 保留 {kept_lines} 条关键事件]")
    digest = "\n".join(out_lines)
    digest_bytes = digest.encode("utf-8")
    if len(digest_bytes) > max_output_bytes:
        # 极端情况下保底保留头部初始化信息（前 15%）+ 尾部最新内容（后 85%）
        head_keep = max_output_bytes // 6
        tail_keep = max_output_bytes - head_keep - 256
        head_txt = digest_bytes[:head_keep].decode("utf-8", errors="ignore")
        tail_txt = digest_bytes[-tail_keep:].decode("utf-8", errors="ignore")
        nl_idx = tail_txt.find("\n")
        if nl_idx >= 0:
            tail_txt = tail_txt[nl_idx + 1 :]
        digest = (
            head_txt
            + f"\n\n[... 摘要中间部分因超长自动省略（原始摘要 {len(digest_bytes) / (1024 * 1024):.1f} MB）...]\n\n"
            + tail_txt
        )
    return digest


def find_maafw_log_series(app_root: Path = PROJECT_ROOT, env_name: str = "prod") -> list[Path]:
    """定位最新环境的 maafw.log（若同目录存在轮转备份 maafw.log.bak / maa.bak.log 一并按先后返回）。"""
    latest = find_latest_maafw_log(app_root, env_name=env_name)
    if latest is None:
        return []
    parent = latest.parent
    result: list[Path] = []
    for bak_name in ("maafw.log.bak", "maa.bak.log", "maafw.bak.log"):
        bak = parent / bak_name
        if bak.is_file() and bak.stat().st_size > 0:
            result.append(bak)
    result.append(latest)
    return result


def find_latest_maafw_log(app_root: Path = PROJECT_ROOT, env_name: str = "prod") -> Path | None:
    candidates = [
        app_root / "debug" / env_name / "maafw.log",
        app_root / "debug" / "prod" / "maafw.log",
        app_root / "debug" / "dev" / "maafw.log",
        app_root / "debug" / "maafw.log",
    ]
    existing = [p for p in candidates if p.is_file() and p.stat().st_size > 0]
    if not existing:
        return None
    existing.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return existing[0]


def find_cloud_shell_log(app_root: Path = PROJECT_ROOT) -> Path | None:
    cand = app_root / "cloud-shell" / "debug" / "cloud-shell.log"
    if cand.is_file() and cand.stat().st_size > 0:
        return cand
    return None


def read_persisted_gui_log(app_root: Path = PROJECT_ROOT, max_bytes: int = MAX_GUI_SESSION_LOG_BYTES) -> str:
    p = app_root / GUI_SESSION_LOG_REL
    if not p.is_file() or p.stat().st_size <= 0:
        return ""
    try:
        return _read_tail_text(p, max_bytes=max_bytes)
    except Exception:
        return ""


def _sanitize_screenshot_to_jpeg(img_path: Path, *, max_width: int = 1280, quality: int = 75) -> bytes | None:
    """读取截图并强制涂黑左上角 CN-UID 水印与左下角游戏聊天框，编码为轻量化 JPEG（使用 Pillow，兼容 Windows Server）。"""
    try:
        import io
        from PIL import Image, ImageDraw

        with Image.open(img_path) as src:
            im = src.convert("RGB")
        w, h = im.size
        if w <= 0 or h <= 0:
            return None
        if w > max_width and max_width > 0:
            scale = max_width / float(w)
            new_h = max(1, int(round(h * scale)))
            resample = getattr(Image, "Resampling", Image).LANCZOS
            im = im.resize((max_width, new_h), resample=resample)
            w, h = im.size

        draw = ImageDraw.Draw(im)
        # 1. 涂黑左上角 CN-UID 水印区域（覆盖 0~34% 宽, 0~5% 高）
        uid_w = min(w, max(280, int(w * 0.34)))
        uid_h = min(h, max(26, int(h * 0.05)))
        draw.rectangle((0, 0, uid_w, uid_h), fill=(0, 0, 0))

        # 2. 涂黑左下角游戏聊天区域（覆盖 0~32% 宽, 82%~100% 高）
        chat_w = min(w, int(w * 0.32))
        chat_y = max(0, int(h * 0.82))
        draw.rectangle((0, chat_y, chat_w, h), fill=(0, 0, 0))

        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=int(quality), optimize=True)
        return buf.getvalue()
    except Exception:
        return None


def collect_sanitized_screenshots(
    app_root: Path = PROJECT_ROOT,
    env_name: str = "prod",
    *,
    max_count: int = MAX_SCREENSHOT_COUNT,
) -> list[tuple[str, bytes]]:
    """收集近期报错图（on_error）与最新预览截图，完成 CN-UID / 聊天区打码后返回 [(zip_rel_name, jpeg_bytes)]。"""
    if max_count <= 0:
        return []
    now = time.time()
    candidates: list[tuple[float, str, Path]] = []

    # 1. MaaFramework 自动保存的 on_error 截图（最高排查价值）
    on_error_dirs = [
        app_root / "debug" / env_name / "on_error",
        app_root / "debug" / "prod" / "on_error",
        app_root / "debug" / "on_error",
    ]
    seen_paths: set[Path] = set()
    for d in on_error_dirs:
        if not d.is_dir():
            continue
        for img_p in d.iterdir():
            if not img_p.is_file() or img_p.suffix.lower() not in (".png", ".jpg", ".jpeg"):
                continue
            rp = img_p.resolve()
            if rp in seen_paths:
                continue
            try:
                mtime = img_p.stat().st_mtime
            except Exception:
                continue
            if now - mtime > MAX_SCREENSHOT_AGE_SEC:
                continue
            seen_paths.add(rp)
            candidates.append((mtime, f"on_error_{img_p.stem}.jpg", img_p))

    candidates.sort(key=lambda item: item[0], reverse=True)
    selected: list[tuple[str, Path]] = [(name, p) for _, name, p in candidates[: max(1, max_count - 1)]]

    # 2. 补充最新 captures/latest.png（若有）
    latest_caps = [
        app_root / "captures" / "dev" / "latest.png" if env_name == "dev" else app_root / "captures" / "latest.png",
        app_root / "captures" / "latest.png",
    ]
    for cap in latest_caps:
        if len(selected) >= max_count:
            break
        if cap.is_file():
            rp = cap.resolve()
            if rp in seen_paths:
                continue
            try:
                if now - cap.stat().st_mtime <= MAX_SCREENSHOT_AGE_SEC:
                    seen_paths.add(rp)
                    selected.append(("latest_capture.jpg", cap))
                    break
            except Exception:
                pass

    out: list[tuple[str, bytes]] = []
    for arc_name, src_path in selected[:max_count]:
        jpg = _sanitize_screenshot_to_jpeg(src_path)
        if jpg:
            out.append((f"screenshots/{arc_name}", jpg))
    return out


def collect_system_summary(
    *,
    app_root: Path = PROJECT_ROOT,
    extra_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "app_version": get_current_version(app_root),
        "install_mode": detect_install_mode(app_root),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "arch": platform.machine(),
        "python": platform.python_version(),
    }
    if extra_info:
        summary.update(extra_info)
    return summary


@dataclass
class FeedbackBundleResult:
    zip_path: Path
    size_bytes: int
    included_files: list[str]
    system_summary: dict[str, Any]


def _write_bundle_zip(zip_path: Path, entries: list[tuple[str, bytes | str]]) -> int:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return zip_path.stat().st_size


def build_feedback_bundle(
    *,
    category: str,
    title: str,
    description: str,
    contact: str = "",
    gui_log_lines: list[str] | None = None,
    include_maafw_log: bool = True,
    include_screenshots: bool = True,
    env_name: str = "prod",
    output_path: Path | None = None,
    app_root: Path = PROJECT_ROOT,
    extra_sys_info: dict[str, Any] | None = None,
) -> FeedbackBundleResult:
    """构建自动脱敏的诊断反馈压缩包（严禁包含 cloud-shell/cache 与个人密钥，自动控体积防拒收）。"""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    if output_path is None:
        out_dir = Path(tempfile.gettempdir()) / "MaaDeltaForce_Feedback"
        out_dir.mkdir(parents=True, exist_ok=True)
        zip_path = out_dir / f"maadf_feedback_{ts}.zip"
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        zip_path = output_path

    sys_summary = collect_system_summary(app_root=app_root, extra_info=extra_sys_info)

    # 核心必备项（任何瘦身降级均永不丢弃）
    core_entries: list[tuple[str, bytes | str]] = []

    # 1. 反馈摘要
    report_payload = {
        "category": category,
        "title": title.strip(),
        "description": description.strip(),
        "contact": contact.strip(),
        "system": sys_summary,
    }
    core_entries.append(
        ("feedback_report.json", json.dumps(report_payload, ensure_ascii=False, indent=2))
    )

    # 2. GUI 日志（优先内存 + 持久化 debug/gui_session.log 兜底，避免重启后丢失）
    persisted_gui = read_persisted_gui_log(app_root)
    mem_gui = "\n".join(gui_log_lines) if gui_log_lines else ""
    if persisted_gui and mem_gui:
        # 持久化日志已涵盖历史，内存日志附在尾部补充最新尚未落盘或跨进程信息；若内容已包含则不重复拼接
        gui_combined = persisted_gui if mem_gui[-200:] in persisted_gui else (persisted_gui + "\n--- [当前会话内存日志] ---\n" + mem_gui)
    else:
        gui_combined = mem_gui or persisted_gui
    if gui_combined.strip():
        core_entries.append(("gui_log_sanitized.txt", sanitize_text(gui_combined, app_root=app_root)))

    # 3. 脱敏后的配置快照（绝不包含 cloud-shell/cache）
    for rel in (
        "user_config.yaml",
        "config/gui_settings.json",
        "config/release_mode.json",
        "config/bench_state.json",
        "config/profit_exclude.json",
        "config/stash_alert.json",
    ):
        src = app_root / rel
        if src.is_file():
            try:
                raw = src.read_text(encoding="utf-8", errors="replace")
                core_entries.append((f"configs/{Path(rel).name}", sanitize_text(raw, app_root=app_root)))
            except Exception:
                pass

    # 4. 云游戏外壳日志（体积很小，定位白屏/WebView2/窗口创建问题极关键）
    shell_log = find_cloud_shell_log(app_root)
    if shell_log is not None:
        try:
            shell_txt = _read_tail_text(shell_log, MAX_CLOUD_SHELL_LOG_BYTES)
            core_entries.append(("cloud_shell_sanitized.log", sanitize_text(shell_txt, app_root=app_root)))
        except Exception:
            pass

    # 5. maafw 全链路智能摘要（核心不截断层） + 原始末尾细节（可按体积预算降级）
    maafw_series = find_maafw_log_series(app_root, env_name=env_name) if include_maafw_log else []
    maafw_latest = maafw_series[-1] if maafw_series else None
    if maafw_series:
        try:
            digest_txt = build_maafw_digest(maafw_series)
            if digest_txt:
                core_entries.append(("maafw_digest_sanitized.log", sanitize_text(digest_txt, app_root=app_root)))
        except Exception:
            pass

    screenshots = (
        collect_sanitized_screenshots(app_root, env_name=env_name, max_count=MAX_SCREENSHOT_COUNT)
        if include_screenshots
        else []
    )

    # 自适应体积预算打包：默认附带 6 MB 原始末尾 + 最多 3 张打码截图；若超 4.2 MB 则逐级缩减非核心项
    tail_budgets = (MAX_MAAFW_TAIL_BYTES, 2 * 1024 * 1024, 512 * 1024, 0) if maafw_latest is not None else (0,)
    shot_budgets = (len(screenshots), min(1, len(screenshots)), 0)

    final_entries: list[tuple[str, bytes | str]] = list(core_entries)
    final_size = 0
    packed_ok = False
    for tail_limit in tail_budgets:
        tail_entry: list[tuple[str, bytes | str]] = []
        if maafw_latest is not None and tail_limit > 0:
            try:
                tail_txt = _read_tail_text(maafw_latest, tail_limit)
                tail_entry = [("maafw_tail_sanitized.log", sanitize_text(tail_txt, app_root=app_root))]
            except Exception:
                tail_entry = []
        for shot_limit in shot_budgets:
            cand_entries = list(core_entries) + tail_entry + screenshots[:shot_limit]
            sz = _write_bundle_zip(zip_path, cand_entries)
            final_entries = cand_entries
            final_size = sz
            if sz <= TARGET_SAFE_ZIP_BYTES:
                packed_ok = True
                break
        if packed_ok:
            break

    return FeedbackBundleResult(
        zip_path=zip_path,
        size_bytes=final_size,
        included_files=[name for name, _ in final_entries],
        system_summary=sys_summary,
    )


def _encode_multipart_formdata(
    fields: dict[str, str],
    file_field: tuple[str, str, bytes, str] | None = None,
) -> tuple[bytes, str]:
    boundary = f"----MaaDFFeedback{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str(v).encode("utf-8"))
        chunks.append(b"\r\n")

    if file_field is not None:
        field_name, filename, content, content_type = file_field
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8")
        )
        chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
        chunks.append(content)
        chunks.append(b"\r\n")

    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


@dataclass
class FeedbackSubmitResult:
    ok: bool
    feedback_id: str
    message: str
    received_at: str = ""
    has_attachment: bool = False


def submit_feedback_online(
    *,
    category: str,
    title: str,
    description: str,
    contact: str = "",
    bundle: FeedbackBundleResult | None = None,
    endpoint: str = DEFAULT_FEEDBACK_ENDPOINT,
    timeout: float = 25.0,
) -> FeedbackSubmitResult:
    """将反馈表单与脱敏诊断 ZIP 直传至 Cloudflare Worker 反馈服务。"""
    sys_info = bundle.system_summary if bundle else collect_system_summary()
    fields = {
        "category": category,
        "title": title.strip()[:120],
        "description": description.strip()[:6000],
        "contact": contact.strip()[:120],
        "app_version": str(sys_info.get("app_version") or ""),
        "install_mode": str(sys_info.get("install_mode") or ""),
        "os_info": str(sys_info.get("os") or ""),
    }

    file_part = None
    if bundle is not None and bundle.zip_path.is_file():
        data = bundle.zip_path.read_bytes()
        if len(data) > MAX_UPLOAD_ZIP_BYTES:
            raise RuntimeError(
                f"诊断包体积过大（{len(data) / (1024 * 1024):.1f} MB，上限 5 MB），请取消勾选底层日志后重试"
            )
        file_part = ("attachment", bundle.zip_path.name, data, "application/zip")

    body, content_type = _encode_multipart_formdata(fields, file_part)
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": content_type,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
        method="POST",
    )

    # 优先直连自定义域名（避免残留死代理/SOCKS 阻断）；若直连失败且检测到本机代理则自动走代理重试
    proxy_url = detect_local_http_proxy()
    attempts: list[str | None] = [None, proxy_url] if proxy_url else [None]
    res: dict[str, Any] | None = None
    last_err: Exception | None = None

    for prx in attempts:
        try:
            opener = build_url_opener(prx)
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                res = json.loads(raw)
                break
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            try:
                err_json = json.loads(err_body)
                detail = err_json.get("error") or err_json.get("message") or err_body
            except Exception:
                detail = err_body or str(exc)
            raise RuntimeError(f"服务器拒绝提交 (HTTP {exc.code})：{detail}") from exc
        except Exception as exc:
            last_err = exc
            continue

    if res is None:
        raise RuntimeError(f"上传失败，请检查网络或使用「导出诊断包」离线发送：{last_err}") from last_err

    if not res.get("ok"):
        raise RuntimeError(str(res.get("error") or "提交失败"))

    return FeedbackSubmitResult(
        ok=True,
        feedback_id=str(res.get("id") or ""),
        message=str(res.get("message") or "反馈已收到，感谢提交！"),
        received_at=str(res.get("received_at") or ""),
        has_attachment=bool(res.get("has_attachment", False)),
    )


def build_github_issue_url(
    *,
    category: str,
    title: str,
    description: str,
    sys_summary: dict[str, Any] | None = None,
) -> str:
    """构造预填好标题与系统信息的 GitHub Issue 链接（作为离线/备选渠道）。"""
    info = sys_summary or collect_system_summary()
    cat_label = dict(FEEDBACK_CATEGORIES).get(category, category)
    issue_title = f"[{cat_label}] {title.strip()}" if title.strip() else f"[{cat_label}] 问题反馈"
    body = (
        f"### 问题描述\n{description.strip() or '（请补充问题现象与复现步骤）'}\n\n"
        f"### 运行环境\n"
        f"- 软件版本：`v{info.get('app_version', 'unknown')}`（{info.get('install_mode', 'unknown')}）\n"
        f"- 操作系统：`{info.get('os', 'Windows')}`\n"
        f"- Python：`{info.get('python', '')}`\n\n"
        f"### 诊断日志\n> 请将软件导出的脱敏诊断包 `.zip` 拖拽到此处上传。\n"
    )
    qs = urllib.parse.urlencode({"title": issue_title, "body": body})
    return f"https://github.com/{GITHUB_REPO}/issues/new?{qs}"
