"""
Batch completion alerts.

Sends a small JSON payload to an optional webhook (``ALERT_WEBHOOK_URL``) when
a crawl batch finishes, fails, is cancelled or hits a budget. Failures to
deliver are logged and swallowed: alerts are best-effort and never affect the
crawl.
"""

import logging
from typing import Any, Dict, Optional

import requests

from application.config import Settings

logger = logging.getLogger(__name__)

ALERT_EVENTS = ("batch.completed", "batch.failed", "batch.cancelled", "batch.budget_exhausted")


def batch_payload(batch: Dict[str, Any], event: str, details: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Build the webhook payload for a batch lifecycle event."""
    batch_id = str(batch.get("_id", ""))
    payload: Dict[str, Any] = {
        "event": event,
        "batch_id": batch_id,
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
    return payload


def notify_batch(batch: Dict[str, Any], event: str, settings: Settings, details: Optional[Dict[str, Any]] = None) -> None:
    """
    Post a batch lifecycle event to the configured webhook.

    Args:
        batch: Seed batch document
        event: Event name such as "batch.completed"
        settings: Application settings
        details: Optional extra fields
    """
    url = getattr(settings, "ALERT_WEBHOOK_URL", "") or ""
    if not url:
        return
    payload = batch_payload(batch, event, details)
    base = getattr(settings, "PUBLIC_BASE_URL", "") or ""
    if base:
        payload["url"] = f"{base.rstrip('/')}/dashboard/jobs/{payload['batch_id']}"
    try:
        response = requests.post(url, json=payload, timeout=5)
        if response.status_code >= 400:
            logger.warning(f"Alert webhook returned HTTP {response.status_code} for {event}")
    except Exception as exc:
        logger.warning(f"Alert webhook failed for {event}: {exc}")
