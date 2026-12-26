"""
Batch and watchlist alerts.

Optional delivery channels, configured purely through environment variables:

- generic webhook (``ALERT_WEBHOOK_URL``) — JSON payload
- Telegram bot (``ALERT_TELEGRAM_BOT_TOKEN`` + ``ALERT_TELEGRAM_CHAT_ID``)
- Resend email (``ALERT_EMAIL_RESEND_KEY`` + ``ALERT_EMAIL_FROM`` + ``ALERT_EMAIL_TO``)

Every channel is best-effort: delivery failures are logged and never affect
crawling. When nothing is configured, notifications quietly do nothing.
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests

from application.config import Settings

logger = logging.getLogger(__name__)

ALERT_EVENTS = ("batch.completed", "batch.failed", "batch.cancelled", "batch.budget_exhausted", "watchlist.changes")
TELEGRAM_SEND_URL = "https://api.telegram.org/bot{token}/sendMessage"
RESEND_SEND_URL = "https://api.resend.com/emails"


def _json_safe(value: Any) -> Any:
    """Convert BSON/datetime values so the payload passes json.dumps."""
    if isinstance(value, datetime):
        naive = value.replace(tzinfo=None) if value.tzinfo else value
        return naive.isoformat(timespec="seconds") + "Z"
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "binary") and not isinstance(value, (str, bytes, bytearray)):
        return str(value)  # bson ObjectId
    return value


def _batch_url(batch: Dict[str, Any], base_url: str) -> Optional[str]:
    batch_id = str(batch.get("_id", "")) if batch.get("_id") is not None else ""
    if not base_url or not batch_id:
        return None
    return f"{base_url.rstrip('/')}/dashboard/jobs/{batch_id}"


def batch_payload(
    batch: Dict[str, Any], event: str, details: Optional[Dict[str, Any]] = None, base_url: str = ""
) -> Dict[str, Any]:
    """Build the webhook payload for a batch lifecycle event."""
    payload: Dict[str, Any] = {
        "event": event,
        "batch_id": str(batch.get("_id", "")),
        "label": batch.get("label") or "",
        "labels": batch.get("labels") or [],
        "status": batch.get("status"),
        "stop_reason": batch.get("stop_reason"),
        "error": batch.get("error"),
        "stats": batch.get("stats") or {},
        "finished_at": batch.get("finished_at"),
    }
    if details:
        payload["details"] = details
    url = _batch_url(batch, base_url)
    if url:
        payload["url"] = url
    return _json_safe(payload)


def batch_message(batch: Dict[str, Any], event: str, base_url: str = "") -> str:
    """Human-readable alert text for a batch lifecycle event."""
    stats = batch.get("stats") or {}
    lines = [
        f"Poopak — {event}",
        f"Batch: {batch.get('label') or batch.get('_id')}",
        f"Status: {batch.get('status')}" + (f" (stop: {batch.get('stop_reason')})" if batch.get("stop_reason") else ""),
        f"Pages: {stats.get('pages_done', 0)} ok / {stats.get('pages_failed', 0)} failed / {stats.get('pages_skipped', 0)} skipped"
        f" · {stats.get('enqueued', 0)} enqueued",
        f"Hosts: {stats.get('hosts_seen', 0)} seen · {stats.get('hosts_new', 0)} new · {stats.get('hosts_down', 0)} down",
        f"Links: {stats.get('links_found', 0)} found · {stats.get('onions_found', 0)} onion links · "
        f"{stats.get('redirects_followed', 0)} redirects",
    ]
    if batch.get("error"):
        lines.append(f"Error: {batch.get('error')}")
    url = _batch_url(batch, base_url)
    if url:
        lines.append(url)
    return "\n".join(lines)


def watchlist_payload(watchlist: Dict[str, Any], events: List[Dict[str, Any]], base_url: str = "") -> Dict[str, Any]:
    """Build the webhook payload for a watchlist change run."""
    watchlist_id = str(watchlist.get("_id", ""))
    payload: Dict[str, Any] = {
        "event": "watchlist.changes",
        "watchlist_id": watchlist_id,
        "name": watchlist.get("name") or "",
        "labels": watchlist.get("labels") or [],
        "event_count": len(events),
        "events": [
            {
                "url": event.get("url"),
                "onion_host": event.get("onion_host"),
                "kind": event.get("kind"),
                "title_changed": bool(event.get("title_changed")),
                "detail": event.get("detail") or "",
            }
            for event in events[:50]
        ],
    }
    if base_url and watchlist_id:
        payload["url"] = f"{base_url.rstrip('/')}/dashboard/watchlists/{watchlist_id}"
    return payload


def watchlist_message(watchlist: Dict[str, Any], events: List[Dict[str, Any]], base_url: str = "") -> str:
    """Human-readable alert text for a watchlist run that detected changes."""
    lines = [
        f"Poopak — watchlist changes ({len(events)})",
        f"Watchlist: {watchlist.get('name') or watchlist.get('_id')}",
    ]
    for event in events[:15]:
        detail = (event.get("detail") or "")[:160]
        lines.append(f"- [{event.get('kind')}] {event.get('url')}" + (f" — {detail}" if detail else ""))
    if len(events) > 15:
        lines.append(f"… and {len(events) - 15} more")
    watchlist_id = str(watchlist.get("_id", ""))
    if base_url and watchlist_id:
        lines.append(f"{base_url.rstrip('/')}/dashboard/watchlists/{watchlist_id}")
    return "\n".join(lines)


def _post_webhook(url: str, payload: Dict[str, Any], event: str) -> None:
    try:
        response = requests.post(url, json=payload, timeout=8)
        if response.status_code >= 400:
            logger.warning(f"Alert webhook returned HTTP {response.status_code} for {event}")
    except Exception as exc:
        logger.warning(f"Alert webhook failed for {event}: {exc}")


def _send_telegram(settings: Settings, text: str, event: str) -> None:
    token = getattr(settings, "ALERT_TELEGRAM_BOT_TOKEN", "") or ""
    chat_id = getattr(settings, "ALERT_TELEGRAM_CHAT_ID", "") or ""
    if not token or not chat_id:
        return
    try:
        response = requests.post(
            TELEGRAM_SEND_URL.format(token=token),
            json={"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True},
            timeout=8,
        )
        if response.status_code >= 400:
            logger.warning(f"Telegram alert returned HTTP {response.status_code} for {event}")
    except Exception as exc:
        logger.warning(f"Telegram alert failed for {event}: {exc}")


def _send_email(settings: Settings, subject: str, text: str, event: str) -> None:
    key = getattr(settings, "ALERT_EMAIL_RESEND_KEY", "") or ""
    sender = getattr(settings, "ALERT_EMAIL_FROM", "") or ""
    recipients_raw = getattr(settings, "ALERT_EMAIL_TO", "") or ""
    recipients = [item.strip() for item in recipients_raw.split(",") if item.strip()]
    if not key or not sender or not recipients:
        return
    try:
        response = requests.post(
            RESEND_SEND_URL,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"from": sender, "to": recipients, "subject": subject, "text": text},
            timeout=8,
        )
        if response.status_code >= 400:
            logger.warning(f"Email alert returned HTTP {response.status_code} for {event}")
    except Exception as exc:
        logger.warning(f"Email alert failed for {event}: {exc}")


def notify_batch(batch: Dict[str, Any], event: str, settings: Settings, details: Optional[Dict[str, Any]] = None) -> None:
    """
    Send a batch lifecycle event to every configured channel.

    Args:
        batch: Seed batch document
        event: Event name such as "batch.completed"
        settings: Application settings
        details: Optional extra payload fields
    """
    base_url = getattr(settings, "PUBLIC_BASE_URL", "") or ""
    payload = batch_payload(batch, event, details, base_url=base_url)
    webhook = getattr(settings, "ALERT_WEBHOOK_URL", "") or ""
    if webhook:
        _post_webhook(webhook, payload, event)
    text = batch_message(batch, event, base_url=base_url)
    _send_telegram(settings, text, event)
    _send_email(settings, f"Poopak: {event} — {batch.get('label') or batch.get('_id')}", text, event)


def notify_watchlist(watchlist: Dict[str, Any], events: List[Dict[str, Any]], settings: Settings) -> None:
    """
    Send a watchlist change run to every configured channel.

    Args:
        watchlist: Watchlist document
        events: Change events detected in this run
        settings: Application settings
    """
    if not events:
        return
    base_url = getattr(settings, "PUBLIC_BASE_URL", "") or ""
    event = "watchlist.changes"
    payload = watchlist_payload(watchlist, events, base_url=base_url)
    webhook = getattr(settings, "ALERT_WEBHOOK_URL", "") or ""
    if webhook:
        _post_webhook(webhook, payload, event)
    text = watchlist_message(watchlist, events, base_url=base_url)
    _send_telegram(settings, text, event)
    _send_email(settings, f"Poopak: {len(events)} change(s) on {watchlist.get('name') or 'watchlist'}", text, event)
