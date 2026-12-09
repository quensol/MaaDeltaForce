from __future__ import annotations

import json
import urllib.request


def format_webhook_message(message: str, keyword: str = "") -> str:
    """若配置了自定义关键词且正文尚未包含，则自动前置附加以满足钉钉/飞书等关键词校验。"""
    kw = str(keyword or "").strip()
    msg = str(message or "").strip()
    if kw and kw not in msg:
        return f"[{kw}] {msg}" if msg else kw
    return msg


def send_webhook_notification(
    webhook_url: str,
    title: str,
    message: str,
    *,
    keyword: str = "",
    timeout: float = 5.0,
) -> None:
    """发送兼容飞书 / 钉钉 / 企业微信 / 通用 JSON Webhook 的文本通知并校验平台返回状态码。"""
    url = str(webhook_url or "").strip()
    if not url:
        raise ValueError("Webhook 地址为空")

    full_msg = format_webhook_message(message, keyword=keyword)
    body = json.dumps(
        {
            "msg_type": "text",
            "msgtype": "text",
            "title": title,
            "content": {"text": full_msg},
            "text": {"content": full_msg},
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_bytes = resp.read() if hasattr(resp, "read") else b""

    raw = raw_bytes.decode("utf-8", errors="replace").strip() if raw_bytes else ""
    if not raw:
        return

    try:
        data = json.loads(raw)
    except ValueError:
        return

    if not isinstance(data, dict):
        return

    if "errcode" in data and int(data.get("errcode") or 0) != 0:
        raise RuntimeError(f"Webhook 返回错误 ({data.get('errcode')}): {data.get('errmsg') or raw}")
    if "code" in data and int(data.get("code") or 0) != 0:
        raise RuntimeError(f"Webhook 返回错误 ({data.get('code')}): {data.get('msg') or raw}")
    if "StatusCode" in data and int(data.get("StatusCode") or 0) != 0:
        raise RuntimeError(f"Webhook 返回错误 ({data.get('StatusCode')}): {data.get('StatusMessage') or raw}")
