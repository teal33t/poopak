"""
API tokens for external JSON API access.

Raw tokens are shown once and stored only as SHA-256 hashes. Scopes are
cumulative: ``read`` (stats, search, batches), ``submit`` (create seed
batches), ``admin`` (control batches). API tokens never grant HTML admin
access — the admin console stays behind the login session.
"""

import hashlib
import logging
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from application.repositories.seed_batch_repository import to_object_id

logger = logging.getLogger(__name__)

API_SCOPES = ("read", "submit", "admin")


class ApiTokenService:
    """Creates, lists, revokes and authenticates API tokens (``api_tokens``)."""

    def __init__(self, database):
        self.database = database
        self.collection = database["api_tokens"]

    @staticmethod
    def hash_token(raw_token: str) -> str:
        """SHA-256 hex digest of a raw API token."""
        return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()

    def create(
        self,
        name: str,
        scopes: List[str],
        created_by: str = "admin",
        expires_days: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Create a token and return the raw value once.

        Returns:
            Dict with id, raw_token (shown once), prefix, scopes and expires_at
        """
        clean_name = (name or "").strip()[:120] or "API token"
        requested = set(scopes or [])
        clean_scopes = [scope for scope in API_SCOPES if scope in requested] or ["read"]
        raw_token = "pk_" + secrets.token_urlsafe(32)
        now = datetime.utcnow()
        expires_at = now + timedelta(days=int(expires_days)) if expires_days else None
        document = {
            "name": clean_name,
            "token_hash": self.hash_token(raw_token),
            "prefix": raw_token[:10],
            "scopes": clean_scopes,
            "created_by": created_by,
            "created_at": now,
            "expires_at": expires_at,
            "revoked_at": None,
            "last_used_at": None,
            "use_count": 0,
        }
        result = self.collection.insert_one(document)
        return {
            "id": str(result.inserted_id),
            "raw_token": raw_token,
            "prefix": document["prefix"],
            "scopes": clean_scopes,
            "expires_at": expires_at,
        }

    def list_tokens(self) -> List[Dict[str, Any]]:
        """All tokens without their hashes, newest first."""
        tokens = list(self.collection.find({}).sort("created_at", -1).limit(200))
        return [{key: value for key, value in token.items() if key != "token_hash"} for token in tokens]

    def revoke(self, token_id: Any) -> bool:
        oid = to_object_id(token_id)
        if oid is None:
            return False
        return (
            self.collection.update_one({"_id": oid, "revoked_at": None}, {"$set": {"revoked_at": datetime.utcnow()}}).modified_count > 0
        )

    def authenticate(self, raw_token: str) -> Optional[Dict[str, Any]]:
        """Return the active token record for a raw bearer token; bumps usage counters."""
        if not raw_token:
            return None
        now = datetime.utcnow()
        document = self.collection.find_one(
            {
                "token_hash": self.hash_token(raw_token),
                "revoked_at": None,
                "$or": [{"expires_at": None}, {"expires_at": {"$gt": now}}],
            }
        )
        if document is None:
            return None
        self.collection.update_one({"_id": document["_id"]}, {"$inc": {"use_count": 1}, "$set": {"last_used_at": now}})
        return document
