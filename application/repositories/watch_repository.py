"""
Watchlist repositories.

Three small collections back watchlists:

- ``watchlists``: the configured targets, interval and policy snapshot
- ``watch_state``: the last observed snapshot per (watchlist, URL)
- ``watch_events``: one document per detected change (appeared / disappeared /
  changed) or the silent baseline of a target's first observation
"""

import logging
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from pymongo import DESCENDING
from pymongo.database import Database

from .base_repository import BaseRepository
from .seed_batch_repository import to_object_id

logger = logging.getLogger(__name__)


class WatchRepository(BaseRepository):
    """Repository for watchlists, their state and change events."""

    def __init__(self, database: Database):
        super().__init__(database, "watchlists")
        self.state = database["watch_state"]
        self.events = database["watch_events"]

    # ---- BaseRepository interface (watchlists) -------------------------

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
        result = self.collection.insert_one(document)
        return str(result.inserted_id)

    def update(self, id: Any, data: Dict[str, Any]) -> bool:
        oid = to_object_id(id)
        if oid is None:
            return False
        payload = dict(data)
        payload.setdefault("updated_at", datetime.utcnow())
        return self.collection.update_one({"_id": oid}, {"$set": payload}).modified_count > 0

    def delete(self, id: Any) -> bool:
        oid = to_object_id(id)
        if oid is None:
            return False
        return self.collection.delete_one({"_id": oid}).deleted_count > 0

    def count(self, filter: Optional[Dict[str, Any]] = None) -> int:
        return self.collection.count_documents(filter or {})

    # ---- watchlists -----------------------------------------------------

    def update_watchlist(self, watchlist_id: Any, fields: Dict[str, Any]) -> None:
        oid = to_object_id(watchlist_id)
        if oid is None:
            return
        payload = dict(fields)
        payload.setdefault("updated_at", datetime.utcnow())
        self.collection.update_one({"_id": oid}, {"$set": payload})

    def find_due_watchlists(self, now: datetime) -> List[Dict[str, Any]]:
        return self.find_all(
            filter={"enabled": True, "next_run_at": {"$lte": now}},
            limit=50,
            sort_by="next_run_at",
            sort_order=1,
        )

    def delete_watchlist_data(self, watchlist_id: Any) -> None:
        oid = to_object_id(watchlist_id)
        if oid is None:
            return
        self.state.delete_many({"watchlist_id": oid})
        self.events.delete_many({"watchlist_id": oid})

    # ---- watch_state ----------------------------------------------------

    def get_state(self, watchlist_id: Any, url: str) -> Optional[Dict[str, Any]]:
        oid = to_object_id(watchlist_id)
        if oid is None:
            return None
        return self.state.find_one({"watchlist_id": oid, "url": url})

    def save_state(
        self,
        watchlist_id: Any,
        url: str,
        onion_host: str,
        snapshot: Dict[str, Any],
        batch_id: Any,
        *,
        last_event_kind: Optional[str] = None,
        last_event_at: Optional[datetime] = None,
        checked_at: Optional[datetime] = None,
    ) -> None:
        oid = to_object_id(watchlist_id)
        if oid is None:
            return
        now = checked_at or datetime.utcnow()
        self.state.update_one(
            {"watchlist_id": oid, "url": url},
            {
                "$set": {
                    "watchlist_id": oid,
                    "url": url,
                    "onion_host": onion_host,
                    "status": snapshot.get("status"),
                    "title": snapshot.get("title") or "",
                    "content_hash": snapshot.get("content_hash") or "",
                    "body_len": snapshot.get("body_len") or 0,
                    "links_count": snapshot.get("links_count") or 0,
                    "checked_at": now,
                    "batch_id": to_object_id(batch_id),
                    "last_event_kind": last_event_kind,
                    "last_event_at": last_event_at,
                }
            },
            upsert=True,
        )

    def state_count(self, watchlist_id: Any) -> int:
        oid = to_object_id(watchlist_id)
        if oid is None:
            return 0
        return self.state.count_documents({"watchlist_id": oid})

    def list_states(self, watchlist_id: Any, limit: int = 2000) -> List[Dict[str, Any]]:
        oid = to_object_id(watchlist_id)
        if oid is None:
            return []
        return list(self.state.find({"watchlist_id": oid}).sort([("checked_at", DESCENDING)]).limit(limit))

    # ---- watch_events ---------------------------------------------------

    def add_events(self, events: Iterable[Dict[str, Any]]) -> int:
        documents = [dict(event) for event in events]
        if not documents:
            return 0
        result = self.events.insert_many(documents)
        return len(result.inserted_ids)

    def recent_events(self, watchlist_id: Any, limit: int = 50) -> List[Dict[str, Any]]:
        oid = to_object_id(watchlist_id)
        if oid is None:
            return []
        return list(self.events.find({"watchlist_id": oid}).sort([("detected_at", DESCENDING)]).limit(limit))

    def recent_events_all(self, limit: int = 100) -> List[Dict[str, Any]]:
        return list(self.events.find({}).sort([("detected_at", DESCENDING)]).limit(limit))

    def event_count(self, watchlist_id: Any, kinds: Optional[List[str]] = None) -> int:
        oid = to_object_id(watchlist_id)
        if oid is None:
            return 0
        query: Dict[str, Any] = {"watchlist_id": oid}
        if kinds:
            query["kind"] = {"$in": kinds}
        return self.events.count_documents(query)

    def latest_event_by_kind(self, watchlist_id: Any) -> Optional[Dict[str, Any]]:
        oid = to_object_id(watchlist_id)
        if oid is None:
            return None
        rows = list(
            self.events.find({"watchlist_id": oid, "kind": {"$ne": "baseline"}})
            .sort([("detected_at", DESCENDING)])
            .limit(1)
        )
        return rows[0] if rows else None
