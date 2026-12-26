"""
Expiring read-only share links for batch reports.

Raw tokens are never stored: only their SHA-256 hash, a short display prefix
and metadata. A share link grants read-only access to one batch report until it
expires or is revoked (a TTL index also cleans expired records).
"""

import hashlib
import logging
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from application.repositories.seed_batch_repository import to_object_id

logger = logging.getLogger(__name__)

SHARE_TTL_CHOICES = [(24, "24 hours"), (168, "7 days"), (720, "30 days")]
SHARE_TTL_MAX_HOURS = 24 * 365

# Internal operator/schedule fields stripped from reports before sharing.
PUBLIC_BATCH_DROP_FIELDS = ("submitted_by", "requeue_of", "schedule_id", "watchlist_id", "error", "source")


def public_report(report: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Copy of a batch report with internal operator/schedule fields removed."""
    if report is None:
        return None
    safe = dict(report)
    batch = dict(report.get("batch") or {})
    for key in PUBLIC_BATCH_DROP_FIELDS:
        batch.pop(key, None)
    safe["batch"] = batch
    return safe


class ShareService:
    """Creates, resolves and revokes read-only batch share links."""

    def __init__(self, database, settings=None):
        self.database = database
        self.settings = settings
        self.collection = database["share_tokens"]

    @staticmethod
    def hash_token(raw_token: str) -> str:
        """SHA-256 hex digest of a raw share token."""
        return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()

    def create(self, batch_id: Any, ttl_hours: int = 168, created_by: str = "admin") -> Optional[Dict[str, Any]]:
        """
        Create a share link for a batch.

        Returns:
            Dict with id, raw_token (shown once), prefix and expires_at; None when
            the batch does not exist
        """
        oid = to_object_id(batch_id)
        if oid is None:
            return None
        batch = self.database["seed_batches"].find_one({"_id": oid}, {"label": 1})
        if batch is None:
            return None
        ttl = max(1, min(int(ttl_hours or 168), SHARE_TTL_MAX_HOURS))
        raw_token = "ps_" + secrets.token_urlsafe(24)
        now = datetime.utcnow()
        document = {
            "token_hash": self.hash_token(raw_token),
            "prefix": raw_token[:10],
            "batch_id": oid,
            "batch_label": (batch.get("label") or "")[:160],
            "created_by": created_by,
            "created_at": now,
            "expires_at": now + timedelta(hours=ttl),
            "revoked_at": None,
            "views": 0,
            "last_viewed_at": None,
        }
        result = self.collection.insert_one(document)
        return {"id": str(result.inserted_id), "raw_token": raw_token, "prefix": document["prefix"], "expires_at": document["expires_at"]}

    def resolve(self, raw_token: str) -> Optional[Dict[str, Any]]:
        """Return the share record for a raw token when active; bumps the view counter."""
        if not raw_token:
            return None
        now = datetime.utcnow()
        document = self.collection.find_one(
            {"token_hash": self.hash_token(raw_token), "revoked_at": None, "expires_at": {"$gt": now}}
        )
        if document is None:
            return None
        self.collection.update_one({"_id": document["_id"]}, {"$inc": {"views": 1}, "$set": {"last_viewed_at": now}})
        return document

    def get(self, share_id: Any) -> Optional[Dict[str, Any]]:
        oid = to_object_id(share_id)
        if oid is None:
            return None
        return self.collection.find_one({"_id": oid})

    def list_for_batch(self, batch_id: Any, limit: int = 50) -> List[Dict[str, Any]]:
        oid = to_object_id(batch_id)
        if oid is None:
            return []
        return list(self.collection.find({"batch_id": oid}).sort("created_at", -1).limit(limit))

    def revoke(self, share_id: Any) -> bool:
        oid = to_object_id(share_id)
        if oid is None:
            return False
        now = datetime.utcnow()
        return (
            self.collection.update_one({"_id": oid, "revoked_at": None}, {"$set": {"revoked_at": now}}).modified_count > 0
        )
