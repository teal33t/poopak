"""
Saved searches: named search phrases with filters, stored per user.

One document per (user, name); saving under an existing name updates that
search in place.
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from bson import ObjectId
from pymongo import DESCENDING, ReturnDocument

from application.utils.exceptions import ValidationError

logger = logging.getLogger(__name__)

ALLOWED_FILTER_KEYS = ("status", "label", "batch", "since_days", "depth_max")


class SavedSearchService:
    """CRUD for per-user saved searches (collection ``saved_searches``)."""

    def __init__(self, database):
        self.database = database
        self.collection = database["saved_searches"]

    def list_for_user(self, user_id: str) -> List[Dict[str, Any]]:
        """Saved searches of one user, most recently updated first."""
        return list(self.collection.find({"user_id": str(user_id)}).sort("updated_at", DESCENDING))

    def save(self, user_id: str, name: str, phrase: str, filters: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Create or update a saved search.

        Args:
            user_id: Owner username
            name: Display name (unique per user, case-insensitive)
            phrase: Search phrase
            filters: Filter dictionary

        Returns:
            The saved document

        Raises:
            ValidationError: If the name or phrase is missing
        """
        name = (name or "").strip()[:120]
        phrase = (phrase or "").strip()[:200]
        if not name:
            raise ValidationError("Give the saved search a name")
        if not phrase:
            raise ValidationError("The search has no phrase to save")
        clean_filters = {
            key: value
            for key, value in (filters or {}).items()
            if key in ALLOWED_FILTER_KEYS and value not in (None, "")
        }
        now = datetime.utcnow()
        return self.collection.find_one_and_update(
            {"user_id": str(user_id), "name_key": name.lower()},
            {
                "$set": {"name": name, "phrase": phrase, "filters": clean_filters, "updated_at": now},
                "$setOnInsert": {"user_id": str(user_id), "name_key": name.lower(), "created_at": now},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )

    def delete(self, user_id: str, saved_id: Any) -> bool:
        """Delete one of the user's saved searches."""
        try:
            oid = ObjectId(str(saved_id))
        except Exception:
            return False
        return self.collection.delete_one({"_id": oid, "user_id": str(user_id)}).deleted_count > 0
