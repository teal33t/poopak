"""
Job service: batch snapshots, controls and recovery.

The watcher reads a snapshot of a batch (progress, depth histogram, hosts,
recent pages, log tail). Controls pause, resume, cancel, retry and requeue a
batch. ``reconcile_stale`` re-queues slices whose RQ job died, so a worker
crash or restart never strands a batch.
"""

import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from bson import ObjectId

from application.config import Settings
from application.crawler.batch_events import BatchEvents
from application.crawler.url_policy import CrawlPolicy
from application.infrastructure.database import get_database
from application.infrastructure.queue import QueueFactory, WorkerType
from application.repositories.crawl_job_repository import (
    JOB_QUEUED,
    JOB_STATUSES,
    CrawlHostRepository,
    CrawlJobRepository,
)
from application.repositories.edge_repository import EdgeRepository
from application.repositories.indexes import backfill_document_provenance, backfill_schedule_name_keys, ensure_crawl_indexes
from application.repositories.seed_batch_repository import (
    ACTIVE_BATCH_STATUSES,
    SeedBatchRepository,
    to_object_id,
)
from application.services.alert_service import notify_batch

logger = logging.getLogger(__name__)


def jsonable(value: Any) -> Any:
    """Convert Mongo/BSON values into JSON-safe structures."""
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        naive = value.replace(tzinfo=None) if value.tzinfo else value
        return naive.isoformat(timespec="seconds") + "Z"
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(item) for item in value]
    return value


def progress_from_counts(counts: Dict[str, int]) -> Dict[str, Any]:
    """Summarize job status counts into progress numbers."""
    total = sum(counts.values())
    queued = counts.get(JOB_QUEUED, 0)
    running = counts.get("running", 0)
    finished = total - queued - running
    percent = round(100.0 * finished / total, 1) if total else 0.0
    return {
        "total": total,
        "finished": finished,
        "queued": queued,
        "running": running,
        "done": counts.get("succeeded", 0),
        "failed": counts.get("failed", 0),
        "skipped": counts.get("skipped", 0),
        "cancelled": counts.get("cancelled", 0),
        "percent": percent,
    }


class JobService:
    """Reads and controls crawl batches."""

    def __init__(self, database, queue_factory: QueueFactory, settings: Settings):
        self.database = database
        self.queue_factory = queue_factory
        self.settings = settings
        self.batches = SeedBatchRepository(database)
        self.jobs = CrawlJobRepository(database)
        self.hosts = CrawlHostRepository(database)
        self.edges = EdgeRepository(database)
        self._events: Optional[BatchEvents] = None

    @property
    def events(self) -> BatchEvents:
        if self._events is None:
            self._events = BatchEvents(self.queue_factory.get_connection(WorkerType.CRAWLER))
        return self._events

    def list_batches(self, limit: int = 40) -> List[Dict[str, Any]]:
        """Recent batches with their job counts and progress."""
        batches = self.batches.find_recent(limit)
        ids = [batch["_id"] for batch in batches]
        counts: Dict[Any, Dict[str, int]] = defaultdict(dict)
        if ids:
            try:
                rows = self.jobs.collection.aggregate(
                    [
                        {"$match": {"batch_id": {"$in": ids}}},
                        {"$group": {"_id": {"batch": "$batch_id", "status": "$status"}, "n": {"$sum": 1}}},
                    ]
                )
                for row in rows:
                    counts[row["_id"]["batch"]][row["_id"]["status"]] = row["n"]
            except Exception as exc:
                logger.warning(f"Could not aggregate batch job counts: {exc}")
        result = []
        for batch in batches:
            batch = dict(batch)
            batch_counts = counts.get(batch["_id"], {})
            result.append({**jsonable(batch), "id": str(batch["_id"]), "counts": batch_counts, "progress": progress_from_counts(batch_counts)})
        return result

    def snapshot(self, batch_id: Any) -> Optional[Dict[str, Any]]:
        """
        Build the watcher snapshot of one batch.

        Args:
            batch_id: Seed batch ID

        Returns:
            JSON-safe dictionary, or None when the batch does not exist
        """
        batch = self.batches.find_by_id(batch_id)
        if batch is None:
            return None
        bid = batch["_id"]
        counts = self.jobs.counts_by_status(bid)
        progress = progress_from_counts(counts)
        stats = batch.get("stats") or {}
        started_at = batch.get("started_at")
        finished_at = batch.get("finished_at")
        now = datetime.utcnow()
        elapsed_sec = 0.0
        if isinstance(started_at, datetime):
            end = finished_at if isinstance(finished_at, datetime) else now
            elapsed_sec = max(0.0, (end - started_at).total_seconds())
        done = progress["done"]
        rate_per_min = round(done / (elapsed_sec / 60.0), 1) if elapsed_sec > 0 else 0.0
        policy = CrawlPolicy.from_dict(batch.get("policy"))
        try:
            depth = self.jobs.depth_histogram(bid)
            top_hosts = [
                {
                    "host": row.get("host"),
                    "queued": row.get("queued", 0),
                    "done": row.get("done", 0),
                    "failed": row.get("failed", 0),
                    "down": bool(row.get("down")),
                    "new_host": bool(row.get("new_host")),
                    "last_ok_at": row.get("last_ok_at"),
                    "last_failure_at": row.get("last_failure_at"),
                }
                for row in self.hosts.top(bid, limit=10)
            ]
            host_summary = self.hosts.summary(bid)
            recent = self.jobs.recent(bid, limit=25, exclude_status=JOB_QUEUED)
            log_lines = self.events.read_log(str(bid), limit=80)
        except Exception as exc:
            logger.warning(f"Could not build batch snapshot details for {bid}: {exc}")
            depth, top_hosts, host_summary, recent, log_lines = [], [], {"hosts": 0, "down": 0, "new_hosts": 0}, [], []
        status = batch.get("status")
        can = {
            "pause": status in ("queued", "running"),
            "resume": status == "paused",
            "cancel": status in ACTIVE_BATCH_STATUSES,
            "retry": status not in ACTIVE_BATCH_STATUSES and (progress["failed"] + progress["skipped"] + progress["cancelled"]) > 0,
            "requeue": status not in ("queued", "running"),
            "continue_skipped": status not in ACTIVE_BATCH_STATUSES and batch.get("stop_reason") == "pages_budget",
        }
        return jsonable(
            {
                "id": str(bid),
                "label": batch.get("label") or "",
                "labels": batch.get("labels") or [],
                "source": batch.get("source"),
                "submitted_by": batch.get("submitted_by"),
                "status": status,
                "stop_reason": batch.get("stop_reason"),
                "error": batch.get("error"),
                "errors": batch.get("errors") or [],
                "worker_id": batch.get("worker_id"),
                "heartbeat_at": batch.get("heartbeat_at"),
                "created_at": batch.get("created_at"),
                "started_at": started_at,
                "finished_at": finished_at,
                "requeue_of": batch.get("requeue_of"),
                "schedule_id": batch.get("schedule_id"),
                "watchlist_id": batch.get("watchlist_id"),
                "priority": batch.get("priority") or "normal",
                "source_file": batch.get("source_file"),
                "preset": batch.get("preset"),
                "policy": policy.to_dict(),
                "stats": stats,
                "counts": counts,
                "progress": progress,
                "elapsed_sec": round(elapsed_sec, 1),
                "rate_per_min": rate_per_min,
                "depth": depth,
                "hosts": top_hosts,
                "host_summary": host_summary,
                "recent_jobs": recent,
                "log": log_lines,
                "can": can,
            }
        )

    def pause(self, batch_id: Any) -> Tuple[bool, str]:
        """Pause a queued or running batch."""
        batch = self.batches.find_by_id(batch_id)
        if batch is None:
            return False, "Batch not found"
        status = batch.get("status")
        now = datetime.utcnow()
        if status == "queued":
            updated = self.batches.collection.find_one_and_update(
                {"_id": batch["_id"], "status": "queued"},
                {"$set": {"status": "paused", "updated_at": now}},
                return_document=True,
            )
            if updated:
                return True, "Batch paused"
        if status == "running":
            self.batches.collection.update_one(
                {"_id": batch["_id"], "status": "running"},
                {"$set": {"control.pause": True, "updated_at": now}},
            )
            return True, "Pausing — the slice stops at its next check"
        return False, f"Batch is {status}, not paused"

    def resume(self, batch_id: Any) -> Tuple[bool, str]:
        """Resume a paused batch."""
        oid = to_object_id(batch_id)
        if oid is None:
            return False, "Batch not found"
        now = datetime.utcnow()
        updated = self.batches.collection.find_one_and_update(
            {"_id": oid, "status": "paused"},
            {
                "$set": {
                    "status": "queued",
                    "control.pause": False,
                    "heartbeat_at": now,
                    "updated_at": now,
                }
            },
            return_document=True,
        )
        if not updated:
            return False, "Batch is not paused"
        from application.crawler.batch_runner import enqueue_batch_slice

        enqueue_batch_slice(str(oid), self.queue_factory, self.settings)
        return True, "Batch resumed"

    def cancel(self, batch_id: Any) -> Tuple[bool, str]:
        """Cancel a batch: queued pages are dropped, in-flight pages finish."""
        batch = self.batches.find_by_id(batch_id)
        if batch is None:
            return False, "Batch not found"
        status = batch.get("status")
        if status not in ACTIVE_BATCH_STATUSES:
            return False, f"Batch is already {status}"
        now = datetime.utcnow()
        dropped = self.jobs.update_many(
            batch["_id"],
            {"status": JOB_QUEUED},
            {"$set": {"status": "cancelled", "reason": "cancelled", "finished_at": now}},
        )
        self.batches.collection.update_one(
            {"_id": batch["_id"]},
            {
                "$set": {
                    "status": "cancelled",
                    "stop_reason": "cancelled",
                    "finished_at": now,
                    "current_token": None,
                    "control.cancel": True,
                    "updated_at": now,
                }
            },
        )
        updated = self.batches.find_by_id(batch["_id"])
        if updated:
            notify_batch(dict(updated), "batch.cancelled", self.settings)
        return True, f"Batch cancelled ({dropped} queued pages dropped)"

    def retry(self, batch_id: Any) -> Tuple[bool, str]:
        """Put failed, skipped and cancelled pages back in the queue."""
        batch = self.batches.find_by_id(batch_id)
        if batch is None:
            return False, "Batch not found"
        status = batch.get("status")
        if status in ACTIVE_BATCH_STATUSES:
            return False, f"Batch is still {status}"
        requeued = self.jobs.requeue(batch["_id"])
        if requeued == 0:
            return False, "Nothing to retry — no failed, skipped or cancelled pages"
        self.hosts.reset_down(batch["_id"])
        now = datetime.utcnow()
        counts = self.jobs.counts_by_status(batch["_id"])
        succeeded = counts.get("succeeded", 0)
        self.batches.collection.update_one(
            {"_id": batch["_id"]},
            {
                "$set": {
                    "status": "queued",
                    "stop_reason": None,
                    "error": None,
                    "finished_at": None,
                    "slice_failures": 0,
                    "started_at": now,
                    "current_token": None,
                    "heartbeat_at": now,
                    "control.pause": False,
                    "control.cancel": False,
                    "watch_evaluated": False,
                    "updated_at": now,
                    # Outcome counters are rebuilt from this run; enqueued/seeds
                    # and host totals stay as they are.
                    "stats.pages_done": succeeded,
                    "stats.pages_live": succeeded,
                    "stats.pages_failed": 0,
                    "stats.pages_skipped": 0,
                    "stats.pages_http_error": 0,
                    "stats.redirects_followed": 0,
                    "stats.redirects_blocked": 0,
                    "stats.links_found": 0,
                    "stats.links_followed": 0,
                    "stats.links_indexed": 0,
                    "stats.onions_found": 0,
                    "stats.hosts_down": 0,
                    "stats.screenshots": 0,
                    "stats.batch_budget_skipped": 0,
                    "stats.host_budget_skipped": 0,
                    "stats.clearnet_skipped": 0,
                    "stats.invalid_skipped": 0,
                    "stats.bytes_downloaded": 0,
                }
            },
        )
        from application.crawler.batch_runner import enqueue_batch_slice

        enqueue_batch_slice(str(batch["_id"]), self.queue_factory, self.settings)
        return True, f"Requeued {requeued} pages"

    def continue_budget_skipped(
        self, batch_id: Any, overrides: Optional[Dict[str, Any]] = None
    ) -> Tuple[bool, str]:
        """
        Resume a finished batch and queue onion targets skipped for batch_budget.

        Reads the skipped-link edges of the batch, inserts deterministic crawl
        jobs for unique URLs that are not already queued or fresh in the index,
        lifts the batch-wide page cap (0 = unlimited) and enqueues a new slice.
        """
        from application.crawler.batch_runner import _is_fresh, enqueue_batch_slice
        from application.crawler.url_policy import UrlKind, classify_url
        from application.services.seed_service import merge_policy_overrides

        oid = to_object_id(batch_id)
        if oid is None:
            return False, "Batch not found"
        batch = self.batches.find_by_id(oid)
        if batch is None:
            return False, "Batch not found"
        status = batch.get("status")
        if status in ACTIVE_BATCH_STATUSES:
            return False, f"Batch is still {status}"

        policy = CrawlPolicy.from_dict(batch.get("policy"))
        values = policy.to_dict()
        values = merge_policy_overrides(
            values,
            {"max_pages_per_host": 5000, "max_duration_hours": 720, **(overrides or {})},
        )
        values["max_pages_per_batch"] = 0
        policy = CrawlPolicy.from_dict(values)
        errors = policy.validate()
        if errors:
            return False, "; ".join(errors)

        existing_job_urls = set(self.jobs.collection.distinct("url", {"batch_id": oid}))
        documents = self.database["documents"]
        fresh_urls: Set[str] = set()
        try:
            for doc in documents.find({}, {"url": 1, "status": 1, "seen_time": 1, "last_crawled_at": 1}):
                if doc.get("url") and _is_fresh(doc, policy):
                    fresh_urls.add(doc["url"])
        except Exception as exc:
            logger.warning(f"Could not preload fresh documents for continuation: {exc}")

        cursor = self.edges.collection.aggregate(
            [
                {"$match": {"batch_id": oid, "reason": "batch_budget", "is_onion": True}},
                {
                    "$group": {
                        "_id": "$to_url",
                        "to_host": {"$first": "$to_host"},
                        "from_document_id": {"$first": "$from_document_id"},
                        "from_url": {"$first": "$from_url"},
                        "from_host": {"$first": "$from_host"},
                        "anchor_text": {"$first": "$anchor_text"},
                        "kind": {"$first": "$kind"},
                        "depth": {"$first": "$depth"},
                    }
                },
            ],
            allowDiskUse=True,
        )
        now = datetime.utcnow()
        inserted = 0
        seen: Set[str] = set()
        host_counts: Counter = Counter()
        pending: List[Dict[str, Any]] = []
        for edge in cursor:
            raw_url = edge.get("_id")
            if not raw_url or raw_url in existing_job_urls or raw_url in fresh_urls:
                continue
            info = classify_url(raw_url)
            if info.kind != UrlKind.ONION or not info.url or info.url in seen:
                continue
            seen.add(info.url)
            host = info.onion_host or edge.get("to_host") or ""
            if not host:
                continue
            parent_info = classify_url(edge.get("from_url") or "")
            pending.append(
                {
                    "_id": self.jobs.new_job_id(oid, info.url),
                    "batch_id": oid,
                    "url": info.url,
                    "onion_host": host,
                    "netloc": info.netloc,
                    "depth": int(edge.get("depth") or 1),
                    "priority": 1,
                    "kind": edge.get("kind") if edge.get("kind") in ("link", "mention") else "link",
                    "parent_document_id": edge.get("from_document_id"),
                    "parent_url": edge.get("from_url"),
                    "parent_host": edge.get("from_host"),
                    "anchor_text": (edge.get("anchor_text") or "")[:200],
                    "in_scope": bool(info.netloc == parent_info.netloc),
                    "status": JOB_QUEUED,
                    "stage": JOB_QUEUED,
                    "reason": None,
                    "http_status": None,
                    "document_id": None,
                    "links_found": 0,
                    "attempts": 0,
                    "error": None,
                    "created_at": now,
                }
            )
            host_counts[host] += 1
            if len(pending) >= 2000:
                inserted += self.jobs.insert_many(pending)
                pending = []
        if pending:
            inserted += self.jobs.insert_many(pending)
        if inserted == 0:
            return False, "No new batch-budget links to queue"

        known_hosts: Set[str] = set()
        try:
            known_hosts = set(documents.distinct("onion_host", {"onion_host": {"$in": list(host_counts)}}))
        except Exception as exc:
            logger.warning(f"Could not check known hosts for continuation: {exc}")
        try:
            self.hosts.reserve_many(oid, host_counts, policy.max_pages_per_host, known_hosts)
        except Exception as exc:
            logger.warning(f"Could not reserve host budgets for continuation: {exc}")

        now = datetime.utcnow()
        updated = self.batches.collection.update_one(
            {"_id": oid},
            {
                "$set": {
                    "status": "queued",
                    "stop_reason": None,
                    "error": None,
                    "finished_at": None,
                    "current_token": None,
                    "rq_job_id": None,
                    "heartbeat_at": now,
                    "updated_at": now,
                    "started_at": now,
                    "slice_failures": 0,
                    "control.pause": False,
                    "control.cancel": False,
                    "policy": policy.to_dict(),
                    "watch_evaluated": False,
                },
                "$inc": {"stats.enqueued": inserted},
            },
        )
        if updated.matched_count == 0:
            return False, "Batch not found"
        logger.info(f"Batch {oid}: queued {inserted} links skipped by batch_budget; resuming")
        enqueue_batch_slice(str(oid), self.queue_factory, self.settings)
        return True, f"Queued {inserted} links skipped by batch budget; batch resumed"

    def requeue(self, batch_id: Any, overrides: Optional[Dict[str, Any]] = None, submitted_by: str = "admin") -> Tuple[bool, str]:
        """Create a new batch from an existing batch's seeds, preserving history."""
        from application.services.seed_service import SeedService

        service = SeedService(self.database, self.queue_factory, self.settings)
        try:
            new_id = service.requeue(batch_id, overrides or {}, submitted_by)
        except Exception as exc:
            logger.warning(f"Requeue of batch {batch_id} failed: {exc}")
            return False, str(exc)
        return True, new_id

    def reconcile_stale(self) -> int:
        """
        Re-enqueue slices whose heartbeat or RQ job is gone.

        Returns:
            Number of batches re-enqueued
        """
        from application.crawler.batch_runner import enqueue_batch_slice

        now = datetime.utcnow()
        stale_running = now - timedelta(seconds=self.settings.STALE_SLICE_SECONDS)
        stale_queued = now - timedelta(seconds=self.settings.STALE_SLICE_SECONDS * 2)
        re_enqueued = 0
        try:
            candidates = self.batches.find_stale(stale_running)
        except Exception as exc:
            logger.warning(f"Could not scan for stale batches: {exc}")
            return 0
        for batch in candidates:
            status = batch.get("status")
            updated = batch.get("updated_at") or batch.get("created_at") or now
            if status == "running" and updated < stale_running:
                logger.warning(f"Batch {batch['_id']} heartbeat expired; re-enqueueing slice")
                self.batches.push_error(batch["_id"], "slice heartbeat expired; re-enqueued")
                if enqueue_batch_slice(str(batch["_id"]), self.queue_factory, self.settings):
                    re_enqueued += 1
            elif status == "queued" and updated < stale_queued and not self._rq_job_active(batch.get("rq_job_id")):
                logger.warning(f"Batch {batch['_id']} has no pending slice job; re-enqueueing")
                if enqueue_batch_slice(str(batch["_id"]), self.queue_factory, self.settings):
                    re_enqueued += 1
        return re_enqueued

    def reconcile_if_due(self) -> None:
        """Run reconcile_stale at most once every 30 seconds across processes."""
        try:
            redis = self.queue_factory.get_connection(WorkerType.PANEL)
            if redis.set("poopak:reconcile-lock", "1", nx=True, ex=30):
                self.reconcile_stale()
        except Exception as exc:
            logger.debug(f"Reconcile skipped: {exc}")

    def _rq_job_active(self, job_id: Optional[str]) -> bool:
        if not job_id:
            return False
        try:
            from rq.job import Job

            job = Job.fetch(job_id, connection=self.queue_factory.get_connection(WorkerType.CRAWLER))
            status = job.get_status()
            value = getattr(status, "value", status)
            return value in ("queued", "started", "deferred", "scheduled")
        except Exception:
            return False


def prepare_crawl_engine(settings: Optional[Settings] = None, database=None, queue_factory: Optional[QueueFactory] = None) -> None:
    """
    Bring the database schema up to date and recover stranded batches.

    Called at web startup and before the crawler worker starts.

    Args:
        settings: Application settings
        database: MongoDB database (lazy when omitted)
        queue_factory: Queue factory (built from settings when omitted)
    """
    from application.config import settings as default_settings

    settings = settings or default_settings
    if database is None:
        database = get_database()
    queue_factory = queue_factory or QueueFactory(settings)
    try:
        ensure_crawl_indexes(database)
        backfill_document_provenance(database, limit=2000)
        backfill_schedule_name_keys(database)
    except Exception as exc:
        logger.warning(f"Crawl index setup failed: {exc}")
    try:
        JobService(database, queue_factory, settings).reconcile_stale()
    except Exception as exc:
        logger.warning(f"Stale batch reconcile failed: {exc}")
