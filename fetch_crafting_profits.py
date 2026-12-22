"""三角洲行动特勤处制造收益数据获取工具 (moligod.com/crafting)。

支持直接从 https://moligod.com/api/market/special-ops-snapshot 拉取实时特勤处制造快照，
解包还原全部 4 个制造台（工作台 / 技术中心 / 制药台 / 防具台）的配方、成本、利润、
每小时收益及材料明细。

特性：
- Windows 环境下零第三方依赖（优先使用 cryptography / pycryptodome，缺失时自动回退 Windows 原生 bcrypt.dll）
- 与网页端完全一致的制造台等级耗时折算逻辑（支持指定 Lv.1 / Lv.2 / Lv.3 或 all 最高级）
- 支持终端表格展示、四台分栏 Top N 推荐、关键词筛选、JSON / CSV 导出，以及作为 Python 模块直接导入调用
"""

from __future__ import annotations

import argparse
import csv
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
import sys
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


SNAPSHOT_URL = "https://moligod.com/api/market/special-ops-snapshot"
SNAPSHOT_AAD = b"special-ops-snapshot-v1"
SNAPSHOT_VERSION = 1
GCM_NONCE_LEN = 12
GCM_TAG_LEN = 16
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PLACE_OPTIONS: tuple[dict[str, str], ...] = (
    {"id": "workbench", "label": "工作台", "dfauto": "work"},
    {"id": "tech", "label": "技术中心", "dfauto": "tech"},
    {"id": "pharmacy", "label": "制药台", "dfauto": "medical"},
    {"id": "armory", "label": "防具台", "dfauto": "armor"},
)
PLACE_LABELS: dict[str, str] = {item["id"]: item["label"] for item in PLACE_OPTIONS}
PLACE_TO_DFAUTO: dict[str, str] = {item["id"]: item["dfauto"] for item in PLACE_OPTIONS}
PLACE_ALIASES: dict[str, str] = {
    "all": "all",
    "全部": "all",
    "workbench": "workbench",
    "work": "workbench",
    "工作台": "workbench",
    "tech": "tech",
    "技术中心": "tech",
    "pharmacy": "pharmacy",
    "medical": "pharmacy",
    "制药台": "pharmacy",
    "armory": "armory",
    "armor": "armory",
    "防具台": "armory",
}

SORT_FIELDS: dict[str, str] = {
    "profit_per_hour": "每小时利润",
    "profit": "预估净利润",
    "today_max": "今日最高利润",
    "7d_max": "7日最高利润",
    "cost": "材料成本",
    "time": "耗时",
}


class _BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.ULONG),
        ("dwInfoVersion", wintypes.ULONG),
        ("pbNonce", ctypes.c_void_p),
        ("cbNonce", wintypes.ULONG),
        ("pbAuthData", ctypes.c_void_p),
        ("cbAuthData", wintypes.ULONG),
        ("pbTag", ctypes.c_void_p),
        ("cbTag", wintypes.ULONG),
        ("pbMacContext", ctypes.c_void_p),
        ("cbMacContext", wintypes.ULONG),
        ("cbAAD", ctypes.c_ulong),
        ("cbData", ctypes.c_ulonglong),
        ("dwFlags", wintypes.ULONG),
    ]


def _decrypt_aes_gcm_win(key: bytes, iv: bytes, ct_and_tag: bytes, aad: bytes) -> bytes:
    if len(ct_and_tag) < GCM_TAG_LEN:
        raise ValueError("Invalid AES-GCM payload: shorter than authentication tag")

    bcrypt = ctypes.WinDLL("bcrypt.dll")
    ntstatus = ctypes.c_long
    handle_ptr = ctypes.POINTER(wintypes.HANDLE)

    bcrypt.BCryptOpenAlgorithmProvider.argtypes = [
        handle_ptr,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.ULONG,
    ]
    bcrypt.BCryptOpenAlgorithmProvider.restype = ntstatus

    bcrypt.BCryptSetProperty.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.ULONG,
        wintypes.ULONG,
    ]
    bcrypt.BCryptSetProperty.restype = ntstatus

    bcrypt.BCryptGenerateSymmetricKey.argtypes = [
        wintypes.HANDLE,
        handle_ptr,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
        wintypes.ULONG,
    ]
    bcrypt.BCryptGenerateSymmetricKey.restype = ntstatus

    bcrypt.BCryptDecrypt.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
        wintypes.ULONG,
    ]
    bcrypt.BCryptDecrypt.restype = ntstatus

    bcrypt.BCryptDestroyKey.argtypes = [wintypes.HANDLE]
    bcrypt.BCryptDestroyKey.restype = ntstatus

    bcrypt.BCryptCloseAlgorithmProvider.argtypes = [wintypes.HANDLE, wintypes.ULONG]
    bcrypt.BCryptCloseAlgorithmProvider.restype = ntstatus

    h_alg = wintypes.HANDLE()
    h_key = wintypes.HANDLE()
    try:
        st = bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(h_alg), "AES", None, 0)
        if st != 0:
            raise OSError(f"BCryptOpenAlgorithmProvider failed: 0x{st & 0xFFFFFFFF:08X}")

        mode = ctypes.create_unicode_buffer("ChainingModeGCM")
        st = bcrypt.BCryptSetProperty(h_alg, "ChainingMode", mode, ctypes.sizeof(mode), 0)
        if st != 0:
            raise OSError(f"BCryptSetProperty(ChainingModeGCM) failed: 0x{st & 0xFFFFFFFF:08X}")

        key_buf = ctypes.create_string_buffer(key, len(key))
        st = bcrypt.BCryptGenerateSymmetricKey(
            h_alg, ctypes.byref(h_key), None, 0, key_buf, len(key), 0
        )
        if st != 0:
            raise OSError(f"BCryptGenerateSymmetricKey failed: 0x{st & 0xFFFFFFFF:08X}")

        ct = ct_and_tag[:-GCM_TAG_LEN]
        tag = ct_and_tag[-GCM_TAG_LEN:]
        iv_buf = ctypes.create_string_buffer(iv, len(iv))
        aad_buf = ctypes.create_string_buffer(aad, len(aad))
        tag_buf = ctypes.create_string_buffer(tag, len(tag))
        ct_buf = ctypes.create_string_buffer(ct, len(ct))
        out_buf = ctypes.create_string_buffer(max(len(ct), 1))

        auth_info = _BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO()
        auth_info.cbSize = ctypes.sizeof(auth_info)
        auth_info.dwInfoVersion = 1
        auth_info.pbNonce = ctypes.addressof(iv_buf)
        auth_info.cbNonce = len(iv)
        auth_info.pbAuthData = ctypes.addressof(aad_buf)
        auth_info.cbAuthData = len(aad)
        auth_info.pbTag = ctypes.addressof(tag_buf)
        auth_info.cbTag = len(tag)

        out_len = wintypes.ULONG(0)
        st = bcrypt.BCryptDecrypt(
            h_key,
            ct_buf,
            len(ct),
            ctypes.byref(auth_info),
            None,
            0,
            out_buf,
            len(ct),
            ctypes.byref(out_len),
            0,
        )
        if st != 0:
            raise OSError(f"BCryptDecrypt failed: 0x{st & 0xFFFFFFFF:08X}")
        return out_buf.raw[: out_len.value]
    finally:
        if h_key:
            bcrypt.BCryptDestroyKey(h_key)
        if h_alg:
            bcrypt.BCryptCloseAlgorithmProvider(h_alg, 0)


def decrypt_aes_gcm(key: bytes, iv: bytes, ct_and_tag: bytes, aad: bytes) -> bytes:
    """使用可用后端解密 AES-256-GCM 数据。"""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # type: ignore

        return AESGCM(key).decrypt(iv, ct_and_tag, aad)
    except ImportError:
        pass

    for mod_name in ("Crypto.Cipher.AES", "Cryptodome.Cipher.AES"):
        try:
            aes_mod = __import__(mod_name, fromlist=["new", "MODE_GCM"])
            cipher = aes_mod.new(key, aes_mod.MODE_GCM, nonce=iv)
            cipher.update(aad)
            return cipher.decrypt_and_verify(ct_and_tag[:-GCM_TAG_LEN], ct_and_tag[-GCM_TAG_LEN:])
        except ImportError:
            continue

    if sys.platform == "win32":
        return _decrypt_aes_gcm_win(key, iv, ct_and_tag, aad)

    raise RuntimeError(
        "未找到可用的 AES-GCM 解密库，请安装 cryptography（pip install cryptography）。"
    )


def decode_snapshot_payload(raw_bytes: bytes, wire_key: str) -> dict[str, Any]:
    """解包 /api/market/special-ops-snapshot 返回的二进制快照。"""
    if len(raw_bytes) <= 1 + GCM_NONCE_LEN + GCM_TAG_LEN or raw_bytes[0] != SNAPSHOT_VERSION:
        raise ValueError(
            f"不支持的快照格式 (version={raw_bytes[0] if raw_bytes else 'empty'}, len={len(raw_bytes)})"
        )
    iv = raw_bytes[1 : 1 + GCM_NONCE_LEN]
    ct_and_tag = raw_bytes[1 + GCM_NONCE_LEN :]
    aes_key = hashlib.sha256(wire_key.encode("utf-8")).digest()
    compressed = decrypt_aes_gcm(aes_key, iv, ct_and_tag, SNAPSHOT_AAD)
    return json.loads(gzip.decompress(compressed).decode("utf-8"))


def fetch_snapshot(url: str = SNAPSHOT_URL, timeout: float = 15.0) -> dict[str, Any]:
    """拉取并解析 moligod.com 特勤处制造收益完整快照（优先直连绕过残留死代理，失败再回退系统代理）。"""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/octet-stream, */*",
            "Referer": "https://moligod.com/crafting",
        },
    )
    direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    default_opener = urllib.request.build_opener()
    last_url_err: urllib.error.URLError | None = None

    for opener in (direct_opener, default_opener):
        try:
            with opener.open(req, timeout=timeout) as resp:
                wire_key = resp.headers.get("x-special-ops-key") or ""
                if not wire_key:
                    raise RuntimeError("响应缺少 x-special-ops-key 请求头，接口格式可能已变化。")
                raw = resp.read()
                payload = decode_snapshot_payload(raw, wire_key)
                payload["_meta"] = {
                    "source_url": url,
                    "fetched_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                    "wire": resp.headers.get("x-special-ops-wire"),
                    "ttl": resp.headers.get("x-special-ops-ttl"),
                    "generated_at_header": resp.headers.get("x-special-ops-generated-at"),
                }
                return payload
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"HTTP 请求失败: {exc.code} {exc.reason} ({url})") from exc
        except urllib.error.URLError as exc:
            last_url_err = exc
            continue

    raise RuntimeError(f"网络连接失败: {last_url_err.reason if last_url_err else '未知错误'} ({url})") from last_url_err


def format_duration(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
        return "--"
    total = round(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    if secs > 0 or not parts:
        parts.append(f"{secs}s")
    return "".join(parts)


def compute_profit_per_hour(profit: Any, period_hours: Any) -> float | None:
    if (
        not isinstance(profit, (int, float))
        or not math.isfinite(profit)
        or not isinstance(period_hours, (int, float))
        or not math.isfinite(period_hours)
        or period_hours <= 0
    ):
        return None
    return float(profit) / float(period_hours)


def normalize_recipe(recipe: dict[str, Any], level: int | str = "all") -> dict[str, Any] | None:
    """按指定制造台等级折算配方耗时与每小时利润（与网页端一致）。"""
    required_level = int(recipe.get("required_level") or 1)
    if level != "all":
        target_level = int(level)
        if target_level <= 0 or required_level > target_level:
            return None
    else:
        target_level = None

    durations_by_level = recipe.get("durations_by_level") or {}
    valid_levels = sorted(
        int(k)
        for k in durations_by_level.keys()
        if str(k).isdigit() and required_level <= int(k) <= 3
    )
    active_level = (valid_levels[-1] if valid_levels else None) if target_level is None else target_level
    level_entry = durations_by_level.get(str(active_level)) if active_level is not None else None

    result = dict(recipe)
    if isinstance(level_entry, dict) and (level_entry.get("duration_seconds") or 0) > 0:
        duration_seconds = int(level_entry["duration_seconds"])
        period_hours = duration_seconds / 3600.0
        result["active_facility_level"] = active_level
        result["duration_seconds"] = duration_seconds
        result["period"] = format_duration(duration_seconds)
        result["period_hours"] = period_hours
    else:
        result["active_facility_level"] = active_level or required_level
        period_hours = result.get("period_hours")

    profit_per_hour = compute_profit_per_hour(result.get("estimated_profit"), period_hours)
    result["profit_per_hour"] = round(profit_per_hour, 2) if profit_per_hour is not None else None
    place = str(result.get("place") or "")
    result["place_label"] = PLACE_LABELS.get(place, place)
    result["dfauto_department"] = PLACE_TO_DFAUTO.get(place, place)
    return result


def matches_search(recipe: dict[str, Any], keyword: str) -> bool:
    query = keyword.strip().lower()
    if not query:
        return True
    haystacks: list[Any] = [
        recipe.get("output_display_name"),
        recipe.get("output_name"),
        recipe.get("output_object_id"),
        recipe.get("formula_id"),
        recipe.get("place_label"),
    ]
    for mat in recipe.get("materials") or []:
        haystacks.extend([mat.get("display_name"), mat.get("name"), mat.get("object_id")])
    return any(query in str(item or "").lower() for item in haystacks)


def _sort_key_value(recipe: dict[str, Any], sort_by: str) -> float | None:
    if sort_by == "profit_per_hour":
        val = recipe.get("profit_per_hour")
    elif sort_by == "profit":
        val = recipe.get("estimated_profit")
    elif sort_by == "today_max":
        val = recipe.get("today_max_profit")
    elif sort_by == "7d_max":
        val = recipe.get("seven_day_max_profit")
    elif sort_by == "cost":
        val = recipe.get("estimated_material_cost")
    elif sort_by == "time":
        val = recipe.get("period_hours")
    else:
        raise ValueError(f"不支持的排序字段: {sort_by}")

    if isinstance(val, (int, float)) and math.isfinite(val):
        return float(val)
    return None


def query_recipes(
    snapshot: dict[str, Any],
    *,
    place: str = "all",
    level: int | str = "all",
    search: str = "",
    complete_only: bool = False,
    sort_by: str = "profit_per_hour",
    ascending: bool = False,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """筛选并排序特勤处配方列表。"""
    canonical_place = PLACE_ALIASES.get(place.strip().lower(), place.strip().lower())
    if canonical_place != "all" and canonical_place not in PLACE_LABELS:
        valid = ", ".join(sorted(PLACE_ALIASES.keys()))
        raise ValueError(f"未知的场所 '{place}'，可选值: {valid}")

    items: list[dict[str, Any]] = []
    for raw in snapshot.get("recipes") or []:
        if canonical_place != "all" and raw.get("place") != canonical_place:
            continue
        norm = normalize_recipe(raw, level=level)
        if norm is None:
            continue
        if complete_only and int(norm.get("missing_price_count") or 0) > 0:
            continue
        if not matches_search(norm, search):
            continue
        items.append(norm)

    def sort_key(item: dict[str, Any]) -> tuple[int, float, int]:
        val = _sort_key_value(item, sort_by)
        if val is None:
            return (1, 0.0, int(item.get("id") or 0))
        return (0, val if ascending else -val, int(item.get("id") or 0))

    items.sort(key=sort_key)
    if limit is not None and limit > 0:
        return items[:limit]
    return items


def recommend_best_per_place(
    snapshot: dict[str, Any],
    *,
    level: int | str = "all",
    level_by_place: dict[str, int | str] | None = None,
    sort_by: str = "profit_per_hour",
    complete_only: bool = True,
    top_n: int = 5,
) -> dict[str, list[dict[str, Any]]]:
    """按 4 个制造台分别返回收益最高的 Top N 配方（支持按制造台传入独立等级，0 级直接返回空列表）。"""
    result: dict[str, list[dict[str, Any]]] = {}
    for option in PLACE_OPTIONS:
        place_id = option["id"]
        dep_key = option["dfauto"]
        eff_level: int | str = level
        if level_by_place:
            if place_id in level_by_place and level_by_place[place_id] is not None:
                eff_level = level_by_place[place_id]
            elif dep_key in level_by_place and level_by_place[dep_key] is not None:
                eff_level = level_by_place[dep_key]
        if eff_level != "all" and int(eff_level) <= 0:
            result[place_id] = []
            continue
        result[place_id] = query_recipes(
            snapshot,
            place=place_id,
            level=eff_level,
            complete_only=complete_only,
            sort_by=sort_by,
            ascending=(sort_by == "time"),
            limit=top_n,
        )
    return result


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad_cell(text: str, target_width: int, align: str = "left") -> str:
    cur = _display_width(text)
    pad = max(0, target_width - cur)
    if align == "right":
        return (" " * pad) + text
    if align == "center":
        left = pad // 2
        return (" " * left) + text + (" " * (pad - left))
    return text + (" " * pad)


def _fmt_currency(val: Any) -> str:
    if not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0:
        return "--"
    return f"{round(val):,}"


def _fmt_signed(val: Any) -> str:
    if not isinstance(val, (int, float)) or not math.isfinite(val):
        return "--"
    rounded = round(val)
    sign = "+" if rounded > 0 else ""
    return f"{sign}{rounded:,}"


def _format_materials_brief(recipe: dict[str, Any]) -> str:
    parts: list[str] = []
    for mat in recipe.get("materials") or []:
        name = mat.get("display_name") or mat.get("name") or "?"
        cnt = mat.get("required_count") or 1
        price = _fmt_currency(mat.get("current_price"))
        parts.append(f"{name}x{cnt}({price})")
    return " + ".join(parts)


def render_table(recipes: list[dict[str, Any]], *, show_place: bool = True, show_materials: bool = False) -> str:
    if not recipes:
        return "（无匹配配方）"

    columns: list[tuple[str, str]] = [("#", "right")]
    if show_place:
        columns.append(("场所", "left"))
    columns.extend(
        [
            ("产物", "left"),
            ("数量", "right"),
            ("等级", "center"),
            ("耗时", "right"),
            ("材料成本", "right"),
            ("预估净利润", "right"),
            ("每小时利润", "right"),
            ("今日最高", "right"),
            ("7日最高", "right"),
            ("价格更新", "left"),
        ]
    )
    if show_materials:
        columns.append(("所需材料", "left"))

    rows: list[list[str]] = []
    for idx, item in enumerate(recipes, start=1):
        name = str(item.get("output_display_name") or item.get("output_name") or "")
        if int(item.get("missing_price_count") or 0) > 0:
            name = f"{name} [缺价]"
        row: list[str] = [str(idx)]
        if show_place:
            row.append(str(item.get("place_label") or item.get("place") or ""))
        row.extend(
            [
                name,
                f"x{item.get('per_count') or 1}",
                f"Lv.{item.get('required_level') or '?'}",
                str(item.get("period") or "--"),
                _fmt_currency(item.get("estimated_material_cost")),
                _fmt_signed(item.get("estimated_profit")),
                _fmt_signed(item.get("profit_per_hour")),
                _fmt_signed(item.get("today_max_profit")),
                _fmt_signed(item.get("seven_day_max_profit")),
                str(item.get("output_last_update") or item.get("updated_at") or "--"),
            ]
        )
        if show_materials:
            row.append(_format_materials_brief(item))
        rows.append(row)

    widths = [
        max(_display_width(header), *( _display_width(r[col_idx]) for r in rows ))
        for col_idx, (header, _) in enumerate(columns)
    ]

    header_line = "  ".join(
        _pad_cell(header, widths[i], align) for i, (header, align) in enumerate(columns)
    )
    sep_line = "  ".join("-" * widths[i] for i in range(len(columns)))
    body_lines = [
        "  ".join(_pad_cell(row[i], widths[i], columns[i][1]) for i in range(len(columns)))
        for row in rows
    ]
    return "\n".join([header_line, sep_line, *body_lines])


def export_csv(recipes: list[dict[str, Any]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "id",
        "formula_id",
        "place",
        "place_label",
        "dfauto_department",
        "required_level",
        "active_facility_level",
        "output_display_name",
        "output_object_id",
        "output_grade",
        "per_count",
        "output_current_price",
        "period",
        "period_hours",
        "duration_seconds",
        "estimated_material_cost",
        "estimated_revenue",
        "estimated_fee",
        "fee_rate",
        "estimated_profit",
        "profit_per_hour",
        "today_max_profit",
        "seven_day_max_profit",
        "missing_price_count",
        "output_last_update",
        "materials_summary",
    ]
    with output_path.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=fieldnames)
        writer.writeheader()
        for item in recipes:
            row = {k: item.get(k) for k in fieldnames if k != "materials_summary"}
            row["materials_summary"] = _format_materials_brief(item)
            writer.writerow(row)


def _format_generated_time(snapshot: dict[str, Any]) -> str:
    ts_ms = snapshot.get("generated_at")
    if isinstance(ts_ms, (int, float)) and ts_ms > 0:
        dt = datetime.fromtimestamp(ts_ms / 1000.0).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    return "--"


def _parse_level(value: str) -> int | str:
    cleaned = value.strip().lower()
    if cleaned in ("all", "全部"):
        return "all"
    if cleaned in ("1", "2", "3"):
        return int(cleaned)
    raise argparse.ArgumentTypeError("制造台等级仅支持 all / 1 / 2 / 3")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="获取三角洲行动特勤处制造收益列表数据 (moligod.com/crafting)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python fetch_crafting_profits.py --recommend\n"
            "  python fetch_crafting_profits.py -p workbench -l 3 -s profit_per_hour -n 20\n"
            "  python fetch_crafting_profits.py -q 9x39 --materials\n"
            "  python fetch_crafting_profits.py --complete-only --csv crafting_profits.csv\n"
            "  python fetch_crafting_profits.py --raw --json snapshot_raw.json\n"
        ),
    )
    parser.add_argument(
        "-p",
        "--place",
        default="all",
        help="筛选场所: all / workbench(work/工作台) / tech(技术中心) / pharmacy(medical/制药台) / armory(armor/防具台)",
    )
    parser.add_argument(
        "-l",
        "--level",
        type=_parse_level,
        default="all",
        help="制造台等级: all(默认，按最高可用等级折算耗时) / 1 / 2 / 3",
    )
    parser.add_argument(
        "-s",
        "--sort",
        choices=list(SORT_FIELDS.keys()),
        default="profit_per_hour",
        help="排序字段 (默认: profit_per_hour 每小时利润)",
    )
    order_group = parser.add_mutually_exclusive_group()
    order_group.add_argument(
        "--asc",
        action="store_true",
        help="按升序排列",
    )
    order_group.add_argument(
        "--desc",
        action="store_true",
        help="按降序排列",
    )
    parser.add_argument(
        "-q",
        "--search",
        default="",
        help="关键词搜索（匹配产物名、材料名、object_id、formula_id）",
    )
    parser.add_argument(
        "--complete-only",
        action="store_true",
        help="只保留价格完整的配方（排除缺价项）",
    )
    parser.add_argument(
        "-n",
        "--top",
        type=int,
        default=None,
        help="最多返回/展示条数（0 表示全部；默认普通模式 20，--recommend 模式每台 5 条）",
    )
    parser.add_argument(
        "--recommend",
        action="store_true",
        help="按 4 个制造台分别展示收益最高的推荐列表（默认排除缺价项）",
    )
    parser.add_argument(
        "--materials",
        action="store_true",
        help="在表格中显示配方所需材料及单价明细",
    )
    parser.add_argument(
        "--json",
        nargs="?",
        const="-",
        default=None,
        metavar="PATH",
        help="以 JSON 输出（不带路径则打印到终端，带路径则保存到文件）",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="配合 --json 导出接口原始完整快照（含 recipes 与 place_levels）",
    )
    parser.add_argument(
        "--csv",
        default=None,
        metavar="PATH",
        help="导出当前筛选结果到 CSV 文件（UTF-8 BOM，可直接用 Excel 打开）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="网络请求超时秒数 (默认: 15)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        snapshot = fetch_snapshot(timeout=args.timeout)
    except Exception as exc:
        print(f"[ERROR] 获取特勤处制造数据失败: {exc}", file=sys.stderr)
        return 1

    if args.raw:
        text = json.dumps(snapshot, ensure_ascii=False, indent=2)
        if args.json is None or args.json == "-":
            print(text)
        else:
            out_path = Path(args.json)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(text, encoding="utf-8")
            print(f"已导出原始完整快照（共 {len(snapshot.get('recipes') or [])} 条配方）-> {out_path.resolve()}")
        return 0

    if args.asc:
        ascending = True
    elif args.desc:
        ascending = False
    else:
        ascending = args.sort == "time"

    if args.recommend:
        top_n = 5 if args.top is None else args.top
        grouped: dict[str, list[dict[str, Any]]] = {}
        for option in PLACE_OPTIONS:
            pid = option["id"]
            grouped[pid] = query_recipes(
                snapshot,
                place=pid,
                level=args.level,
                search=args.search,
                complete_only=True,
                sort_by=args.sort,
                ascending=ascending,
                limit=top_n if top_n > 0 else None,
            )
        flat = [item for option in PLACE_OPTIONS for item in grouped[option["id"]]]

        if args.csv:
            out_csv = Path(args.csv)
            export_csv(flat, out_csv)
            print(f"已导出 CSV（{len(flat)} 条）-> {out_csv.resolve()}", file=sys.stderr if args.json == "-" else sys.stdout)

        if args.json is not None:
            payload = {
                "generated_at": snapshot.get("generated_at"),
                "generated_at_text": _format_generated_time(snapshot),
                "level": args.level,
                "sort_by": args.sort,
                "recommendations": grouped,
            }
            text = json.dumps(payload, ensure_ascii=False, indent=2)
            if args.json == "-":
                print(text)
            else:
                out_json = Path(args.json)
                out_json.parent.mkdir(parents=True, exist_ok=True)
                out_json.write_text(text, encoding="utf-8")
                print(f"已导出 JSON -> {out_json.resolve()}")
            return 0

        print(
            f"三角洲特勤处制造收益推荐 | 快照时间: {_format_generated_time(snapshot)} | "
            f"总配方: {len(snapshot.get('recipes') or [])} | 等级: {args.level} | 排序: {SORT_FIELDS[args.sort]}"
        )
        for option in PLACE_OPTIONS:
            pid = option["id"]
            label = option["label"]
            df_dept = option["dfauto"]
            print(f"\n=== {label} ({pid} / user_config: {df_dept}) ===")
            print(render_table(grouped[pid], show_place=False, show_materials=args.materials))
        return 0

    limit = 20 if args.top is None else (None if args.top <= 0 else args.top)
    # When exporting to JSON/CSV without explicit --top, export all matching rows.
    if args.top is None and (args.json is not None or args.csv is not None):
        limit = None

    recipes = query_recipes(
        snapshot,
        place=args.place,
        level=args.level,
        search=args.search,
        complete_only=args.complete_only,
        sort_by=args.sort,
        ascending=ascending,
        limit=limit,
    )

    if args.csv:
        out_csv = Path(args.csv)
        export_csv(recipes, out_csv)
        print(f"已导出 CSV（{len(recipes)} 条）-> {out_csv.resolve()}", file=sys.stderr if args.json == "-" else sys.stdout)

    if args.json is not None:
        payload = {
            "generated_at": snapshot.get("generated_at"),
            "generated_at_text": _format_generated_time(snapshot),
            "total_matched": len(recipes),
            "filters": {
                "place": args.place,
                "level": args.level,
                "search": args.search,
                "complete_only": args.complete_only,
                "sort_by": args.sort,
                "ascending": ascending,
            },
            "recipes": recipes,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        if args.json == "-":
            print(text)
        else:
            out_json = Path(args.json)
            out_json.parent.mkdir(parents=True, exist_ok=True)
            out_json.write_text(text, encoding="utf-8")
            print(f"已导出 JSON（{len(recipes)} 条）-> {out_json.resolve()}")
        return 0

    canonical_place = PLACE_ALIASES.get(args.place.strip().lower(), args.place)
    place_title = "全部场所" if canonical_place == "all" else PLACE_LABELS.get(canonical_place, canonical_place)
    print(
        f"三角洲特勤处制造收益列表 | 快照时间: {_format_generated_time(snapshot)} | "
        f"场所: {place_title} | 等级: {args.level} | 排序: {SORT_FIELDS[args.sort]} | "
        f"展示: {len(recipes)} 条"
    )
    print()
    print(
        render_table(
            recipes,
            show_place=(canonical_place == "all"),
            show_materials=args.materials,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
