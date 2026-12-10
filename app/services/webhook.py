"""Privacy-first SSRF-safe webhook dispatcher for meeting and note events."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from typing import Any

import httpx

from app.services.llm_gateway import _validate_endpoint
from app.services.secret_store import decrypt_secret, encrypt_secret

logger = logging.getLogger(__name__)

WEBHOOK_PREFIX = "webhook."
DEFAULT_WEBHOOK_EVENTS = ["meeting.completed", "note.generated"]


def get_webhook_config(settings_repo: Any, *, mask_secret: bool = True) -> dict[str, Any]:
    """Read webhook configuration from SettingsRepository."""
    if settings_repo is None:
        return {
            "enabled": False,
            "url": "",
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

    selected_events = [e.strip() for e in (events or DEFAULT_WEBHOOK_EVENTS) if e and e.strip()]
    if not selected_events:
        selected_events = list(DEFAULT_WEBHOOK_EVENTS)

    settings_repo.set(f"{WEBHOOK_PREFIX}enabled", "true" if enabled else "false")
    settings_repo.set(f"{WEBHOOK_PREFIX}url", cleaned_url)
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

    target_url = cfg["url"]
    _validate_endpoint(
        target_url, allow_public=cfg["allow_public"], allowed_hosts=()
    )
    envelope = {
        "event": event,
        "timestamp": int(time.time()),
        "data": payload,
    }
    body_bytes = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Matrix-Event": event,
    }
    if cfg.get("secret"):
        headers["X-Matrix-Signature"] = _sign_payload(cfg["secret"], body_bytes)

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
