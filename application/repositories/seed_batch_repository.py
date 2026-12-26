"""
Seed batch repository.

A seed batch is one submitted crawl: its seed URLs, the policy snapshot that
governs it, its progress counters and its control flags.
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from application.utils.exceptions import DatabaseConnectionError, DocumentNotFoundError

from .base_repository import BaseRepository

logger = logging.getLogger(__name__)

# Statuses after which a batch never processes another page on its own.
TERMINAL_BATCH_STATUSES = ("completed", "failed", "cancelled", "budget_exhausted")
ACTIVE_BATCH_STATUSES = ("queued", "running", "paused")


def to_object_id(value: Any) -> Optional[ObjectId]:
    """Coerce a batch ID from a URL or storage to ObjectId."""
    if isinstance(value, ObjectId):
        return value
    try:
        return ObjectId(str(value))
    except Exception:
        return None


class SeedBatchRepository(BaseRepository):
    """Repository for seed batches (collection ``seed_batches``)."""

    def __init__(self, database: Database):
        super().__init__(database, "seed_batches")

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
        document.setdefault("status", "queued")
        document.setdefault("stats", {})
        document.setdefault("control", {"pause": False, "cancel": False})
        result = self.collection.insert_one(document)
        return str(result.inserted_id)

    def update(self, id: Any, data: Dict[str, Any]) -> bool:
        oid = to_object_id(id)
        if oid is None:
            raise DocumentNotFoundError(f"Seed batch {id} not found")
        payload = dict(data)
        payload.setdefault("updated_at", datetime.utcnow())
        result = self.collection.update_one({"_id": oid}, {"$set": payload})
        if result.matched_count == 0:
            raise DocumentNotFoundError(f"Seed batch {id} not found")
        return result.modified_count > 0

    def delete(self, id: Any) -> bool:
        oid = to_object_id(id)
        if oid is None:
            raise DocumentNotFoundError(f"Seed batch {id} not found")
        result = self.collection.delete_one({"_id": oid})
        if result.deleted_count == 0:
            raise DocumentNotFoundError(f"Seed batch {id} not found")
        return True

    def count(self, filter: Optional[Dict[str, Any]] = None) -> int:
        return self.collection.count_documents(filter or {})

    def find_recent(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self.find_all(limit=limit)

    def find_active(self) -> List[Dict[str, Any]]:
        return self.find_all(filter={"status": {"$in": list(ACTIVE_BATCH_STATUSES)}}, limit=20)

    def find_stale(self, stale_before: datetime) -> List[Dict[str, Any]]:
        """
        Find batches whose slice is overdue: queued or running without a recent
        heartbeat.
        """
        return self.find_all(
            filter={
                "status": {"$in": ["queued", "running"]},
                "updated_at": {"$lt": stale_before},
            },
            limit=20,
        )

    def add_stats(self, batch_id: Any, increments: Dict[str, int], set_fields: Optional[Dict[str, Any]] = None) -> None:
        """Atomically add progress counters and update fields."""
        oid = to_object_id(batch_id)
        if oid is None:
            return
        update: Dict[str, Any] = {"updated_at": datetime.utcnow()}
        if set_fields:
            update.update(set_fields)
        operation: Dict[str, Any] = {"$set": update}
        if increments:
            operation["$inc"] = {f"stats.{key}": value for key, value in increments.items() if value}
        self.collection.update_one({"_id": oid}, operation)

    def push_error(self, batch_id: Any, message: str) -> None:
        """Keep the last few slice errors on the batch for the watcher."""
        oid = to_object_id(batch_id)
        if oid is None:
            return
        self.collection.update_one(
            {"_id": oid},
            {
                "$push": {"errors": {"$each": [{"at": datetime.utcnow(), "message": message[:500]}], "$slice": -5}},
                "$set": {"updated_at": datetime.utcnow()},
            },
        )

    def acquire_slice(self, batch_id: Any, token: str, worker_id: str) -> Optional[Dict[str, Any]]:
        """
        Atomically take ownership of a batch's slice.

        The slice token guards against duplicate or stale RQ jobs: only the job
        holding the batch's current token starts, and only while the batch is
        queued or running.
        """
        oid = to_object_id(batch_id)
        if oid is None:
            return None
        now = datetime.utcnow()
        return self.collection.find_one_and_update(
            {
                "_id": oid,
                "current_token": token,
                "status": {"$in": ["queued", "running"]},
            },
            {
                "$set": {
                    "status": "running",
                    "worker_id": worker_id,
                    "heartbeat_at": now,
                    "updated_at": now,
                    "rq_job_id": None,
                }
            },
            return_document=True,
        )

    def set_status(
        self,
        batch_id: Any,
        status: str,
        stop_reason: Optional[str] = None,
        error: Optional[str] = None,
        finished: bool = False,
    ) -> None:
        """Set a batch's status, recording why it stopped."""
        oid = to_object_id(batch_id)
        if oid is None:
            return
        now = datetime.utcnow()
        fields: Dict[str, Any] = {"status": status, "updated_at": now}
        if stop_reason is not None:
            fields["stop_reason"] = stop_reason
        if error is not None:
            fields["error"] = error
        if finished:
            fields["finished_at"] = now
        self.collection.update_one({"_id": oid}, {"$set": fields})
