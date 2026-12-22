"""云游戏多账号配置注册表、路径隔离与排程状态辅助模块。"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML

from agent.craft_service import DEPARTMENTS, PROJECT_ROOT, USER_CONFIG_PATH


DEFAULT_ACCOUNT_ID = "default"
DEFAULT_ACCOUNT_NAME = "默认主号"
ACCOUNTS_REGISTRY_PATH = PROJECT_ROOT / "config" / "accounts.json"
ACCOUNTS_CONFIG_ROOT = PROJECT_ROOT / "config" / "accounts"
SHELL_DIR = PROJECT_ROOT / "cloud-shell"
DEFAULT_PROD_CACHE_DIR = SHELL_DIR / "cache" / "start-qq" / "WebView2"
DEFAULT_DEV_CACHE_DIR = SHELL_DIR / "cache" / "dev" / "WebView2"
ACCOUNTS_CACHE_ROOT = SHELL_DIR / "cache" / "accounts"

VALID_PROFIT_LEVELS = ("all", "1", "2", "3")
VALID_PLAN_MODES = ("profit", "queue")

_ACCOUNT_YAML_TEMPLATE = """# 该文件保存当前账号的独立静态制造队列（全局通知与休眠参数共享根目录 user_config.yaml）
tech:
work:
medical:
armor:
"""


@dataclass
class CloudAccount:
    id: str
    name: str
    enabled: bool = True
    profit_level: str = "all"  # all | 1 | 2 | 3
    plan_mode: str = "profit"  # profit | queue
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AccountPaths:
    account_id: str
    account_name: str
    env_name: str
    shell_title: str
    shell_window_regex: str
    user_data_dir: Path
    user_config_path: Path
    bench_state_path: Path
    stash_alert_path: Path
    profit_exclude_path: Path
    profit_plan_path: Path
    captures_dir: Path
    capture_latest_path: Path


def normalize_account_id(account_id: str | None) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", str(account_id or "").strip())
    return cleaned or DEFAULT_ACCOUNT_ID


def normalize_profit_level(level: Any) -> str:
    s = str(level or "all").strip().lower()
    return s if s in VALID_PROFIT_LEVELS else "all"


def normalize_plan_mode(mode: Any) -> str:
    s = str(mode or "profit").strip().lower()
    return s if s in VALID_PLAN_MODES else "profit"


def _sanitize_title_name(name: str) -> str:
    cleaned = re.sub(r"[\r\n\t\[\]]+", " ", str(name or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:24] or "小号"


def _default_legacy_account() -> CloudAccount:
    """首次迁移时保留默认主号，并继承现有 gui_settings.json 的等级与规划模式。"""
    profit_level = "all"
    plan_mode = "profit"
    gs_path = PROJECT_ROOT / "config" / "gui_settings.json"
    if gs_path.is_file():
        try:
            gs = json.loads(gs_path.read_text(encoding="utf-8"))
            if isinstance(gs, dict):
                profit_level = normalize_profit_level(gs.get("profit_level", "all"))
                plan_mode = normalize_plan_mode(gs.get("plan_mode", "profit"))
        except Exception:
            pass
    return CloudAccount(
        id=DEFAULT_ACCOUNT_ID,
        name=DEFAULT_ACCOUNT_NAME,
        enabled=True,
        profit_level=profit_level,
        plan_mode=plan_mode,
        created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
    )


def load_accounts_registry(
    path: Path | None = None,
) -> tuple[str, list[CloudAccount]]:
    """读取多账号注册表；若尚不存在或损坏则自动补全默认主号，保证 100% 向后兼容。"""
    reg_path = ACCOUNTS_REGISTRY_PATH if path is None else path
    active_id = DEFAULT_ACCOUNT_ID
    accounts: list[CloudAccount] = []
    seen_ids: set[str] = set()

    if reg_path.is_file():
        try:
            raw = json.loads(reg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                active_id = normalize_account_id(raw.get("active_account_id"))
                raw_list = raw.get("accounts")
                if isinstance(raw_list, list):
                    for item in raw_list:
                        if not isinstance(item, dict):
                            continue
                        aid = normalize_account_id(item.get("id"))
                        if aid in seen_ids:
                            continue
                        seen_ids.add(aid)
                        name = str(item.get("name") or (DEFAULT_ACCOUNT_NAME if aid == DEFAULT_ACCOUNT_ID else aid)).strip()
                        accounts.append(
                            CloudAccount(
                                id=aid,
                                name=name or aid,
                                enabled=bool(item.get("enabled", True)),
                                profit_level=normalize_profit_level(item.get("profit_level", "all")),
                                plan_mode=normalize_plan_mode(item.get("plan_mode", "profit")),
                                created_at=str(item.get("created_at") or ""),
                            )
                        )
        except Exception:
            accounts = []
            seen_ids = set()

    if DEFAULT_ACCOUNT_ID not in seen_ids:
        accounts.insert(0, _default_legacy_account())
        seen_ids.add(DEFAULT_ACCOUNT_ID)

    if active_id not in seen_ids:
        active_id = accounts[0].id

    return active_id, accounts


def save_accounts_registry(
    active_account_id: str,
    accounts: list[CloudAccount],
    path: Path | None = None,
) -> None:
    """原子落盘多账号注册表。"""
    reg_path = ACCOUNTS_REGISTRY_PATH if path is None else path
    seen_ids: set[str] = set()
    cleaned: list[CloudAccount] = []
    for acc in accounts:
        aid = normalize_account_id(acc.id)
        if aid in seen_ids:
            continue
        seen_ids.add(aid)
        cleaned.append(
            CloudAccount(
                id=aid,
                name=str(acc.name or aid).strip() or aid,
                enabled=bool(acc.enabled),
                profit_level=normalize_profit_level(acc.profit_level),
                plan_mode=normalize_plan_mode(acc.plan_mode),
                created_at=acc.created_at or datetime.now().astimezone().isoformat(timespec="seconds"),
            )
        )
    if DEFAULT_ACCOUNT_ID not in seen_ids:
        cleaned.insert(0, _default_legacy_account())
        seen_ids.add(DEFAULT_ACCOUNT_ID)

    active_clean = normalize_account_id(active_account_id)
    if active_clean not in seen_ids:
        active_clean = DEFAULT_ACCOUNT_ID

    payload = {
        "active_account_id": active_clean,
        "accounts": [a.to_dict() for a in cleaned],
    }
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = reg_path.with_name(f"{reg_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, reg_path)


def get_account_by_id(
    account_id: str | None,
    path: Path | None = None,
) -> CloudAccount:
    aid = normalize_account_id(account_id)
    _, accounts = load_accounts_registry(path)
    for acc in accounts:
        if acc.id == aid:
            return acc
    return accounts[0]


def get_active_account(path: Path | None = None) -> CloudAccount:
    active_id, accounts = load_accounts_registry(path)
    for acc in accounts:
        if acc.id == active_id:
            return acc
    return accounts[0]


def set_active_account(account_id: str, path: Path | None = None) -> CloudAccount:
    aid = normalize_account_id(account_id)
    _, accounts = load_accounts_registry(path)
    target = next((a for a in accounts if a.id == aid), None)
    if target is None:
        raise KeyError(f"未找到账号: {account_id}")
    save_accounts_registry(target.id, accounts, path=path)
    return target


def create_account(
    name: str,
    *,
    profit_level: str = "all",
    plan_mode: str = "profit",
    enabled: bool = True,
    path: Path | None = None,
) -> CloudAccount:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("账号名称不能为空")

    active_id, accounts = load_accounts_registry(path)
    existing_ids = {a.id for a in accounts}
    new_id = f"acc_{uuid.uuid4().hex[:6]}"
    while new_id in existing_ids:
        new_id = f"acc_{uuid.uuid4().hex[:6]}"

    acc = CloudAccount(
        id=new_id,
        name=clean_name,
        enabled=bool(enabled),
        profit_level=normalize_profit_level(profit_level),
        plan_mode=normalize_plan_mode(plan_mode),
        created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
    )
    accounts.append(acc)
    save_accounts_registry(active_id, accounts, path=path)
    ensure_account_files(acc.id, account_name=acc.name)
    return acc


def update_account(
    account_id: str,
    *,
    name: str | None = None,
    enabled: bool | None = None,
    profit_level: str | None = None,
    plan_mode: str | None = None,
    path: Path | None = None,
) -> CloudAccount:
    aid = normalize_account_id(account_id)
    active_id, accounts = load_accounts_registry(path)
    target = next((a for a in accounts if a.id == aid), None)
    if target is None:
        raise KeyError(f"未找到账号: {account_id}")

    if name is not None:
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("账号名称不能为空")
        target.name = clean_name
    if enabled is not None:
        target.enabled = bool(enabled)
    if profit_level is not None:
        target.profit_level = normalize_profit_level(profit_level)
    if plan_mode is not None:
        target.plan_mode = normalize_plan_mode(plan_mode)

    save_accounts_registry(active_id, accounts, path=path)
    return target


def delete_account(
    account_id: str,
    *,
    delete_cache: bool = True,
    path: Path | None = None,
) -> bool:
    aid = normalize_account_id(account_id)
    if aid == DEFAULT_ACCOUNT_ID:
        raise ValueError("默认主号不可删除（但可重命名或关闭参与轮换）")

    active_id, accounts = load_accounts_registry(path)
    new_accounts = [a for a in accounts if a.id != aid]
    if len(new_accounts) == len(accounts):
        return False

    new_active = DEFAULT_ACCOUNT_ID if active_id == aid else active_id
    save_accounts_registry(new_active, new_accounts, path=path)

    cfg_dir = ACCOUNTS_CONFIG_ROOT / aid
    if cfg_dir.is_dir():
        shutil.rmtree(cfg_dir, ignore_errors=True)
    cap_dir = PROJECT_ROOT / "captures" / "accounts" / aid
    if cap_dir.is_dir():
        shutil.rmtree(cap_dir, ignore_errors=True)
    if delete_cache:
        cache_dir = ACCOUNTS_CACHE_ROOT / aid
        if cache_dir.is_dir():
            shutil.rmtree(cache_dir, ignore_errors=True)
    return True


def get_account_paths(
    account_id: str | None = DEFAULT_ACCOUNT_ID,
    env_name: str = "prod",
    *,
    account_name: str | None = None,
    registry_path: Path | None = None,
) -> AccountPaths:
    """
    解析指定账号在 prod/dev 环境下的全套隔离路径与外壳窗口标题/正则。
    默认主号 (default) 100% 沿用历史路径与窗口标题，老用户零迁移成本免重新登录。
    """
    reg_path = ACCOUNTS_REGISTRY_PATH if registry_path is None else registry_path
    aid = normalize_account_id(account_id)
    env = "dev" if str(env_name).lower() == "dev" else "prod"

    if aid == DEFAULT_ACCOUNT_ID:
        resolved_name = account_name or DEFAULT_ACCOUNT_NAME
        if account_name is None and reg_path.is_file():
            try:
                resolved_name = get_account_by_id(DEFAULT_ACCOUNT_ID, path=reg_path).name
            except Exception:
                resolved_name = DEFAULT_ACCOUNT_NAME
        shell_title = "DeltaForce CloudShell [DEV]" if env == "dev" else "DeltaForce CloudShell"
        shell_regex = r"^DeltaForce CloudShell \[DEV\]$" if env == "dev" else r"^DeltaForce CloudShell$"
        user_data_dir = DEFAULT_DEV_CACHE_DIR if env == "dev" else DEFAULT_PROD_CACHE_DIR
        captures_dir = PROJECT_ROOT / "captures" / ("dev" if env == "dev" else "")
        return AccountPaths(
            account_id=DEFAULT_ACCOUNT_ID,
            account_name=resolved_name,
            env_name=env,
            shell_title=shell_title,
            shell_window_regex=shell_regex,
            user_data_dir=user_data_dir,
            user_config_path=USER_CONFIG_PATH,
            bench_state_path=PROJECT_ROOT / "config" / "bench_state.json",
            stash_alert_path=PROJECT_ROOT / "config" / "stash_alert.json",
            profit_exclude_path=PROJECT_ROOT / "config" / "profit_exclude.json",
            profit_plan_path=PROJECT_ROOT / "config" / "profit_plan.json",
            captures_dir=captures_dir,
            capture_latest_path=captures_dir / "latest.png",
        )

    resolved_name = account_name
    if resolved_name is None:
        try:
            resolved_name = get_account_by_id(aid, path=reg_path).name
        except Exception:
            resolved_name = aid
    safe_name = _sanitize_title_name(resolved_name or aid)
    if env == "dev":
        shell_title = f"DeltaForce CloudShell [DEV] · {safe_name} [{aid}]"
        shell_regex = rf"^DeltaForce CloudShell \[DEV\].*\[{re.escape(aid)}\]$"
        user_data_dir = ACCOUNTS_CACHE_ROOT / aid / "dev" / "WebView2"
        captures_dir = PROJECT_ROOT / "captures" / "accounts" / aid / "dev"
    else:
        shell_title = f"DeltaForce CloudShell · {safe_name} [{aid}]"
        shell_regex = rf"^DeltaForce CloudShell (?!\[DEV\]).*\[{re.escape(aid)}\]$"
        user_data_dir = ACCOUNTS_CACHE_ROOT / aid / "WebView2"
        captures_dir = PROJECT_ROOT / "captures" / "accounts" / aid

    cfg_dir = ACCOUNTS_CONFIG_ROOT / aid
    return AccountPaths(
        account_id=aid,
        account_name=resolved_name or aid,
        env_name=env,
        shell_title=shell_title,
        shell_window_regex=shell_regex,
        user_data_dir=user_data_dir,
        user_config_path=cfg_dir / "user_config.yaml",
        bench_state_path=cfg_dir / "bench_state.json",
        stash_alert_path=cfg_dir / "stash_alert.json",
        profit_exclude_path=cfg_dir / "profit_exclude.json",
        profit_plan_path=cfg_dir / "profit_plan.json",
        captures_dir=captures_dir,
        capture_latest_path=captures_dir / "latest.png",
    )


def ensure_account_files(
    account_id: str,
    *,
    account_name: str | None = None,
    env_name: str = "prod",
) -> AccountPaths:
    paths = get_account_paths(account_id, env_name=env_name, account_name=account_name)
    paths.user_data_dir.mkdir(parents=True, exist_ok=True)
    paths.user_config_path.parent.mkdir(parents=True, exist_ok=True)
    if paths.account_id != DEFAULT_ACCOUNT_ID and not paths.user_config_path.is_file():
        paths.user_config_path.write_text(_ACCOUNT_YAML_TEMPLATE, encoding="utf-8")
    return paths


def load_effective_user_config(
    account_id: str | None = DEFAULT_ACCOUNT_ID,
    *,
    global_path: Path | None = None,
    registry_path: Path | None = None,
) -> dict[str, Any]:
    """
    合并读取生效配置：
    - 全局参数（Webhook、休眠阈值、保活间隔、满仓复检间隔）始终共享根目录 user_config.yaml
    - 四部门静态制造队列（tech / work / medical / armor）严格按账号隔离读取
    """
    g_path = USER_CONFIG_PATH if global_path is None else global_path
    base: dict[str, Any] = {}
    if g_path.is_file():
        try:
            loaded = yaml.safe_load(g_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                base = dict(loaded)
        except Exception:
            base = {}

    aid = normalize_account_id(account_id)
    if aid == DEFAULT_ACCOUNT_ID:
        return base

    paths = get_account_paths(aid, registry_path=registry_path)
    acc_data: dict[str, Any] = {}
    if paths.user_config_path.is_file():
        try:
            loaded = yaml.safe_load(paths.user_config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                acc_data = loaded
        except Exception:
            acc_data = {}

    merged = dict(base)
    for dep in DEPARTMENTS:
        merged[dep] = acc_data.get(dep)
    return merged


def save_account_department_queue(
    account_id: str,
    dep: str,
    entries: list[tuple[str, int]],
    *,
    registry_path: Path | None = None,
) -> Path:
    """将指定账号的单个部门静态制造队列写入对应 user_config.yaml（保留 YAML 注释与行内格式）。"""
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    paths = ensure_account_files(account_id)
    target_path = paths.user_config_path if paths.account_id != DEFAULT_ACCOUNT_ID else USER_CONFIG_PATH
    ryaml = YAML()
    ryaml.indent(mapping=2, sequence=4, offset=2)
    ryaml.preserve_quotes = True
    ryaml.width = 120

    if target_path.is_file():
        with target_path.open("r", encoding="utf-8") as f:
            ucfg = ryaml.load(f)
    else:
        ucfg = None
    if not isinstance(ucfg, dict):
        ucfg = CommentedMap()

    if not entries:
        ucfg[dep] = None
    else:
        seq = CommentedSeq()
        for name, qty in entries:
            row = CommentedSeq([str(name), int(qty)])
            row.fa.set_flow_style()
            seq.append(row)
        ucfg[dep] = seq

    target_path.parent.mkdir(parents=True, exist_ok=True)
    with target_path.open("w", encoding="utf-8") as f:
        ryaml.dump(ucfg, f)
    return target_path


def has_account_login_cache(account_id: str, env_name: str = "prod") -> bool:
    """粗略检测该账号是否已初始化过 WebView2 浏览器缓存（用于 UI 展示登录状态提示）。"""
    paths = get_account_paths(account_id, env_name=env_name)
    eb_dir = paths.user_data_dir / "EBWebView" / "Default"
    if not eb_dir.is_dir():
        return False
    for marker in ("Network", "Cookies", "Local Storage", "Preferences"):
        if (eb_dir / marker).exists():
            return True
    return False


def load_account_bench_summary(
    account_id: str,
    *,
    now: float | None = None,
    registry_path: Path | None = None,
) -> dict[str, Any]:
    """读取指定账号的工作台持久化状态与满仓告警，供账号管理页和轮换调度器使用。"""
    paths = get_account_paths(account_id, registry_path=registry_path)
    cur_now = time.time() if now is None else float(now)
    benches: dict[str, dict[str, Any]] = {
        dep: {"status": "unknown", "remaining_sec": 0, "finish_ts": 0.0, "note": ""}
        for dep in DEPARTMENTS
    }
    if paths.bench_state_path.is_file():
        try:
            data = json.loads(paths.bench_state_path.read_text(encoding="utf-8"))
            raw_benches = data.get("benches") if isinstance(data, dict) else None
            if isinstance(raw_benches, dict):
                for dep in DEPARTMENTS:
                    item = raw_benches.get(dep)
                    if not isinstance(item, dict):
                        continue
                    status = str(item.get("status") or "unknown")
                    finish_ts = float(item.get("finish_ts") or 0.0)
                    note = str(item.get("note") or "")
                    lv = item.get("level")
                    lv_val = int(lv) if isinstance(lv, int) and 0 <= lv <= 3 else None
                    if status == "crafting" and finish_ts > 0:
                        rem = int(round(finish_ts - cur_now))
                        if rem > 0:
                            benches[dep] = {
                                "status": "crafting",
                                "remaining_sec": rem,
                                "finish_ts": finish_ts,
                                "note": note or "制造中",
                                "level": lv_val,
                            }
                        else:
                            benches[dep] = {
                                "status": "completed",
                                "remaining_sec": 0,
                                "finish_ts": 0.0,
                                "note": "预计已完工，待领取",
                                "level": lv_val,
                            }
                    else:
                        benches[dep] = {
                            "status": status,
                            "remaining_sec": 0,
                            "finish_ts": 0.0,
                            "note": note,
                            "level": lv_val,
                        }
        except Exception:
            pass

    stash_alert: dict[str, Any] = {}
    if paths.stash_alert_path.is_file():
        try:
            raw_alert = json.loads(paths.stash_alert_path.read_text(encoding="utf-8"))
            if isinstance(raw_alert, dict):
                stash_alert = raw_alert
        except Exception:
            stash_alert = {}

    crafting_secs = [
        int(b["remaining_sec"])
        for b in benches.values()
        if b["status"] == "crafting" and int(b["remaining_sec"]) > 0
    ]
    actionable = any(b["status"] in ("idle", "completed", "unknown") for b in benches.values())
    all_stash_full = all(b["status"] == "stash_full" for b in benches.values())
    earliest_finish_ts = min(
        (float(b["finish_ts"]) for b in benches.values() if b["status"] == "crafting" and float(b["finish_ts"]) > 0),
        default=0.0,
    )
    if actionable:
        next_due_sec: int | None = 0
    elif crafting_secs:
        next_due_sec = min(crafting_secs)
    else:
        next_due_sec = None

    return {
        "account_id": paths.account_id,
        "benches": benches,
        "stash_alert": stash_alert,
        "has_stash_alert": bool((stash_alert.get("blocked_departments") or {})),
        "has_actionable": actionable,
        "all_stash_full": all_stash_full,
        "earliest_finish_ts": earliest_finish_ts,
        "next_due_sec": next_due_sec,
    }


def list_all_cloud_shell_window_regex(env_name: str = "prod") -> str:
    """匹配当前环境下任意账号的 DeltaForce CloudShell 外壳标题（用于多账号切换前清理残留外壳）。"""
    if str(env_name).lower() == "dev":
        return r"^DeltaForce CloudShell \[DEV\](?: .*)?$"
    return r"^DeltaForce CloudShell(?: (?!\[DEV\]).*)?$"
