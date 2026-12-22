from __future__ import annotations

import re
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


def get_720p_coords(static_cfg: dict[str, Any]) -> dict[str, Any]:
    raw = static_cfg["departments_coords"]
    dash_720: dict[str, dict[str, Any]] = {}
    default_level_1080 = {
        "tech": ([188, 276], [132, 36]),
        "work": ([538, 276], [132, 36]),
        "medical": ([188, 628], [132, 36]),
        "armor": ([538, 628], [132, 36]),
    }
    for dep, dc in raw["dash_page"].items():
        fx, fy = dc["free"]
        fw, fh = dc["free_size"]
        tx, ty = dc["timmer"]
        tw, th = dc["timmer_size"]
        def_lv_pos, def_lv_sz = default_level_1080.get(dep, ([fx, max(0, fy - 160)], [132, 36]))
        lx, ly = dc.get("level", def_lv_pos)
        lw, lh = dc.get("level_size", def_lv_sz)
        dash_720[dep] = {
            "free_roi": scale_roi(fx, fy, fw, fh, pad=6),
            "click_point": scale_point([fx + fw // 2, fy + fh // 2]),
            "timer_roi": scale_roi(tx, ty, tw, th, pad=6),
            "level_roi": scale_roi(lx, ly, lw, lh, pad=4),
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
                if isinstance(item, CommentedSeq):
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


def parse_workbench_level(level_text: str | None) -> int | None:
    """
    解析特勤处主页面制造台卡片上的等级文字（如 'Lv.3' / 'Lv.1' / 'Lv.0' / '未解锁' / '未建造'）。
    返回 0..3；无法可靠识别时返回 None（调用方回退到配置等级，避免误跳过）。
    """
    cleaned = normalize_ocr_text(level_text or "")
    if not cleaned:
        return None
    if any(kw in cleaned for kw in ("未解锁", "未建造", "待建造", "暂未")):
        return 0
    m = re.search(r"(?:[lLiI1][vV])\s*[\.\s:：]?\s*([0-9])", cleaned)
    if m:
        val = int(m.group(1))
        return max(0, min(3, val))
    m_cn = re.search(r"([0-3])\s*级", cleaned)
    if m_cn:
        return int(m_cn.group(1))
    return None


def parse_price(price_text: str | None) -> int | None:
    if not price_text:
        return None
    digits = re.sub(r"[^\d]", "", price_text)
    if not digits:
        return None
    return int(digits)
