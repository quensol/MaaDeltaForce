from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

import yaml
from rapidfuzz import fuzz
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedSeq


PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.yaml"
USER_CONFIG_PATH = PROJECT_ROOT / "user_config.yaml"

DEPARTMENTS = ("tech", "work", "medical", "armor")
DEPARTMENT_LABELS = {
    "tech": "技术中心",
    "work": "工作台",
    "medical": "制药台",
    "armor": "防具台",
}

# config.yaml 基准分辨率为 1920x1080，MaaFramework 统一坐标空间为 1280x720
SCALE_1080_TO_720 = 720.0 / 1080.0


def scale_val(v: int | float) -> int:
    return int(round(v * SCALE_1080_TO_720))


def scale_point(pt: list[int] | tuple[int, int]) -> list[int]:
    return [scale_val(pt[0]), scale_val(pt[1])]


def scale_roi(x: int, y: int, w: int, h: int, pad: int = 0) -> list[int]:
    sx = max(0, scale_val(x) - pad)
    sy = max(0, scale_val(y) - pad)
    sw = scale_val(w) + pad * 2
    sh = scale_val(h) + pad * 2
    return [sx, sy, sw, sh]


def load_static_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_user_config(path: Path = USER_CONFIG_PATH) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


SECRETS_PATH = PROJECT_ROOT / "config" / "local_secrets.yaml"


def resolve_second_password() -> str:
    """读取三角洲账号的二级密码（G.T.I. 安全验证）。

    优先级：
    1. 环境变量 ``MAA_SECOND_PASSWORD``
    2. ``config/local_secrets.yaml`` 中的 ``second_password``（该文件已加入 .gitignore）

    未配置时返回空串；调用方应视为"无法自动验证"并跳过该操作，绝不猜测。
    """
    pwd = (os.environ.get("MAA_SECOND_PASSWORD") or "").strip()
    if pwd:
        return pwd
    try:
        if SECRETS_PATH.is_file():
            with SECRETS_PATH.open("r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            value = str(cfg.get("second_password") or "").strip()
            if value:
                return value
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------- 二级密码防锁号

# 二级密码通常有错误次数上限，无人值守（cron 每小时重启）时必须跨进程记住失败状态，
# 否则一旦密码写错，会被反复重试直到把账号试锁。
SECPWD_GUARD_PATH = PROJECT_ROOT / "config" / "secpwd_guard.json"
SECPWD_MAX_FAILS = 2
SECPWD_COOLDOWN_SEC = 6 * 3600


def _load_guard() -> dict[str, Any]:
    try:
        with SECPWD_GUARD_PATH.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_guard(data: dict[str, Any]) -> None:
    try:
        SECPWD_GUARD_PATH.parent.mkdir(parents=True, exist_ok=True)
        with SECPWD_GUARD_PATH.open("w", encoding="utf-8") as f:
            yaml.safe_dump(data, f, allow_unicode=True, sort_keys=True)
    except Exception:
        pass


def secpwd_guard_blocks() -> str:
    """返回非空字符串表示"现在不要再尝试二级密码"，字符串是原因。"""
    data = _load_guard()
    blocked_until = float(data.get("blocked_until") or 0)
    if blocked_until > time.time():
        left = int(blocked_until - time.time())
        return (
            f"二级密码已连续失败 {data.get('fail_count')} 次，"
            f"冷却中（还剩 {left // 60} 分钟），请人工确认密码后删除 "
            f"{SECPWD_GUARD_PATH.name} 或等待冷却结束"
        )
    return ""


def record_secpwd_result(ok: bool) -> None:
    """记录一次二级密码尝试结果；连续失败达到上限后进入冷却，防止把账号试锁。"""
    data = _load_guard()
    if ok:
        _save_guard({"fail_count": 0, "last_ts": time.time(), "blocked_until": 0})
        return
    fails = int(data.get("fail_count") or 0) + 1
    entry: dict[str, Any] = {"fail_count": fails, "last_ts": time.time(), "blocked_until": 0}
    if fails >= SECPWD_MAX_FAILS:
        entry["blocked_until"] = time.time() + SECPWD_COOLDOWN_SEC
        print(
            f"[SecPwd] 🛑 二级密码连续失败 {fails} 次，进入 {SECPWD_COOLDOWN_SEC // 3600} 小时冷却，"
            "期间不再自动尝试（避免账号被锁）"
        )
    _save_guard(entry)


def get_720p_coords(static_cfg: dict[str, Any]) -> dict[str, Any]:
    raw = static_cfg["departments_coords"]
    dash_720: dict[str, dict[str, Any]] = {}
    for dep, dc in raw["dash_page"].items():
        fx, fy = dc["free"]
        fw, fh = dc["free_size"]
        tx, ty = dc["timmer"]
        tw, th = dc["timmer_size"]
        dash_720[dep] = {
            "free_roi": scale_roi(fx, fy, fw, fh, pad=6),
            "click_point": scale_point([fx + fw // 2, fy + fh // 2]),
            "timer_roi": scale_roi(tx, ty, tw, th, pad=6),
        }

    return {
        "dash_page": dash_720,
        "list_black_spot": scale_point(raw.get("list_black_spot", [110, 540])),
    }


def resolve_wait_list(
    static_cfg: dict[str, Any], user_cfg: dict[str, Any]
) -> dict[str, tuple[str, str] | None]:
    wait_list: dict[str, tuple[str, str] | None] = {dep: None for dep in DEPARTMENTS}
    for dep in DEPARTMENTS:
        entries = user_cfg.get(dep)
        if not entries:
            continue
        target_name = entries[0][0]
        found = None
        for category, items in static_cfg["departments"][dep].items():
            if target_name in items:
                found = (category, target_name)
                break
        if found is None:
            raise ValueError(f"user_config.yaml 中 {dep} 的物品名未在 config.yaml 中找到: {target_name}")
        wait_list[dep] = found
    return wait_list


def consume_queue_item(department: str, path: Path = USER_CONFIG_PATH) -> None:
    """制造成功后按原 DeltaForceSS 规则扣减 user_config.yaml 中对应部门的首个物品数量。"""
    ryaml = YAML()
    ryaml.indent(mapping=2, sequence=4, offset=2)
    ryaml.preserve_quotes = True
    ryaml.width = 120

    with path.open("r", encoding="utf-8") as f:
        ucfg = ryaml.load(f)

    if not ucfg or not ucfg.get(department):
        return

    first_item = ucfg[department][0]
    quantity = int(first_item[1])
    if quantity in (0, 1):
        ucfg[department].pop(0)
    elif quantity > 1:
        first_item[1] = quantity - 1
    # quantity < 0 (如 -1) 表示无限循环制造，保持不变

    for key in ucfg:
        if isinstance(ucfg[key], list) and not ucfg[key]:
            ucfg[key] = None
        elif isinstance(ucfg[key], CommentedSeq):
            for item in ucfg[key]:
                if isinstance(item, list):
                    item.fa.set_flow_style()

    with path.open("w", encoding="utf-8") as f:
        ryaml.dump(ucfg, f)


def normalize_ocr_text(text: str) -> str:
    cleaned = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]", "", str(text or ""))
    cleaned = cleaned.replace("\u00a0", " ").replace("\u3000", " ")
    cleaned = cleaned.replace("番", "盔").replace("×", "x").replace("X", "X")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def best_match_item(ocr_text: str, reference: list[str]) -> tuple[str | None, float]:
    cleaned = normalize_ocr_text(ocr_text)
    if not cleaned:
        return None, 0.0
    max_score = 0.0
    best_item = None
    for item in reference:
        norm_item = normalize_ocr_text(item)
        score = float(fuzz.ratio(cleaned, norm_item))
        if score > max_score:
            max_score = score
            best_item = item
    return best_item, max_score


def parse_remain_seconds(time_text: str | None) -> int | None:
    if not time_text:
        return None
    m = re.search(r"(\d{1,2})\s*[:：]\s*(\d{2})\s*[:：]\s*(\d{2})", time_text)
    if not m:
        return None
    hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return hh * 3600 + mm * 60 + ss


def parse_price(price_text: str | None) -> int | None:
    if not price_text:
        return None
    digits = re.sub(r"[^\d]", "", price_text)
    if not digits:
        return None
    return int(digits)
