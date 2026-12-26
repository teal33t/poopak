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
import uuid
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional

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
        self.hosts = database["crawl_hosts"]
        self.edges = database["edges"]
        self.documents = database["documents"]

    def _hosts(self, batch_id: Any, limit: int = 5000) -> List[Dict[str, Any]]:
        oid = to_object_id(batch_id)
        if oid is None:
            return []
        return list(self.hosts.find({"batch_id": oid}).sort([("done", -1)]).limit(limit))

    def batch_report(self, batch_id: Any) -> Optional[Dict[str, Any]]:
        """
        Structured report for one batch: summary, policy, stats, hosts, edges
        breakdown and recent page outcomes (JSON-safe).
        """
        batch = self.batches.find_by_id(batch_id)
        if batch is None:
            return None
        oid = batch["_id"]
        counts = self.jobs.counts_by_status(oid)
        depth = self.jobs.depth_histogram(oid)
        hosts = self._hosts(oid, limit=200)
        edges_group = list(
            self.edges.aggregate(
                [
                    {"$match": {"batch_id": oid}},
                    {"$group": {"_id": {"kind": "$kind", "is_followed": "$is_followed", "reason": "$reason"}, "count": {"$sum": 1}}},
                    {"$sort": {"count": -1}},
                ]
            )
        )
        recent = self.jobs.recent(oid, limit=25, exclude_status="queued")
        report = {
            "generator": {"name": "Poopak", "version": getattr(self.settings, "APP_VERSION", "")},
            "generated_at": datetime.utcnow(),
            "batch": {key: batch.get(key) for key in (
                "_id", "label", "labels", "status", "stop_reason", "error", "source", "preset", "priority",
                "requeue_of", "schedule_id", "watchlist_id", "created_at", "started_at", "finished_at",
                "submitted_by", "policy",
            )},
            "stats": batch.get("stats") or {},
            "job_counts": counts,
            "depth_histogram": depth,
            "documents": self.documents.count_documents({"seed_batch_id": str(oid)}),
            "hosts": [
                {
                    "host": host.get("host"),
                    "done": host.get("done", 0),
                    "failed": host.get("failed", 0),
                    "reserved": host.get("queued", 0),
                    "down": bool(host.get("down")),
                    "new_host": bool(host.get("new_host")),
                    "last_ok_at": host.get("last_ok_at"),
                }
                for host in hosts
            ],
            "hosts_total": self.hosts.count_documents({"batch_id": oid}),
            "edges": {
                "total": self.edges.count_documents({"batch_id": oid}),
                "by_kind": [
                    {
                        "kind": row["_id"].get("kind"),
                        "is_followed": bool(row["_id"].get("is_followed")),
                        "reason": row["_id"].get("reason") or "",
                        "count": row["count"],
                    }
                    for row in edges_group
                ],
            },
            "recent_jobs": [
                {
                    "url": job.get("url"),
                    "status": job.get("status"),
                    "http_status": job.get("http_status"),
                    "depth": job.get("depth"),
                    "links_found": job.get("links_found"),
                    "error": job.get("error"),
                    "reason": job.get("reason"),
                }
                for job in recent
            ],
        }
        return jsonable(report)

    _STIX_NAMESPACE = uuid.UUID("7d1e6f5e-4f2a-5d6c-9a1b-2c3d4e5f6071")

    def batch_stix(self, batch_id: Any) -> Optional[Dict[str, Any]]:
        """STIX 2.1 bundle with one indicator per onion host observed in the batch."""
        batch = self.batches.find_by_id(batch_id)
        if batch is None:
            return None
        oid = batch["_id"]
        stamp = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        namespace = self._STIX_NAMESPACE
        labels = [str(label) for label in (batch.get("labels") or [])][:8]
        objects: List[Dict[str, Any]] = [
            {
                "type": "identity",
                "spec_version": "2.1",
                "id": "identity--" + str(uuid.uuid5(namespace, "poopak-identity")),
                "created": stamp,
                "modified": stamp,
                "name": "Poopak",
                "identity_class": "system",
                "description": "Tor hidden-service crawler and index",
            }
        ]
        for host in self._hosts(oid, limit=5000):
            onion = host.get("host") or ""
            if not onion:
                continue
            objects.append(
                {
                    "type": "indicator",
                    "spec_version": "2.1",
                    "id": "indicator--" + str(uuid.uuid5(namespace, "onion:" + onion)),
                    "created": stamp,
                    "modified": stamp,
                    "name": onion,
                    "description": f"Tor onion service observed by Poopak ({int(host.get('done') or 0)} pages crawled)",
                    "pattern": f"[url:value = 'http://{onion}/']",
                    "pattern_type": "stix",
                    "valid_from": stamp,
                    "indicator_types": ["unknown"],
                    "labels": (["tor-onion-service"] + labels)[:10],
                    "x_poopak_batch_id": str(oid),
                    "x_poopak_onion_host": onion,
                    "x_poopak_pages_crawled": int(host.get("done") or 0),
                    "x_poopak_online": not bool(host.get("down")),
                    "x_poopak_first_seen": jsonable(host.get("first_seen_at")),
                    "x_poopak_last_ok": jsonable(host.get("last_ok_at")),
                }
            )
        return {
            "type": "bundle",
            "id": "bundle--" + str(uuid.uuid5(namespace, f"bundle:{oid}:{stamp}")),
            "objects": objects,
        }

    def batch_misp(self, batch_id: Any) -> Optional[Dict[str, Any]]:
        """MISP core-format event: onion hostnames + seed URLs as attributes."""
        batch = self.batches.find_by_id(batch_id)
        if batch is None:
            return None
        oid = batch["_id"]
        attributes: List[Dict[str, Any]] = []
        for host in self._hosts(oid, limit=5000):
            onion = host.get("host")
            if onion:
                attributes.append(
                    {
                        "type": "hostname",
                        "category": "Network activity",
                        "value": onion,
                        "to_ids": False,
                        "comment": f"Tor onion service — Poopak crawl batch {oid}, {int(host.get('done') or 0)} pages crawled",
                    }
                )
        for url in self.jobs.seed_urls(oid, limit=2000):
            attributes.append(
                {
                    "type": "link",
                    "category": "Network activity",
                    "value": url,
                    "to_ids": False,
                    "comment": "Seed URL from Poopak crawl batch",
                }
            )
        created = batch.get("created_at") or datetime.utcnow()
        tags = [{"name": "poopak:crawl-batch"}, {"name": f"poopak:batch-{str(oid)[:8]}"}] + [
            {"name": f"poopak:{str(label)[:60]}"} for label in (batch.get("labels") or [])
        ]
        info = f"Poopak crawl batch: {batch.get('label') or oid} ({batch.get('status')})"
        return {
            "Event": {
                "info": info[:255],
                "distribution": "0",
                "threat_level_id": "4",
                "analysis": "2",
                "date": created.strftime("%Y-%m-%d"),
                "published": False,
                "Orgc": {"name": "Poopak"},
                "Org": {"name": "Poopak"},
                "Attribute": attributes,
                "Tag": tags,
            }
        }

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
