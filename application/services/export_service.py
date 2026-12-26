"""
CSV / JSON export of crawl batches and their per-URL jobs.

Exports stream from MongoDB cursors so a 50k-job batch never has to be held in
memory. Column definitions and row builders are pure functions so their shape
is unit-testable.
"""

import csv
import io
import json
import logging
from typing import Any, Dict, Iterator, List

from application.repositories.crawl_job_repository import CrawlJobRepository
from application.repositories.seed_batch_repository import SeedBatchRepository, to_object_id
from application.services.job_service import jsonable

logger = logging.getLogger(__name__)

BATCH_EXPORT_COLUMNS = [
    "id", "label", "status", "stop_reason", "source", "preset", "priority",
    "schedule_id", "watchlist_id", "requeue_of", "created_at", "started_at", "finished_at",
    "seeds", "enqueued", "pages_done", "pages_failed", "pages_skipped", "hosts_seen",
    "hosts_new", "hosts_down", "onions_found", "links_found", "redirects_followed",
    "redirects_blocked", "bytes_downloaded", "screenshots", "labels",
]
JOB_EXPORT_COLUMNS = [
    "url", "depth", "kind", "status", "reason", "outcome", "http_status",
    "links_found", "fetch_ms", "total_ms", "error", "document_id", "created_at", "finished_at",
]


def csv_line(values: List[Any]) -> str:
    """Format one CSV row (newline included)."""
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerow(["" if value is None else value for value in values])
    return buffer.getvalue()


def batch_export_fields(batch: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten a seed batch document into export columns."""
    stats = batch.get("stats") or {}
    return {
        "id": jsonable(batch.get("_id")),
        "label": batch.get("label") or "",
        "status": batch.get("status") or "",
        "stop_reason": batch.get("stop_reason") or "",
        "source": batch.get("source") or "",
        "preset": batch.get("preset") or "",
        "priority": batch.get("priority") or "normal",
        "schedule_id": jsonable(batch.get("schedule_id")),
        "watchlist_id": jsonable(batch.get("watchlist_id")),
        "requeue_of": batch.get("requeue_of") or "",
        "created_at": jsonable(batch.get("created_at")),
        "started_at": jsonable(batch.get("started_at")),
        "finished_at": jsonable(batch.get("finished_at")),
        "seeds": stats.get("seeds", 0),
        "enqueued": stats.get("enqueued", 0),
        "pages_done": stats.get("pages_done", 0),
        "pages_failed": stats.get("pages_failed", 0),
        "pages_skipped": stats.get("pages_skipped", 0),
        "hosts_seen": stats.get("hosts_seen", 0),
        "hosts_new": stats.get("hosts_new", 0),
        "hosts_down": stats.get("hosts_down", 0),
        "onions_found": stats.get("onions_found", 0),
        "links_found": stats.get("links_found", 0),
        "redirects_followed": stats.get("redirects_followed", 0),
        "redirects_blocked": stats.get("redirects_blocked", 0),
        "bytes_downloaded": stats.get("bytes_downloaded", 0),
        "screenshots": stats.get("screenshots", 0),
        "labels": ";".join(batch.get("labels") or []),
    }


def job_export_fields(job: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten a crawl job document into export columns."""
    return {
        "url": job.get("url") or "",
        "depth": job.get("depth", 0),
        "kind": job.get("kind") or "",
        "status": job.get("status") or "",
        "reason": job.get("reason") or "",
        "outcome": job.get("outcome") or "",
        "http_status": job.get("http_status"),
        "links_found": job.get("links_found"),
        "fetch_ms": job.get("fetch_ms"),
        "total_ms": job.get("total_ms"),
        "error": job.get("error") or "",
        "document_id": jsonable(job.get("document_id")),
        "created_at": jsonable(job.get("created_at")),
        "finished_at": jsonable(job.get("finished_at")),
    }


class ExportService:
    """Streams batch and job exports."""

    def __init__(self, database, settings=None):
        self.database = database
        self.settings = settings
        self.batches = SeedBatchRepository(database)
        self.jobs = CrawlJobRepository(database)

    def batches_csv(self) -> Iterator[str]:
        """Header + one row per batch, newest first."""
        yield csv_line(BATCH_EXPORT_COLUMNS)
        for batch in self.batches.find_all(limit=2000):
            fields = batch_export_fields(batch)
            yield csv_line([fields[column] for column in BATCH_EXPORT_COLUMNS])

    def jobs_csv(self, batch_id) -> Iterator[str]:
        """Header + one row per crawl job of a batch, ordered by depth."""
        oid = to_object_id(batch_id)
        if oid is None:
            return
        yield csv_line(JOB_EXPORT_COLUMNS)
        cursor = self.jobs.collection.find({"batch_id": oid}).sort([("depth", 1), ("_id", 1)]).batch_size(500)
        for job in cursor:
            fields = job_export_fields(job)
            yield csv_line([fields[column] for column in JOB_EXPORT_COLUMNS])

    def jobs_json(self, batch_id) -> Iterator[str]:
        """JSON array of job objects."""
        oid = to_object_id(batch_id)
        if oid is None:
            yield "[]\n"
            return
        yield "["
        first = True
        cursor = self.jobs.collection.find({"batch_id": oid}).sort([("depth", 1), ("_id", 1)]).batch_size(500)
        for job in cursor:
            fields = job_export_fields(job)
            yield ("" if first else ",") + json.dumps(fields, ensure_ascii=False)
            first = False
        yield "]\n"
