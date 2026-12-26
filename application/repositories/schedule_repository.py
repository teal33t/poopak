"""
Recurring seed schedule repository.

A schedule stores a seed list and crawl policy that the scheduler re-submits on
an interval (``interval_minutes``). Each run creates a normal seed batch tagged
with ``schedule_id``; history stays in the batch list.
"""

import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from bson import ObjectId
from pymongo import DESCENDING
from pymongo.database import Database

from application.utils.exceptions import DocumentNotFoundError

from .base_repository import BaseRepository
from .seed_batch_repository import to_object_id

logger = logging.getLogger(__name__)

MAX_INTERVAL_MINUTES = 525600  # one year


class ScheduleRepository(BaseRepository):
    """Repository for crawl schedules (collection ``crawl_schedules``)."""

    def __init__(self, database: Database):
        super().__init__(database, "crawl_schedules")

    def find_by_id(self, id: Any) -> Optional[Dict[str, Any]]:
        oid = to_object_id(id)
        if oid is None:
            return None
        return self.collection.find_one({"_id": oid})

    def find_all(
        self,
        filter: Optional[Dict[str, Any]] = None,
        skip: int = 0,
        limit: int = 0,
        sort_by: str = "created_at",
        sort_order: int = DESCENDING,
    ) -> List[Dict[str, Any]]:
        cursor = self.collection.find(filter or {}).sort(sort_by, sort_order)
        if skip:
            cursor = cursor.skip(skip)
        if limit:
            cursor = cursor.limit(limit)
        return list(cursor)

    def create(self, data: Dict[str, Any]) -> str:
        now = datetime.utcnow()
        document = dict(data)
        document.setdefault("created_at", now)
        document.setdefault("updated_at", now)
        document.setdefault("enabled", True)
        result = self.collection.insert_one(document)
        return str(result.inserted_id)

    def update(self, id: Any, data: Dict[str, Any]) -> bool:
        oid = to_object_id(id)
        if oid is None:
            raise DocumentNotFoundError(f"Schedule {id} not found")
        payload = dict(data)
        payload.setdefault("updated_at", datetime.utcnow())
        result = self.collection.update_one({"_id": oid}, {"$set": payload})
        if result.matched_count == 0:
            raise DocumentNotFoundError(f"Schedule {id} not found")
        return result.modified_count > 0

    def delete(self, id: Any) -> bool:
        oid = to_object_id(id)
        if oid is None:
            raise DocumentNotFoundError(f"Schedule {id} not found")
        result = self.collection.delete_one({"_id": oid})
        if result.deleted_count == 0:
            raise DocumentNotFoundError(f"Schedule {id} not found")
        return True

    def count(self, filter: Optional[Dict[str, Any]] = None) -> int:
        return self.collection.count_documents(filter or {})

    def find_recent(self, limit: int = 100) -> List[Dict[str, Any]]:
        return self.find_all(limit=limit)

    def find_by_name_key(self, name_key: str) -> Optional[Dict[str, Any]]:
        """
        Find a schedule by its case-insensitive name.

        Matches ``name_key`` directly and also falls back to a case-insensitive
        exact name match so rows created before ``name_key`` existed (or by
        service callers that only set ``name``) are still found.
        """
        key = (name_key or "").strip().lower()
        if not key:
            return None
        return self.collection.find_one(
            {"$or": [{"name_key": key}, {"name": {"$regex": f"^{re.escape(key)}$", "$options": "i"}}]}
        )

    def find_due(self, now: datetime) -> List[Dict[str, Any]]:
        """Enabled schedules whose next run time has passed."""
        return self.find_all(
            filter={"enabled": True, "next_run_at": {"$lte": now}},
            limit=50,
            sort_by="next_run_at",
            sort_order=1,
        )
