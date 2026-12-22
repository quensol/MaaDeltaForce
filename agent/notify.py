"""统一 Webhook 推送模块（兼容飞书 / 钉钉 / 企业微信 / 通用 JSON Webhook）。

所有推送正文均统一携带 ``[maa]`` 前缀关键词（满足钉钉自定义关键词 <= 10 字符限制），并校验接口 JSON 响应体中的
``errcode`` / ``code`` / ``StatusCode`` 字段，避免钉钉/飞书返回 HTTP 200 业务错误时误判成功。
"""

from __future__ import annotations

import json
import urllib.request

WEBHOOK_KEYWORD = "maa"


def format_webhook_message(tag: str, body: str) -> str:
    """为推送正文统一添加 [maa] 关键词前缀。"""
    clean_tag = str(tag or "").strip().strip("[]")
    clean_body = str(body or "").strip()
    prefix = f"[{WEBHOOK_KEYWORD}]"
    if clean_tag:
        prefix = f"{prefix}[{clean_tag}]"
    if clean_body.startswith(f"[{WEBHOOK_KEYWORD}]"):
        return clean_body
    return f"{prefix} {clean_body}".strip()


def parse_webhook_response(raw_bytes: bytes) -> tuple[bool, str]:
    """解析常见 Webhook 平台返回的 JSON 业务状态码（兼容 HTTP 200 返回 errcode/code 报错）。"""
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return True, "发送成功"
    try:
        data = json.loads(text)
    except Exception:
        return True, "发送成功"
    if not isinstance(data, dict):
        return True, "发送成功"

    # 钉钉 / 企业微信: {"errcode": 0, "errmsg": "ok"}
    if "errcode" in data:
        try:
            code = int(data.get("errcode") or 0)
        except Exception:
            code = 0
        if code != 0:
            errmsg = str(data.get("errmsg") or "未知错误").strip()
            hint = ""
            if code == 310000 or "keyword" in errmsg.lower() or "关键词" in errmsg:
                hint = f"（请将机器人安全关键词设为 {WEBHOOK_KEYWORD}）"
            return False, f"Webhook 返回错误 (errcode={code}): {errmsg}{hint}"

    # 飞书 / Lark v2: {"code": 0, "msg": "success"} 或 {"StatusCode": 0, "StatusMessage": "success"}
    for key, msg_key in (("code", "msg"), ("StatusCode", "StatusMessage")):
        if key in data:
            try:
                code = int(data.get(key) or 0)
            except Exception:
                code = 0
            if code != 0:
                errmsg = str(data.get(msg_key) or data.get("msg") or "未知错误").strip()
                hint = ""
                if code == 19024 or "key word" in errmsg.lower() or "keyword" in errmsg.lower() or "关键词" in errmsg:
                    hint = f"（请将机器人安全关键词设为 {WEBHOOK_KEYWORD}）"
                return False, f"Webhook 返回错误 ({key}={code}): {errmsg}{hint}"

    return True, "发送成功"


def send_webhook_notification(
    webhook_url: str,
    *,
    title: str,
    message: str,
    timeout: float = 6.0,
) -> tuple[bool, str]:
    """发送统一格式 JSON Webhook 并校验 HTTP 状态与业务返回码。"""
    url = str(webhook_url or "").strip()
    if not url:
        return False, "请先填写 Webhook 地址"

    final_msg = message if WEBHOOK_KEYWORD in message else f"[{WEBHOOK_KEYWORD}] {message}"
    body = json.dumps(
        {
            "msg_type": "text",
            "msgtype": "text",
            "title": title,
            "content": {"text": final_msg},
            "text": {"content": final_msg},
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(4096)
        return parse_webhook_response(raw)
    except Exception as exc:
        return False, f"发送失败: {exc}"
