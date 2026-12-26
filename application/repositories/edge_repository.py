"""
Provenance edge repository.

Every followed or recorded link between two pages becomes an edge
(``edges``): from document -> to URL, with anchor text, kind (link, mention,
redirect, seed) and whether the crawler followed it. Edges are what make an
onion traceable to the page and seed batch that led to it.
"""

import logging
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from pymongo import DESCENDING
from pymongo.database import Database
from pymongo.errors import BulkWriteError

from .base_repository import BaseRepository, deterministic_id
from .seed_batch_repository import to_object_id

logger = logging.getLogger(__name__)


class EdgeRepository(BaseRepository):
    """Repository for document provenance edges (collection ``edges``)."""

    def __init__(self, database: Database):
        super().__init__(database, "edges")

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
        sort_by: str = "found_at",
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
        if "_id" not in document:
            document["_id"] = deterministic_id("edge", document.get("from_document_id"), document.get("to_url"), document.get("kind"))
        result = self.collection.insert_one(document)
        return str(result.inserted_id)

    def update(self, id: Any, data: Dict[str, Any]) -> bool:
        oid = to_object_id(id)
        if oid is None:
            return False
        return self.collection.update_one({"_id": oid}, {"$set": data}).modified_count > 0

    def delete(self, id: Any) -> bool:
        oid = to_object_id(id)
        if oid is None:
            return False
        return self.collection.delete_one({"_id": oid}).deleted_count > 0

    def count(self, filter: Optional[Dict[str, Any]] = None) -> int:
        return self.collection.count_documents(filter or {})

    def add_many(self, edges: Iterable[Dict[str, Any]]) -> int:
        """
        Insert edges, deduplicated by (from document, to URL, kind).

        Args:
            edges: Edge dictionaries

        Returns:
            Number of newly inserted edges
        """
        documents = []
        now = datetime.utcnow()
        for edge in edges:
            document = dict(edge)
            document.setdefault("found_at", now)
            document["_id"] = deterministic_id("edge", document.get("from_document_id"), document.get("to_url"), document.get("kind"))
            documents.append(document)
        if not documents:
            return 0
        try:
            result = self.collection.insert_many(documents, ordered=False)
            return len(result.inserted_ids)
        except BulkWriteError as exc:
            inserted = exc.details.get("nInserted", 0)
            others = [err for err in exc.details.get("writeErrors", []) if err.get("code") != 11000]
            if others:
                logger.warning(f"Edge bulk insert had {len(others)} unexpected errors: {others[0]}")
            return inserted

    def find_outbound(self, document_id: Any, limit: int = 100) -> List[Dict[str, Any]]:
        """Edges that start at a document (pages it links to)."""
        oid = to_object_id(document_id)
        if oid is None:
            return []
        cursor = self.collection.find({"from_document_id": oid}).sort([("found_at", DESCENDING)]).limit(limit)
        return list(cursor)

    def find_inbound(self, document_id: Any, limit: int = 100, url: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Edges that end at a document (pages that discovered it).

        Edges are written when a link is discovered, before the target document
        exists, so they carry ``to_document_id: None`` until then. Passing the
        document's URL also matches those discovery edges.
        """
        oid = to_object_id(document_id)
        if oid is None:
            return []
        query: Dict[str, Any] = {"to_document_id": oid}
        if url:
            query = {"$or": [{"to_document_id": oid}, {"to_url": url, "to_document_id": None}]}
        cursor = self.collection.find(query).sort([("found_at", DESCENDING)]).limit(limit)
        return list(cursor)

    def find_by_target_url(self, url: str, limit: int = 100) -> List[Dict[str, Any]]:
        """Edges pointing at a URL (even when no document was stored for it)."""
        cursor = self.collection.find({"to_url": url}).sort([("found_at", DESCENDING)]).limit(limit)
        return list(cursor)

    def find_for_batch(self, batch_id: Any, limit: int = 100) -> List[Dict[str, Any]]:
        """Most recent edges discovered by a batch."""
        oid = to_object_id(batch_id)
        if oid is None:
            return []
        cursor = self.collection.find({"batch_id": oid}).sort([("found_at", DESCENDING)]).limit(limit)
        return list(cursor)
