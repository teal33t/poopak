"""
Crawl queue repositories.

``CrawlJobRepository`` owns per-URL work items (``crawl_jobs``), which are both
the persistent frontier and the per-URL history the watcher displays. The batch
runner claims them atomically, so a crashed slice never loses or duplicates
work.

``CrawlHostRepository`` owns per-host counters (``crawl_hosts``): the per-host
page budget, progress and down state.
"""

import logging
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, ReturnDocument, UpdateOne
from pymongo.database import Database
from pymongo.errors import BulkWriteError, DuplicateKeyError

from application.utils.exceptions import DocumentNotFoundError

from .base_repository import BaseRepository, deterministic_id
from .seed_batch_repository import to_object_id

logger = logging.getLogger(__name__)

JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_SUCCEEDED = "succeeded"
JOB_FAILED = "failed"
JOB_SKIPPED = "skipped"
JOB_CANCELLED = "cancelled"
JOB_STATUSES = (JOB_QUEUED, JOB_RUNNING, JOB_SUCCEEDED, JOB_FAILED, JOB_SKIPPED, JOB_CANCELLED)

DUPLICATE_KEY_ERROR = 11000


class CrawlJobRepository(BaseRepository):
    """Repository for per-URL crawl jobs (collection ``crawl_jobs``)."""

    def __init__(self, database: Database):
        super().__init__(database, "crawl_jobs")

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
        document = dict(data)
        result = self.collection.insert_one(document)
        return str(result.inserted_id)

    def update(self, id: Any, data: Dict[str, Any]) -> bool:
        oid = to_object_id(id)
        if oid is None:
            raise DocumentNotFoundError(f"Crawl job {id} not found")
        result = self.collection.update_one({"_id": oid}, {"$set": data})
        if result.matched_count == 0:
            raise DocumentNotFoundError(f"Crawl job {id} not found")
        return result.modified_count > 0

    def delete(self, id: Any) -> bool:
        oid = to_object_id(id)
        if oid is None:
            raise DocumentNotFoundError(f"Crawl job {id} not found")
        return self.collection.delete_one({"_id": oid}).deleted_count > 0

    def count(self, filter: Optional[Dict[str, Any]] = None) -> int:
        return self.collection.count_documents(filter or {})

    def insert_many(self, documents: Iterable[Dict[str, Any]]) -> int:
        """
        Insert jobs, silently ignoring URLs the batch already has.

        Job IDs are deterministic (batch ID + canonical URL), so a duplicate is
        a no-op. Other write errors are logged.
        """
        batch = list(documents)
        if not batch:
            return 0
        try:
            result = self.collection.insert_many(batch, ordered=False)
            return len(result.inserted_ids)
        except BulkWriteError as exc:
            inserted = exc.details.get("nInserted", 0)
            others = [err for err in exc.details.get("writeErrors", []) if err.get("code") != DUPLICATE_KEY_ERROR]
            if others:
                logger.warning(f"Crawl job bulk insert had {len(others)} unexpected errors: {others[0]}")
            return inserted

    def claim_next(self, batch_id: Any, skip_hosts: Set[str], worker_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Atomically claim the next queued job in breadth-first order.

        Jobs on hosts that are busy, cooling down or down are excluded from the
        query, so the index can still serve the priority/depth ordering.

        Args:
            batch_id: Seed batch ID
            skip_hosts: Onion hosts that must not be claimed right now
            worker_id: Worker identifier recorded on the job

        Returns:
            The claimed job, or None when nothing is eligible
        """
        oid = to_object_id(batch_id)
        if oid is None:
            return None
        query: Dict[str, Any] = {"batch_id": oid, "status": JOB_QUEUED}
        if skip_hosts:
            query["onion_host"] = {"$nin": list(skip_hosts)}
        now = datetime.utcnow()
        return self.collection.find_one_and_update(
            query,
            {
                "$set": {
                    "status": JOB_RUNNING,
                    "stage": "fetching",
                    "started_at": now,
                    "worker_id": worker_id,
                },
                "$inc": {"attempts": 1},
            },
            sort=[("priority", ASCENDING), ("depth", ASCENDING), ("_id", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )

    def finish(self, job_id: Any, status: str, **fields: Any) -> None:
        """Mark a claimed job finished with its outcome fields."""
        oid = to_object_id(job_id)
        if oid is None:
            return
        now = datetime.utcnow()
        payload = dict(fields)
        payload["status"] = status
        payload["finished_at"] = now
        if status != JOB_FAILED:
            payload["reason"] = payload.get("reason")
        self.collection.update_one({"_id": oid}, {"$set": payload})

    def set_stage(self, job_id: Any, stage: str) -> None:
        """Record the pipeline stage a running job is in."""
        oid = to_object_id(job_id)
        if oid is None:
            return
        self.collection.update_one({"_id": oid}, {"$set": {"stage": stage}})

    def counts_by_status(self, batch_id: Any) -> Dict[str, int]:
        """Count jobs per status for a batch."""
        oid = to_object_id(batch_id)
        if oid is None:
            return {}
        rows = self.collection.aggregate(
            [
                {"$match": {"batch_id": oid}},
                {"$group": {"_id": "$status", "count": {"$sum": 1}}},
            ]
        )
        return {row["_id"]: row["count"] for row in rows}

    def depth_histogram(self, batch_id: Any, limit: int = 12) -> List[Dict[str, Any]]:
        """Count finished jobs per depth level for a batch."""
        oid = to_object_id(batch_id)
        if oid is None:
            return []
        rows = self.collection.aggregate(
            [
                {"$match": {"batch_id": oid, "status": {"$in": [JOB_SUCCEEDED, JOB_FAILED]}}},
                {"$group": {"_id": "$depth", "count": {"$sum": 1}}},
                {"$sort": {"_id": ASCENDING}},
                {"$limit": limit},
            ]
        )
        return [{"depth": row["_id"] if row["_id"] is not None else 0, "count": row["count"]} for row in rows]

    def recent(
        self,
        batch_id: Any,
        limit: int = 25,
        status: Optional[str] = None,
        exclude_status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Most recently finished jobs of a batch."""
        oid = to_object_id(batch_id)
        if oid is None:
            return []
        query: Dict[str, Any] = {"batch_id": oid}
        if status:
            query["status"] = status
        if exclude_status:
            query["status"] = {"$ne": exclude_status}
        cursor = self.collection.find(query).sort([("finished_at", DESCENDING), ("_id", DESCENDING)]).limit(limit)
        return list(cursor)

    def dead_letters(
        self,
        batch_id: Any = None,
        limit: int = 100,
        skip: int = 0,
    ) -> List[Dict[str, Any]]:
        """Failed or skipped jobs flagged for the dead-letter inbox."""
        query: Dict[str, Any] = {
            "dead_letter": True,
            "status": {"$in": [JOB_FAILED, JOB_SKIPPED]},
        }
        if batch_id is not None:
            oid = to_object_id(batch_id)
            if oid is None:
                return []
            query["batch_id"] = oid
        cursor = (
            self.collection.find(query)
            .sort([("finished_at", DESCENDING), ("_id", DESCENDING)])
            .skip(skip)
            .limit(limit)
        )
        return list(cursor)

    def count_dead_letters(self, batch_id: Any = None) -> int:
        """Count dead-letter jobs, optionally for one batch."""
        query: Dict[str, Any] = {
            "dead_letter": True,
            "status": {"$in": [JOB_FAILED, JOB_SKIPPED]},
        }
        if batch_id is not None:
            oid = to_object_id(batch_id)
            if oid is None:
                return 0
            query["batch_id"] = oid
        return self.collection.count_documents(query)

    def dead_letter_batches(self, limit: int = 25) -> List[Dict[str, Any]]:
        """Batches ranked by number of dead-letter jobs."""
        rows = self.collection.aggregate(
            [
                {"$match": {"dead_letter": True, "status": {"$in": [JOB_FAILED, JOB_SKIPPED]}}},
                {
                    "$group": {
                        "_id": "$batch_id",
                        "count": {"$sum": 1},
                        "failed": {"$sum": {"$cond": [{"$eq": ["$status", JOB_FAILED]}, 1, 0]}},
                        "skipped": {"$sum": {"$cond": [{"$eq": ["$status", JOB_SKIPPED]}, 1, 0]}},
                        "last_finished": {"$max": "$finished_at"},
                    }
                },
                {"$sort": {"count": DESCENDING, "last_finished": DESCENDING}},
                {"$limit": limit},
            ]
        )
        return list(rows)

    def update_many(
        self,
        batch_id: Any,
        query: Dict[str, Any],
        update: Dict[str, Any],
    ) -> int:
        """Apply an update to many jobs of a batch; returns modified count."""
        oid = to_object_id(batch_id)
        if oid is None:
            return 0
        result = self.collection.update_many({"batch_id": oid, **query}, update)
        return result.modified_count

    def skip_queued_for_host(self, batch_id: Any, host: str, reason: str) -> int:
        """Skip queued jobs of a host that was declared down."""
        return self.update_many(
            batch_id,
            {"onion_host": host, "status": JOB_QUEUED},
            {
                "$set": {
                    "status": JOB_SKIPPED,
                    "reason": reason,
                    "finished_at": datetime.utcnow(),
                    "dead_letter": True,
                }
            },
        )

    def requeue(self, batch_id: Any, statuses: Tuple[str, ...] = (JOB_FAILED, JOB_SKIPPED, JOB_CANCELLED)) -> int:
        """Put unfinished jobs back in the queue for a retry."""
        oid = to_object_id(batch_id)
        if oid is None:
            return 0
        result = self.collection.update_many(
            {"batch_id": oid, "status": {"$in": list(statuses)}},
            {
                "$set": {
                    "status": JOB_QUEUED,
                    "stage": "queued",
                    "reason": None,
                    "error": None,
                    "finished_at": None,
                    "started_at": None,
                    "attempts": 0,
                    "dead_letter": False,
                }
            },
        )
        return result.modified_count

    def reset_running(self, batch_id: Any) -> int:
        """
        Return jobs left ``running`` by a dead slice to the queue.

        Safe because only one slice of a batch runs at a time.
        """
        return self.update_many(
            batch_id,
            {"status": JOB_RUNNING},
            {"$set": {"status": JOB_QUEUED, "stage": "queued", "started_at": None}},
        )

    def seed_urls(self, batch_id: Any, limit: int = 0) -> List[str]:
        """URLs of the seed jobs of a batch, in submission order."""
        oid = to_object_id(batch_id)
        if oid is None:
            return []
        cursor = self.collection.find(
            {"batch_id": oid, "kind": "seed"}, {"url": 1, "_id": 0}
        ).sort([("_id", ASCENDING)])
        if limit:
            cursor = cursor.limit(limit)
        return [doc["url"] for doc in cursor]

    def new_job_id(self, batch_id: Any, url: str) -> ObjectId:
        """Deterministic job ID for one URL within a batch."""
        return deterministic_id("job", batch_id, url)


class CrawlHostRepository(BaseRepository):
    """Repository for per-host crawl counters (collection ``crawl_hosts``)."""

    def __init__(self, database: Database):
        super().__init__(database, "crawl_hosts")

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
        sort_by: str = "done",
        sort_order: int = DESCENDING,
    ) -> List[Dict[str, Any]]:
        cursor = self.collection.find(filter or {}).sort(sort_by, sort_order)
        if skip:
            cursor = cursor.skip(skip)
        if limit:
            cursor = cursor.limit(limit)
        return list(cursor)

    def create(self, data: Dict[str, Any]) -> str:
        result = self.collection.insert_one(dict(data))
        return str(result.inserted_id)

    def update(self, id: Any, data: Dict[str, Any]) -> bool:
        oid = to_object_id(id)
        if oid is None:
            raise DocumentNotFoundError(f"Crawl host {id} not found")
        result = self.collection.update_one({"_id": oid}, {"$set": data})
        if result.matched_count == 0:
            raise DocumentNotFoundError(f"Crawl host {id} not found")
        return result.modified_count > 0

    def delete(self, id: Any) -> bool:
        oid = to_object_id(id)
        if oid is None:
            raise DocumentNotFoundError(f"Crawl host {id} not found")
        return self.collection.delete_one({"_id": oid}).deleted_count > 0

    def count(self, filter: Optional[Dict[str, Any]] = None) -> int:
        return self.collection.count_documents(filter or {})

    def reserve(self, batch_id: Any, host: str, limit: int, new_host: bool) -> Tuple[bool, bool]:
        """
        Reserve one page slot for a host within its per-batch budget.

        Args:
            batch_id: Seed batch ID
            host: Onion host
            limit: Maximum pages to crawl for this host in this batch
            new_host: Whether the host is new to the global index

        Returns:
            Tuple of (reserved, created): reserved is False once the host is at
            its budget; created is True when this call created the host record
        """
        oid = to_object_id(batch_id)
        if oid is None:
            return False, False
        now = datetime.utcnow()
        try:
            before = self.collection.find_one_and_update(
                {"batch_id": oid, "host": host, "queued": {"$lt": limit}},
                {
                    "$inc": {"queued": 1},
                    "$set": {"updated_at": now},
                    "$setOnInsert": {
                        "done": 0,
                        "failed": 0,
                        "down": False,
                        "consecutive_failures": 0,
                        "new_host": bool(new_host),
                        "first_seen_at": now,
                        "last_activity_at": now,
                    },
                },
                upsert=True,
                return_document=ReturnDocument.BEFORE,
            )
        except DuplicateKeyError:
            # Either another request created the host record between the filter
            # check and the upsert (which we can still honour), or the host is
            # already at its budget. Retry as a plain update.
            before = self.collection.find_one_and_update(
                {"batch_id": oid, "host": host, "queued": {"$lt": limit}},
                {"$inc": {"queued": 1}, "$set": {"updated_at": now}},
                return_document=ReturnDocument.BEFORE,
            )
            if before is None:
                return False, False
            return True, False
        return True, before is None

    def reserve_many(
        self,
        batch_id: Any,
        host_counts: Dict[str, int],
        limit: int,
        known_hosts: Optional[Set[str]] = None,
    ) -> int:
        """
        Reserve seed slots for many hosts in one bulk MongoDB round trip.

        Equivalent to calling ``reserve`` for every seed URL on a fresh batch:
        each host reserves up to its per-batch page budget. Used by Seed Studio
        commit so large seed lists do not wait on one round trip per seed.

        Args:
            batch_id: Seed batch ID
            host_counts: Number of seed URLs per onion host
            limit: Maximum pages to crawl for a host in this batch
            known_hosts: Hosts already present in the global document index

        Returns:
            Number of page slots reserved
        """
        oid = to_object_id(batch_id)
        if oid is None or not host_counts:
            return 0
        known_hosts = known_hosts or set()
        now = datetime.utcnow()
        existing = {
            doc["host"]: int(doc.get("queued") or 0)
            for doc in self.collection.find({"batch_id": oid}, {"host": 1, "queued": 1})
        }
        operations = []
        reserved = 0
        for host, count in host_counts.items():
            if not host or count <= 0:
                continue
            capacity = max(0, limit - existing.get(host, 0))
            increment = min(count, capacity)
            if increment <= 0:
                continue
            reserved += increment
            if host in existing:
                operations.append(
                    UpdateOne(
                        {"batch_id": oid, "host": host},
                        {"$inc": {"queued": increment}, "$set": {"updated_at": now}},
                    )
                )
            else:
                operations.append(
                    UpdateOne(
                        {"batch_id": oid, "host": host},
                        {
                            "$inc": {"queued": increment},
                            "$set": {"updated_at": now},
                            "$setOnInsert": {
                                "done": 0,
                                "failed": 0,
                                "down": False,
                                "consecutive_failures": 0,
                                "new_host": host not in known_hosts,
                                "first_seen_at": now,
                                "last_activity_at": now,
                            },
                        },
                        upsert=True,
                    )
                )
        if not operations:
            return 0
        try:
            self.collection.bulk_write(operations, ordered=False)
        except BulkWriteError as exc:
            others = [err for err in exc.details.get("writeErrors", []) if err.get("code") != DUPLICATE_KEY_ERROR]
            if others:
                logger.warning(f"Crawl host bulk reserve had {len(others)} unexpected errors: {others[0]}")
        return reserved

    def record_result(self, batch_id: Any, host: str, ok: bool) -> Optional[Dict[str, Any]]:
        """
        Record the outcome of one page fetch for a host.

        Returns:
            The updated host record (None when the host has no record)
        """
        oid = to_object_id(batch_id)
        if oid is None:
            return None
        now = datetime.utcnow()
        if ok:
            update: Dict[str, Any] = {
                "$inc": {"done": 1},
                "$set": {"consecutive_failures": 0, "last_ok_at": now, "last_activity_at": now, "updated_at": now},
            }
        else:
            update = {
                "$inc": {"failed": 1, "consecutive_failures": 1},
                "$set": {"last_failure_at": now, "last_activity_at": now, "updated_at": now},
            }
        return self.collection.find_one_and_update(
            {"batch_id": oid, "host": host}, update, return_document=ReturnDocument.AFTER
        )

    def mark_down(self, batch_id: Any, host: str) -> None:
        """Mark a host as unreachable for the rest of the batch."""
        oid = to_object_id(batch_id)
        if oid is None:
            return
        now = datetime.utcnow()
        self.collection.update_one(
            {"batch_id": oid, "host": host},
            {"$set": {"down": True, "down_at": now, "updated_at": now}},
        )

    def reset_down(self, batch_id: Any) -> int:
        """Clear down state for a batch (used before a retry)."""
        oid = to_object_id(batch_id)
        if oid is None:
            return 0
        result = self.collection.update_many(
            {"batch_id": oid, "down": True},
            {"$set": {"down": False, "consecutive_failures": 0}},
        )
        return result.modified_count

    def top(self, batch_id: Any, limit: int = 8) -> List[Dict[str, Any]]:
        """Busiest hosts of a batch."""
        oid = to_object_id(batch_id)
        if oid is None:
            return []
        return list(
            self.collection.find({"batch_id": oid}).sort([("done", DESCENDING), ("queued", DESCENDING)]).limit(limit)
        )

    def host_names(self, batch_id: Any) -> List[str]:
        """Every host known to a batch."""
        oid = to_object_id(batch_id)
        if oid is None:
            return []
        return list(self.collection.distinct("host", {"batch_id": oid}))

    def summary(self, batch_id: Any) -> Dict[str, int]:
        """Host totals for a batch."""
        oid = to_object_id(batch_id)
        if oid is None:
            return {"hosts": 0, "down": 0, "new_hosts": 0}
        rows = list(
            self.collection.aggregate(
                [
                    {"$match": {"batch_id": oid}},
                    {
                        "$group": {
                            "_id": None,
                            "hosts": {"$sum": 1},
                            "down": {"$sum": {"$cond": ["$down", 1, 0]}},
                            "new_hosts": {"$sum": {"$cond": ["$new_host", 1, 0]}},
                        }
                    },
                ]
            )
        )
        if not rows:
            return {"hosts": 0, "down": 0, "new_hosts": 0}
        return {key: rows[0].get(key, 0) for key in ("hosts", "down", "new_hosts")}
