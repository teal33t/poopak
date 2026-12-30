"""
Seed service: classify, preview and commit seed lists.

Preview and commit both parse the same input through the same classifier, so
what the operator confirmed is exactly what gets queued: commit only drops
what was classified as non-crawlable or explicitly excluded.
"""

import logging
from collections import Counter
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from application.config import Settings
from application.config.constants import MAX_SEEDS_PER_BATCH, PREVIEW_ROW_LIMIT
from application.crawler.batch_runner import enqueue_batch_slice
from application.crawler.url_policy import (
    CrawlPolicy,
    UrlKind,
    canonicalize_url,
    classify_url,
    split_seed_text,
)
from application.infrastructure.queue import QueueFactory
from application.repositories.crawl_job_repository import CrawlHostRepository, CrawlJobRepository
from application.repositories.seed_batch_repository import SeedBatchRepository, to_object_id
from application.utils.exceptions import DocumentNotFoundError, ValidationError

logger = logging.getLogger(__name__)

MAX_LABELS = 20
MAX_LABEL_LENGTH = 48


def normalize_labels(labels: Optional[Iterable[str]]) -> List[str]:
    """
    Normalize human labels (a.k.a. tags) on a batch.

    Args:
        labels: Strings, a comma-separated string, or None

    Returns:
        Lowercase, deduplicated, length-limited labels
    """
    if labels is None:
        return []
    if isinstance(labels, str):
        labels = labels.split(",")
    result: List[str] = []
    for raw in labels:
        label = "-".join(str(raw).strip().lower().split())
        if not label:
            continue
        label = label[:MAX_LABEL_LENGTH]
        if label not in result:
            result.append(label)
        if len(result) >= MAX_LABELS:
            break
    return result


def merge_policy_overrides(values: Dict[str, Any], overrides: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Apply requeue overrides onto an existing policy dictionary.

    ``target_depth=None`` means "unlimited" and is a real value, not an empty
    field; every other None or "" means "keep the current value".

    Args:
        values: Policy dictionary from the original batch (mutated copy is returned)
        overrides: Submitted overrides

    Returns:
        Merged policy dictionary
    """
    for key, value in (overrides or {}).items():
        if key not in values:
            continue
        if value is None:
            if key == "target_depth":
                values[key] = None
            continue
        if value != "":
            values[key] = value
    return values


def canonical_seed_targets(text: str) -> List[Any]:
    """
    Extract canonical, deduplicated v3 onion targets from raw seed text.

    Args:
        text: Pasted or uploaded seed content

    Returns:
        List of UrlInfo for the crawlable v3 onion URLs, in order
    """
    seen: Set[str] = set()
    targets = []
    for raw in split_seed_text(text):
        info = classify_url(raw)
        if info.kind != UrlKind.ONION or info.url in seen:
            continue
        seen.add(info.url)
        targets.append(info)
    return targets


class SeedService:
    """Preview, commit and requeue seed batches."""

    def __init__(self, database, queue_factory: QueueFactory, settings: Settings):
        self.database = database
        self.queue_factory = queue_factory
        self.settings = settings
        self.batches = SeedBatchRepository(database)
        self.jobs = CrawlJobRepository(database)
        self.hosts = CrawlHostRepository(database)
        self.documents = database["documents"]

    def preview(self, text: str) -> Dict[str, Any]:
        """
        Classify a seed list without queueing anything.

        Args:
            text: Pasted or uploaded seed content

        Returns:
            Dictionary with preview rows (first PREVIEW_ROW_LIMIT tokens) and a
            summary of every classification state
        """
        tokens = split_seed_text(text)
        rows: List[Dict[str, Any]] = []
        summary: Counter = Counter()
        seen: Set[str] = set()
        ok_urls: List[str] = []
        for raw in tokens[:MAX_SEEDS_PER_BATCH]:
            info = classify_url(raw)
            summary["total"] += 1
            state = info.kind
            if info.kind == UrlKind.ONION:
                if info.url in seen:
                    state = "duplicate"
                else:
                    seen.add(info.url)
                    ok_urls.append(info.url)
            summary[state] += 1
            if len(rows) < PREVIEW_ROW_LIMIT:
                rows.append(
                    {
                        "raw": raw[:300],
                        "url": info.url[:300],
                        "state": state,
                        "host": info.onion_host,
                        "indexed": False,
                    }
                )
        indexed = self._indexed_urls(ok_urls)
        summary["indexed"] = len(indexed)
        for row in rows:
            if row["state"] == UrlKind.ONION and row["url"] in indexed:
                row["indexed"] = True
        return {
            "rows": rows,
            "summary": dict(summary),
            "truncated": len(tokens) > PREVIEW_ROW_LIMIT,
            "over_limit": len(tokens) > MAX_SEEDS_PER_BATCH,
        }

    def commit(
        self,
        text: str,
        *,
        label: str = "",
        labels: Optional[Iterable[str]] = None,
        policy: Optional[CrawlPolicy] = None,
        preset: str = "custom",
        source: str = "studio",
        submitted_by: str = "admin",
        excluded_urls: Optional[Iterable[str]] = None,
        source_file: Optional[str] = None,
        priority: str = "normal",
    ) -> str:
        """
        Create a seed batch and queue its first slice.

        Args:
            text: Pasted or uploaded seed content
            label: Human-readable batch name
            labels: Human labels inherited by discovered documents
            policy: Crawl policy snapshot
            preset: Preset name (for display)
            source: Where the batch came from
            submitted_by: Operator identifier
            excluded_urls: Canonical URLs the operator unticked in the preview
            source_file: Name of the uploaded file, if any

        Returns:
            New batch ID

        Raises:
            ValidationError: If the list has no crawlable onion address or the
                policy is invalid
        """
        policy = policy or CrawlPolicy()
        errors = policy.validate()
        if errors:
            raise ValidationError("; ".join(errors))
        tokens = split_seed_text(text)
        if len(tokens) > MAX_SEEDS_PER_BATCH:
            raise ValidationError(f"Seed list exceeds the limit of {MAX_SEEDS_PER_BATCH} URLs")
        excluded = {canonicalize_url(url) for url in (excluded_urls or [])}
        targets = []
        seen: Set[str] = set()
        skipped: Counter = Counter()
        for raw in tokens:
            info = classify_url(raw)
            if info.kind != UrlKind.ONION:
                skipped["not_onion"] += 1
                continue
            if info.url in seen:
                skipped["duplicate"] += 1
                continue
            if info.url in excluded:
                skipped["excluded"] += 1
                continue
            seen.add(info.url)
            targets.append(info)
        if not targets:
            raise ValidationError("No crawlable onion v3 addresses in the seed list")
        return self._create_batch(
            targets,
            label=label,
            labels=normalize_labels(labels),
            policy=policy,
            preset=preset,
            source=source,
            submitted_by=submitted_by,
            source_file=source_file,
            skipped=dict(skipped),
            priority=priority,
        )

    def requeue(
        self,
        batch_id: Any,
        overrides: Optional[Dict[str, Any]] = None,
        submitted_by: str = "admin",
    ) -> str:
        """
        Start a new batch from the seeds of an existing one.

        History is preserved: the original batch, its jobs, documents and
        edges stay untouched; the new batch links back via ``requeue_of``.

        Args:
            batch_id: Batch to requeue
            overrides: Policy fields to change for the new batch
            submitted_by: Operator identifier

        Returns:
            New batch ID
        """
        original = self.batches.find_by_id(batch_id)
        if original is None:
            raise DocumentNotFoundError(f"Seed batch {batch_id} not found")
        seeds = self.jobs.seed_urls(batch_id)
        if not seeds:
            raise ValidationError("Batch has no seed URLs to requeue")
        values = CrawlPolicy.from_dict(original.get("policy")).to_dict()
        values = merge_policy_overrides(values, overrides)
        policy = CrawlPolicy.from_dict(values)
        errors = policy.validate()
        if errors:
            raise ValidationError("; ".join(errors))
        targets = [classify_url(url) for url in seeds]
        targets = [info for info in targets if info.kind == UrlKind.ONION]
        label = original.get("label") or "Seed batch"
        return self._create_batch(
            targets,
            label=f"{label} (requeue)",
            labels=normalize_labels(original.get("labels")),
            policy=policy,
            preset="custom",
            source="requeue",
            submitted_by=submitted_by,
            source_file=original.get("source_file"),
            skipped={},
            requeue_of=str(original["_id"]),
            priority=original.get("priority") or "normal",
        )

    def _create_batch(
        self, targets, *, label, labels, policy, preset, source, submitted_by, source_file, skipped, requeue_of=None, priority="normal"
    ) -> str:
        now = datetime.utcnow()
        batch_id = self.batches.create(
            {
                "label": (label or "").strip()[:160] or f"Seed batch {now.strftime('%Y-%m-%d %H:%M')}",
                "labels": labels,
                "source": source,
                "submitted_by": submitted_by,
                "policy": policy.to_dict(),
                "preset": preset,
                "priority": priority if priority in ("normal", "high") else "normal",
                "status": "queued",
                "stop_reason": None,
                "error": None,
                "errors": [],
                "control": {"pause": False, "cancel": False},
                "stats": {"seeds": 0, "enqueued": 0, "not_onion_skipped": skipped.get("not_onion", 0), "duplicate_skipped": skipped.get("duplicate", 0), "excluded_skipped": skipped.get("excluded", 0)},
                "source_file": source_file,
                "requeue_of": requeue_of,
                "current_token": None,
                "rq_job_id": None,
                "heartbeat_at": None,
            }
        )
        oid = to_object_id(batch_id)
        hosts_needed = sorted({info.onion_host for info in targets})
        known_hosts: Set[str] = set()
        if hosts_needed:
            try:
                known_hosts = set(self.documents.distinct("onion_host", {"onion_host": {"$in": hosts_needed}}))
            except Exception as exc:
                logger.warning(f"Could not check known hosts: {exc}")
        docs = []
        reserved_hosts: Set[str] = set()
        host_counts: Counter = Counter()
        for info in targets:
            docs.append(
                {
                    "_id": self.jobs.new_job_id(batch_id, info.url),
                    "batch_id": oid,
                    "url": info.url,
                    "onion_host": info.onion_host,
                    "netloc": info.netloc,
                    "depth": 0,
                    "priority": 0,
                    "kind": "seed",
                    "parent_document_id": None,
                    "parent_url": None,
                    "anchor_text": None,
                    "in_scope": True,
                    "status": "queued",
                    "stage": "queued",
                    "reason": None,
                    "http_status": None,
                    "document_id": None,
                    "links_found": 0,
                    "attempts": 0,
                    "error": None,
                    "created_at": now,
                }
            )
            # Every seed reserves a slot: several seeds on one host must all
            # count against that host's per-batch budget.
            reserved_hosts.add(info.onion_host)
            host_counts[info.onion_host] += 1
        self.hosts.reserve_many(oid, host_counts, policy.max_pages_per_host, known_hosts)
        inserted = self.jobs.insert_many(docs)
        self.batches.collection.update_one(
            {"_id": oid},
            {
                "$set": {
                    "stats.seeds": inserted,
                    "stats.enqueued": inserted,
                    "stats.hosts_seen": len(reserved_hosts),
                    "stats.hosts_new": len(reserved_hosts - known_hosts),
                }
            },
        )
        enqueue_batch_slice(batch_id, self.queue_factory, self.settings)
        logger.info(f"Seed batch {batch_id} queued with {inserted} seeds (policy preset: {preset})")
        return batch_id

    def _indexed_urls(self, urls: List[str]) -> Set[str]:
        """Return the subset of URLs that already exist in the document index."""
        found: Set[str] = set()
        for start in range(0, len(urls), 1000):
            chunk = urls[start : start + 1000]
            try:
                found.update(self.documents.distinct("url", {"url": {"$in": chunk}}))
            except Exception as exc:
                logger.warning(f"Could not check indexed URLs: {exc}")
        return found
