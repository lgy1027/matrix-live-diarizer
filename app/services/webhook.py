"""Privacy-first SSRF-safe webhook dispatcher for meeting and note events."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.services.llm_gateway import _validate_endpoint
from app.services.secret_store import decrypt_secret, encrypt_secret

logger = logging.getLogger(__name__)

WEBHOOK_PREFIX = "webhook."
DEFAULT_WEBHOOK_EVENTS = ["meeting.completed", "note.generated"]
SUPPORTED_WEBHOOK_FORMATS = {"generic", "feishu", "dingtalk", "slack"}


def get_webhook_config(settings_repo: Any, *, mask_secret: bool = True) -> dict[str, Any]:
    """Read webhook configuration from SettingsRepository."""
    if settings_repo is None:
        return {
            "enabled": False,
            "url": "",
            "format": "generic",
            "allow_public": False,
            "events": list(DEFAULT_WEBHOOK_EVENTS),
            "has_secret": False,
        }
    values = (
        settings_repo.get_by_prefix(WEBHOOK_PREFIX)
        if hasattr(settings_repo, "get_by_prefix")
        else {}
    )
    enabled = str(values.get(f"{WEBHOOK_PREFIX}enabled") or "").lower() in {"1", "true", "yes", "on"}
    url = str(values.get(f"{WEBHOOK_PREFIX}url") or "").strip()
    fmt = str(values.get(f"{WEBHOOK_PREFIX}format") or "generic").strip().lower()
    if fmt not in SUPPORTED_WEBHOOK_FORMATS:
        fmt = "generic"
    allow_public = str(values.get(f"{WEBHOOK_PREFIX}allow_public") or "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    raw_events = str(values.get(f"{WEBHOOK_PREFIX}events") or "").strip()
    events = [e.strip() for e in raw_events.split(",") if e.strip()] if raw_events else list(DEFAULT_WEBHOOK_EVENTS)
    raw_secret = values.get(f"{WEBHOOK_PREFIX}secret") or ""
    secret = decrypt_secret(raw_secret) if raw_secret else ""

    out: dict[str, Any] = {
        "enabled": enabled,
        "url": url,
        "format": fmt,
        "allow_public": allow_public,
        "events": events,
        "has_secret": bool(secret),
    }
    if not mask_secret:
        out["secret"] = secret
    return out


def save_webhook_config(
    settings_repo: Any,
    *,
    enabled: bool,
    url: str,
    allow_public: bool,
    fmt: str = "generic",
    events: list[str] | None = None,
    secret: str | None = None,
    clear_secret: bool = False,
) -> dict[str, Any]:
    """Validate and persist webhook configuration."""
    cleaned_url = (url or "").strip()
    if enabled or cleaned_url:
        _validate_endpoint(
            cleaned_url, allow_public=allow_public, allowed_hosts=()
        )
    cleaned_fmt = (fmt or "generic").strip().lower()
    if cleaned_fmt not in SUPPORTED_WEBHOOK_FORMATS:
        raise ValueError(f"不支持的 Webhook 格式: {fmt}")

    selected_events = [e.strip() for e in (events or DEFAULT_WEBHOOK_EVENTS) if e and e.strip()]
    if not selected_events:
        selected_events = list(DEFAULT_WEBHOOK_EVENTS)

    settings_repo.set(f"{WEBHOOK_PREFIX}enabled", "true" if enabled else "false")
    settings_repo.set(f"{WEBHOOK_PREFIX}url", cleaned_url)
    settings_repo.set(f"{WEBHOOK_PREFIX}format", cleaned_fmt)
    settings_repo.set(f"{WEBHOOK_PREFIX}allow_public", "true" if allow_public else "false")
    settings_repo.set(f"{WEBHOOK_PREFIX}events", ",".join(selected_events))

    if clear_secret:
        settings_repo.delete(f"{WEBHOOK_PREFIX}secret")
    elif secret is not None and secret.strip():
        settings_repo.set(f"{WEBHOOK_PREFIX}secret", encrypt_secret(secret.strip()))

    return get_webhook_config(settings_repo, mask_secret=True)


def _sign_payload(secret: str, body_bytes: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _format_event_summary(event: str, payload: dict[str, Any]) -> tuple[str, str]:
    if event == "meeting.completed":
        title = str(payload.get("title") or payload.get("meeting_id") or "会议记录")
        dur = payload.get("duration_sec")
        dur_text = f"（时长 {int(round(float(dur)))} 秒）" if dur is not None else ""
        return "会议转写完成", f"【会议转写完成】{title}{dur_text}"
    if event == "note.generated":
        note_type = str(payload.get("note_type") or "note")
        meeting_id = str(payload.get("meeting_id") or "")
        return "会议产出已生成", f"【会议产出已生成】类型：{note_type}（会议：{meeting_id}）"
    if event == "webhook.test":
        return "Matrix Live Diarizer 测试", str(payload.get("message") or "Matrix Live Diarizer webhook test")
    return f"Matrix 事件: {event}", json.dumps({"event": event, "data": payload}, ensure_ascii=False)


def build_webhook_delivery(
    cfg: dict[str, Any],
    event: str,
    payload: dict[str, Any],
    *,
    now_sec: int | None = None,
) -> tuple[str, dict[str, str], bytes]:
    """Build target URL, headers, and JSON body for the configured webhook format."""
    ts = int(time.time()) if now_sec is None else int(now_sec)
    target_url = cfg["url"]
    fmt = cfg.get("format") or "generic"
    secret = cfg.get("secret") or ""
    headers = {"Content-Type": "application/json", "X-Matrix-Event": event}

    if fmt == "feishu":
        _, text = _format_event_summary(event, payload)
        body: dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
        if secret:
            string_to_sign = f"{ts}\n{secret}".encode("utf-8")
            sign = base64.b64encode(
                hmac.new(string_to_sign, b"", digestmod=hashlib.sha256).digest()
            ).decode("utf-8")
            body["timestamp"] = str(ts)
            body["sign"] = sign
        return target_url, headers, json.dumps(body, ensure_ascii=False).encode("utf-8")

    if fmt == "dingtalk":
        title, text = _format_event_summary(event, payload)
        body = {
            "msgtype": "markdown",
            "markdown": {"title": title, "text": f"### {title}\n\n{text}"},
        }
        if secret:
            ts_ms = ts * 1000
            string_to_sign = f"{ts_ms}\n{secret}".encode("utf-8")
            sign = quote_plus(
                base64.b64encode(
                    hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
                ).decode("utf-8")
            )
            sep = "&" if "?" in target_url else "?"
            target_url = f"{target_url}{sep}timestamp={ts_ms}&sign={sign}"
        return target_url, headers, json.dumps(body, ensure_ascii=False).encode("utf-8")

    if fmt == "slack":
        _, text = _format_event_summary(event, payload)
        return target_url, headers, json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")

    envelope = {
        "event": event,
        "timestamp": ts,
        "data": payload,
    }
    body_bytes = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
    if secret:
        headers["X-Matrix-Signature"] = _sign_payload(secret, body_bytes)
    return target_url, headers, body_bytes


async def dispatch_webhook_event(
    settings_repo: Any,
    event: str,
    payload: dict[str, Any],
    *,
    force: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Send a signed JSON webhook event if enabled and subscribed."""
    cfg = get_webhook_config(settings_repo, mask_secret=False)
    if not force:
        if not cfg["enabled"] or not cfg["url"]:
            return {"sent": False, "reason": "disabled"}
        if event not in cfg["events"]:
            return {"sent": False, "reason": "event_filtered"}
    elif not cfg["url"]:
        raise ValueError("Webhook URL 不能为空")

    _validate_endpoint(
        cfg["url"], allow_public=cfg["allow_public"], allowed_hosts=()
    )
    target_url, headers, body_bytes = build_webhook_delivery(cfg, event, payload)

    async with httpx.AsyncClient(
        timeout=5.0,
        follow_redirects=False,
        transport=transport,
    ) as client:
        response = await client.post(target_url, content=body_bytes, headers=headers)
    response.raise_for_status()
    return {"sent": True, "status_code": response.status_code}


def dispatch_webhook_sync(
    settings_repo: Any,
    event: str,
    payload: dict[str, Any],
) -> None:
    """Fire-and-forget webhook helper for synchronous worker threads."""
    if settings_repo is None:
        return
    try:
        asyncio.run(dispatch_webhook_event(settings_repo, event, payload))
    except Exception as exc:
        logger.warning("[WEBHOOK] 发送事件 %s 失败: %s", event, exc)
