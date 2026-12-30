"""
Batch crawl runner.

A seed batch is processed as short, self-resuming RQ jobs ("slices"). Each
slice claims queued crawl_jobs atomically, fetches them with bounded
concurrency through Tor, stores documents with their provenance, enqueues the
links it discovered and then hands the next slice back to the queue.

Slices keep every RQ job well under the worker timeout, let single-URL crawls
interleave with a long batch, and make a batch survive worker restarts: the
frontier and every counter live in MongoDB, only the live tail lives in Redis.
"""

import hashlib
import logging
import queue
import random
import shutil
import threading
import time
import uuid
from collections import Counter, defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from pymongo import ReturnDocument

from application.config import Settings
from application.config.constants import (
    BATCH_SLICE_MAX_PAGES,
    HTTP_SERVICE_UNAVAILABLE,
    MAX_LINKS_PER_PAGE_DOC,
    QUEUE_BATCH,
    QUEUE_BATCH_HIGH,
)
from application.crawler.batch_events import BatchEvents, RedisLogHandler
from application.crawler.browser_render import RenderUnavailable, render_page, should_render_page, shutdown_browser
from application.crawler.curl import FetchResult, fetch
from application.crawler.data_storage import DataStorage
from application.crawler.html_extractors import Extractor
from application.crawler.screenshot import get_screenshot
from application.crawler.worker_connector import redis_connection
from application.crawler.url_policy import (
    CrawlPolicy,
    UrlKind,
    canonicalize_url,
    classify_url,
    extract_onion_hosts,
    evaluate_url,
    redirect_guard,
)
from application.infrastructure.database import get_database
from application.infrastructure.queue import QueueFactory, WorkerType
from application.repositories.crawl_job_repository import (
    JOB_CANCELLED,
    JOB_FAILED,
    JOB_QUEUED,
    JOB_SKIPPED,
    JOB_SUCCEEDED,
    CrawlHostRepository,
    CrawlJobRepository,
)
from application.repositories.edge_repository import EdgeRepository
from application.repositories.seed_batch_repository import SeedBatchRepository, to_object_id
from application.services.alert_service import notify_batch
from application.services.enrichment_service import enrichment_from_fields

logger = logging.getLogger(__name__)

STATS_FLUSH_SECONDS = 5.0
CONTROL_CHECK_SECONDS = 1.0
DISK_CHECK_SECONDS = 5.0
IDLE_LIMIT_SECONDS = 60.0
SCREENSHOT_DRAIN_SECONDS = 90
STUB_CONTENT_FIELDS = {
    "html": None,
    "body": None,
    "title": None,
    "links": [],
    "images": [],
    "emails": [],
    "addresses": {},
    "pgp": [],
    "capture_id": None,
    "content_hash": None,
    "enrichment": None,
    "render_engine": None,
}
TEXT_ONLY_BODY_CHARS = 200000


def _current_settings() -> Settings:
    from application.config import settings as default_settings

    return default_settings


def _free_gb(path: str) -> Optional[float]:
    try:
        return shutil.disk_usage(path).free / (1024 ** 3)
    except Exception:
        return None


def _is_fresh(doc: Dict[str, Any], policy: CrawlPolicy) -> bool:
    """
    Whether an existing document is recent enough to skip a re-crawl.

    Live pages (2xx) and redirect stubs (3xx) count as fresh for
    ``recrawl_after_days``; error responses are retried on next discovery.
    """
    if policy.recrawl_after_days <= 0:
        return False
    status = doc.get("status") or 0
    if not 200 <= int(status) < 400:
        return False
    seen = doc.get("last_crawled_at") or doc.get("seen_time")
    if isinstance(seen, str):
        try:
            from dateutil import parser as date_parser

            seen = date_parser.parse(seen)
        except Exception:
            return False
    if not isinstance(seen, datetime):
        return False
    if seen.tzinfo is not None:
        seen = seen.replace(tzinfo=None)
    return (datetime.utcnow() - seen) < timedelta(days=policy.recrawl_after_days)


def _hash_text(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8", "replace")).hexdigest()[:16]


def _looks_like_html(result: FetchResult) -> bool:
    content_type = result.content_type
    if content_type in ("", "text/html", "application/xhtml+xml"):
        return True
    if content_type.startswith("text/") or "xml" in content_type or "json" in content_type:
        return False
    head = (result.html or "")[:4096].lower()
    return "<html" in head or "<!doctype html" in head or "<body" in head


def extract_page(result: FetchResult, policy: CrawlPolicy) -> Optional[Dict[str, Any]]:
    """
    Extract searchable fields from a fetch result.

    HTML pages are parsed for links, anchor text, body text, title, images,
    e-mails and cryptocurrency addresses. Other text responses (plain text,
    JSON, XML) are kept as body text and scanned for onion mentions.

    Args:
        result: Fetch result with ``html`` set
        policy: Crawl policy (limits how many links are kept)

    Returns:
        Dictionary of document content fields, or None when there is no body
    """
    if result.html is None:
        return None
    if _looks_like_html(result):
        extractor = Extractor(base_url=result.final_url, html=result.html)
        body = extractor.get_body() or ""
        links = extractor.get_links()[: max(policy.max_links_per_page, MAX_LINKS_PER_PAGE_DOC)]
        emails = extractor.get_emails()
        addresses = extractor.get_addresses()
        pgp = extractor.get_pgps()
        return {
            "html": result.html,
            "body": body,
            "title": extractor.get_title(),
            "links": links,
            "images": extractor.get_img_links()[:100],
            "emails": emails,
            "addresses": addresses,
            "pgp": pgp,
            "onion_hosts": extractor.get_onion_hosts(),
            "content_hash": _hash_text(body or result.html),
            "enrichment": enrichment_from_fields(emails, addresses, pgp, links, body),
        }
    text = " ".join(result.html.split())[:TEXT_ONLY_BODY_CHARS]
    return {
        "html": None,
        "body": text,
        "title": None,
        "links": [],
        "images": [],
        "emails": [],
        "addresses": {},
        "pgp": [],
        "onion_hosts": extract_onion_hosts(result.html),
        "content_hash": _hash_text(text),
        "enrichment": enrichment_from_fields([], {}, [], [], text),
    }


def _content_fields(extracted: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not extracted:
        return {}
    return {
        key: extracted.get(key)
        for key in (
            "html",
            "body",
            "title",
            "links",
            "images",
            "emails",
            "addresses",
            "pgp",
            "content_hash",
            "enrichment",
            "render_engine",
        )
    }


class _ScreenshotQueue:
    """Small background pool so screenshots never block a crawl slot."""

    def __init__(self, ctx: "_SliceContext", enabled: bool, workers: int = 2):
        self.ctx = ctx
        self.enabled = enabled and ctx.policy.screenshot_policy != "off"
        self._queue: Optional[queue.Queue] = queue.Queue() if self.enabled else None
        self._threads: List[threading.Thread] = []
        if self.enabled:
            for index in range(max(1, workers)):
                thread = threading.Thread(target=self._run, name=f"screenshot-{index}", daemon=True)
                thread.start()
                self._threads.append(thread)

    def submit(self, url: str, document_id: Any) -> bool:
        if not self.enabled or self._queue is None:
            return False
        try:
            self._queue.put_nowait((url, document_id))
            return True
        except queue.Full:
            return False

    def _run(self) -> None:
        assert self._queue is not None
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                url, document_id = item
                capture_id = uuid.uuid4().hex
                if get_screenshot(url, capture_id):
                    self.ctx.documents.update(document_id, {"capture_id": capture_id})
                    self.ctx.count("screenshots")
                else:
                    logger.warning(f"Screenshot not captured for {url}")
            except Exception as exc:
                logger.warning(f"Screenshot task failed: {exc}")
            finally:
                self._queue.task_done()

    def close(self, timeout: int = SCREENSHOT_DRAIN_SECONDS) -> None:
        if not self.enabled or self._queue is None:
            return
        for _ in self._threads:
            self._queue.put(None)
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(max(0.1, deadline - time.monotonic()))


class _SliceContext:
    """State shared by the worker threads of one slice."""

    def __init__(
        self,
        batch: Dict[str, Any],
        policy: CrawlPolicy,
        settings: Settings,
        worker_id: str,
        batches: SeedBatchRepository,
        jobs: CrawlJobRepository,
        hosts: CrawlHostRepository,
        edges: EdgeRepository,
        storage: DataStorage,
        events: BatchEvents,
    ):
        self.batch_id = batch["_id"]
        self.batch_id_str = str(batch["_id"])
        self.policy = policy
        self.settings = settings
        self.worker_id = worker_id
        self.batches = batches
        self.jobs = jobs
        self.hosts = hosts
        self.edges = edges
        self.storage = storage
        self.documents = storage.repository
        self.events = events
        self.lock = threading.Lock()
        self.inflight_hosts: Counter = Counter()
        self.host_ready_at: Dict[str, float] = {}
        self.down_hosts: Set[str] = set()
        self.screenshotted_hosts: Set[str] = set()
        self.batch_hosts: Set[str] = set(hosts.host_names(batch["_id"]))
        self.batch_labels: List[str] = list(batch.get("labels") or [])
        self.enqueued = int((batch.get("stats") or {}).get("enqueued") or 0)
        self.pending_stats: Dict[str, int] = defaultdict(int)
        self.pages_started = 0
        self.bytes = 0
        self.had_budget_skips = 0
        self._last_flush = time.monotonic()
        self._flushing = False
        self._last_disk_check = 0.0
        self._screenshots_ok = True
        self.screenshots = _ScreenshotQueue(self, enabled=True)

    def count(self, key: str, amount: int = 1) -> None:
        if not amount:
            return
        with self.lock:
            self.pending_stats[key] += amount
            due = (time.monotonic() - self._last_flush) > STATS_FLUSH_SECONDS and not self._flushing
        if due:
            self.flush_stats()

    def try_reserve_batch(self, n: int = 1) -> bool:
        """Reserve n pages of the batch-wide page budget (0 = unlimited)."""
        with self.lock:
            cap = self.policy.max_pages_per_batch
            if cap and self.enqueued + n > cap:
                return False
            self.enqueued += n
            return True

    def release_batch(self, n: int) -> None:
        """Return unused page budget (jobs that turned out to be duplicates)."""
        if not n:
            return
        with self.lock:
            self.enqueued = max(0, self.enqueued - n)

    def publish(self, event_type: str, **fields: Any) -> None:
        payload = {"type": event_type, "ts": datetime.utcnow().isoformat() + "Z"}
        payload.update(fields)
        self.events.publish(self.batch_id_str, payload)

    def flush_stats(self, force: bool = False) -> None:
        with self.lock:
            if self._flushing:
                return
            if not force and not self.pending_stats and (time.monotonic() - self._last_flush) < STATS_FLUSH_SECONDS:
                return
            increments = dict(self.pending_stats)
            self.pending_stats.clear()
            self._flushing = True
            self._last_flush = time.monotonic()
        try:
            self.batches.add_stats(
                self.batch_id,
                increments,
                {"heartbeat_at": datetime.utcnow(), "worker_id": self.worker_id},
            )
            if increments:
                self.publish(
                    "batch.progress",
                    pages_done=increments.get("pages_done", 0),
                    pages_failed=increments.get("pages_failed", 0),
                    enqueued=self.enqueued,
                    hosts_seen=increments.get("hosts_seen", 0),
                )
        except Exception as exc:
            logger.warning(f"Could not flush stats for batch {self.batch_id_str}: {exc}")
        finally:
            with self.lock:
                self._flushing = False

    def screenshots_allowed(self) -> bool:
        now = time.monotonic()
        if now - self._last_disk_check >= DISK_CHECK_SECONDS:
            self._last_disk_check = now
            free = _free_gb(self.settings.SCREENSHOT_UPLOAD_DIR)
            self._screenshots_ok = free is None or free >= self.settings.DISK_SCREENSHOT_MIN_FREE_GB
        return self._screenshots_ok


class _ControlState:
    """Cached view of the batch document: pause/cancel flags, time and disk budgets."""

    def __init__(self, batch_id: Any, token: str, policy: CrawlPolicy, started_at: datetime):
        self.batch_id = batch_id
        self.token = token
        self.policy = policy
        self.started_at = started_at
        self.batch: Optional[Dict[str, Any]] = None
        self._checked = 0.0
        self._disk_checked = 0.0
        self._disk_low = False

    def check(self, batches: SeedBatchRepository, settings: Settings) -> Optional[str]:
        now_mono = time.monotonic()
        if now_mono - self._checked >= CONTROL_CHECK_SECONDS:
            self.batch = batches.find_by_id(self.batch_id)
            self._checked = now_mono
        batch = self.batch or {}
        if batch.get("status") not in ("queued", "running"):
            return "status_changed"
        if batch.get("current_token") != self.token:
            return "status_changed"
        control = batch.get("control") or {}
        if control.get("cancel"):
            return "cancel"
        if control.get("pause"):
            return "pause"
        if now_mono - self._disk_checked >= DISK_CHECK_SECONDS:
            free = _free_gb(settings.SCREENSHOT_UPLOAD_DIR)
            self._disk_low = free is not None and free < settings.DISK_MIN_FREE_GB
            self._disk_checked = now_mono
        if self._disk_low:
            return "disk"
        started = batch.get("started_at") or self.started_at
        if isinstance(started, datetime) and datetime.utcnow() - started > timedelta(hours=self.policy.max_duration_hours):
            return "time_budget"
        return None


def _first_discovered(job: Dict[str, Any], batch_id: str, now: datetime) -> Dict[str, Any]:
    is_seed = job.get("kind") == "seed"
    return {
        "type": "seed" if is_seed else job.get("kind", "link"),
        "batch_id": batch_id,
        "parent_document_id": None if is_seed else (str(job.get("parent_document_id")) if job.get("parent_document_id") else None),
        "parent_url": None if is_seed else job.get("parent_url"),
        "anchor_text": job.get("anchor_text"),
        "discovered_at": now,
        "depth": int(job.get("depth") or 0),
    }


def _upsert_document(
    ctx: _SliceContext,
    job: Dict[str, Any],
    *,
    url: str,
    final_url: Optional[str],
    status: int,
    content: Dict[str, Any],
    existing: Optional[Dict[str, Any]],
    first_discovered: Optional[Dict[str, Any]],
    crawl_status: str,
    result: Optional[FetchResult],
    include_redirect: bool = True,
) -> Any:
    """Create or refresh one document and return its ID."""
    now = datetime.utcnow()
    info = classify_url(url)
    final_info = classify_url(final_url or url)
    job_info = classify_url(job.get("url") or url)
    base: Dict[str, Any] = {
        "url": url,
        "final_url": final_url or url,
        "netloc": final_info.netloc or info.netloc,
        "onion_host": final_info.onion_host or job_info.onion_host,
        "status": status,
        "seen_time": result.seen_time if result is not None else now,
        "last_crawled_at": now,
        "is_onion": True,
        "in_scope": bool(job.get("in_scope", True)),
        "parent": str(job["parent_document_id"]) if job.get("parent_document_id") else None,
        "crawl_status": crawl_status,
    }
    if result is not None:
        base["http"] = {
            key: result.headers.get(key) for key in ("content-type", "server", "content-length") if result.headers.get(key)
        }
        base["fetch_ms"] = result.fetch_ms
        base["size_bytes"] = result.size_bytes
        base["truncated"] = bool(result.truncated)
        if include_redirect and result.redirect_chain:
            base["redirect_chain"] = result.redirect_chain
            base["redirect_target"] = result.redirect_chain[-1].get("location")
            base["redirect_error"] = result.redirect_error
        if result.error:
            base["crawl_error"] = result.error

    payload = dict(base)
    payload.update(content)

    if existing:
        update = dict(payload)
        if not existing.get("first_discovered") and first_discovered:
            update["first_discovered"] = first_discovered
        if existing.get("seed_batch_id") is None:
            update["seed_batch_id"] = ctx.batch_id_str
        if existing.get("depth") is None:
            update["depth"] = int(job.get("depth") or 0)
        update["crawl_job_id"] = job["_id"]
        if not existing.get("labels") and ctx.batch_labels and ctx.policy.inherit_labels:
            update["labels"] = list(ctx.batch_labels)
        ctx.documents.update(existing["_id"], update)
        return existing["_id"]

    document = dict(payload)
    document["seed_batch_id"] = ctx.batch_id_str
    document["crawl_job_id"] = job["_id"]
    document["depth"] = int(job.get("depth") or 0)
    document["first_discovered"] = first_discovered
    document["labels"] = list(ctx.batch_labels) if ctx.policy.inherit_labels else []
    return ctx.documents.create(document)


def _edge(
    ctx: _SliceContext,
    job: Dict[str, Any],
    from_document_id: Any,
    *,
    to_url: str,
    to_host: str,
    anchor: str,
    kind: str,
    is_followed: bool,
    reason: str,
    to_document_id: Any = None,
    depth: Optional[int] = None,
) -> Dict[str, Any]:
    return {
        "batch_id": ctx.batch_id,
        "from_document_id": from_document_id,
        "from_url": job.get("url"),
        "from_host": job.get("onion_host"),
        "to_url": to_url,
        "to_host": to_host,
        "to_document_id": to_document_id,
        "anchor_text": (anchor or "")[:200],
        "kind": kind,
        "is_onion": bool(to_host),
        "is_followed": is_followed,
        "reason": reason,
        "depth": (int(job.get("depth") or 0) + 1) if depth is None else depth,
    }


def _enqueue_discoveries(
    ctx: _SliceContext,
    job: Dict[str, Any],
    document_id: Any,
    result: FetchResult,
    extracted: Optional[Dict[str, Any]],
) -> int:
    """Record edges for discovered targets and enqueue new crawl jobs."""
    if not extracted:
        return 0
    policy = ctx.policy
    parent_depth = int(job.get("depth") or 0)
    if policy.target_depth is not None and parent_depth >= policy.target_depth:
        return 0

    parent_info = classify_url(result.final_url)
    parent_host = parent_info.onion_host
    candidates: List[Tuple[str, str, str]] = []
    for link in extracted.get("links", [])[: policy.max_links_per_page]:
        if isinstance(link, dict) and link.get("url"):
            candidates.append((link["url"], "link", (link.get("anchor") or "")[:200]))
    for host in extracted.get("onion_hosts", []):
        if host and host != parent_host:
            candidates.append((f"http://{host}/", "mention", ""))
    candidates = candidates[: policy.max_links_per_page]

    targets: List[Tuple[Any, str, str]] = []
    seen_urls: Set[str] = set()
    for raw, kind, anchor in candidates:
        decision = evaluate_url(raw, policy)
        info = decision.info
        if info.kind == UrlKind.CLEARNET:
            ctx.count("clearnet_skipped")
            continue
        if not decision.allowed and decision.reason in ("invalid", "legacy_v2"):
            ctx.count("invalid_skipped")
            continue
        if info.kind == UrlKind.ONION and not policy.follow_cross_onion and info.onion_host != parent_host:
            ctx.edges.add_many(
                [_edge(ctx, job, document_id, to_url=info.url, to_host=info.onion_host, anchor=anchor, kind=kind, is_followed=False, reason="cross_host")]
            )
            continue
        if info.url in seen_urls or info.url == job.get("url"):
            continue
        if not decision.allowed:
            ctx.edges.add_many(
                [_edge(ctx, job, document_id, to_url=info.url, to_host=info.onion_host, anchor=anchor, kind=kind, is_followed=False, reason=decision.reason)]
            )
            continue
        if info.kind == UrlKind.ONION and info.onion_host in ctx.down_hosts:
            ctx.edges.add_many(
                [_edge(ctx, job, document_id, to_url=info.url, to_host=info.onion_host, anchor=anchor, kind=kind, is_followed=False, reason="host_down")]
            )
            continue
        seen_urls.add(info.url)
        targets.append((info, kind, anchor))

    if not targets:
        return 0

    urls = [info.url for info, _, _ in targets]
    hosts_needed = [info.onion_host for info, _, _ in targets if info.kind == UrlKind.ONION]
    existing_by_url: Dict[str, Dict[str, Any]] = {}
    known_hosts: Set[str] = set()
    try:
        for doc in ctx.documents.collection.find({"url": {"$in": urls}}, {"url": 1, "status": 1, "seen_time": 1, "last_crawled_at": 1}):
            existing_by_url[doc["url"]] = doc
        if hosts_needed:
            known_hosts = set(ctx.documents.collection.distinct("onion_host", {"onion_host": {"$in": list(set(hosts_needed))}}))
    except Exception as exc:
        logger.warning(f"Could not check indexed URLs: {exc}")

    new_jobs: List[Dict[str, Any]] = []
    edge_docs: List[Dict[str, Any]] = []
    followed_onion_hosts: Set[str] = set()
    now = datetime.utcnow()
    for info, kind, anchor in targets:
        edge_kwargs = dict(to_url=info.url, to_host=info.onion_host, anchor=anchor, kind=kind)
        existing_doc = existing_by_url.get(info.url)
        if existing_doc and _is_fresh(existing_doc, policy):
            ctx.count("links_indexed")
            edge_docs.append(_edge(ctx, job, document_id, to_document_id=existing_doc["_id"], is_followed=False, reason="already_indexed", **edge_kwargs))
            continue
        if not ctx.try_reserve_batch():
            ctx.had_budget_skips += 1
            ctx.count("batch_budget_skipped")
            edge_docs.append(_edge(ctx, job, document_id, is_followed=False, reason="batch_budget", **edge_kwargs))
            continue
        host = info.onion_host or info.netloc
        host_new_to_batch = host not in ctx.batch_hosts
        reserved, created = ctx.hosts.reserve(ctx.batch_id, host, policy.max_pages_per_host, new_host=host not in known_hosts)
        if not reserved:
            ctx.release_batch(1)
            ctx.count("host_budget_skipped")
            edge_docs.append(_edge(ctx, job, document_id, is_followed=False, reason="host_budget", **edge_kwargs))
            continue
        if created:
            ctx.batch_hosts.add(host)
            ctx.count("hosts_seen")
            if host not in known_hosts:
                ctx.count("hosts_new")
        elif host_new_to_batch:
            ctx.batch_hosts.add(host)
        if info.kind == UrlKind.ONION:
            followed_onion_hosts.add(info.onion_host)
        new_jobs.append(
            {
                "_id": ctx.jobs.new_job_id(ctx.batch_id, info.url),
                "batch_id": ctx.batch_id,
                "url": info.url,
                "onion_host": info.onion_host,
                "netloc": info.netloc,
                "depth": parent_depth + 1,
                "priority": 0 if host_new_to_batch else 1,
                "kind": kind,
                "parent_document_id": document_id,
                "parent_url": job.get("url"),
                "parent_host": parent_host,
                "anchor_text": anchor,
                "in_scope": info.netloc == parent_info.netloc,
                "status": JOB_QUEUED,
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
        edge_docs.append(_edge(ctx, job, document_id, is_followed=True, reason="", **edge_kwargs))

    inserted = ctx.jobs.insert_many(new_jobs)
    if inserted < len(new_jobs):
        ctx.release_batch(len(new_jobs) - inserted)
    ctx.count("enqueued", inserted)
    if inserted:
        ctx.publish("links.enqueued", count=inserted, from_url=job.get("url"))
    ctx.count("links_followed", len(new_jobs))
    ctx.count("onions_found", len(followed_onion_hosts))
    if edge_docs:
        ctx.edges.add_many(edge_docs)
    return len(targets)


def _enough_disk_for_screenshots(ctx: _SliceContext) -> bool:
    return ctx.screenshots_allowed()


def _maybe_screenshot(ctx: _SliceContext, job: Dict[str, Any], result: FetchResult, document_id: Any, has_capture: bool) -> None:
    policy = ctx.policy
    if policy.screenshot_policy == "off" or has_capture:
        return
    if not 200 <= result.status < 300 or result.html is None:
        return
    host = job.get("onion_host") or ""
    if policy.screenshot_policy == "one_per_host":
        with ctx.lock:
            if host in ctx.screenshotted_hosts:
                return
            ctx.screenshotted_hosts.add(host)
    if not _enough_disk_for_screenshots(ctx):
        logger.debug(f"Disk below screenshot threshold; skipping screenshot for {result.final_url}")
        return
    ctx.screenshots.submit(result.final_url, document_id)


def _maybe_render_page(ctx: _SliceContext, result: FetchResult, policy: CrawlPolicy) -> Optional[str]:
    """
    Render a JS-dependent page with Chromium (Splash fallback).

    Returns the engine that produced the HTML, or None when rendering failed
    and the static HTML should be kept.
    """
    try:
        rendered = render_page(
            result.final_url,
            settings=ctx.settings,
            timeout=policy.request_timeout,
            screenshot=False,
            pdf=False,
        )
    except RenderUnavailable as exc:
        logger.warning(f"JS render unavailable for {result.final_url}: {exc}")
        return None
    except Exception as exc:
        logger.warning(f"JS render failed for {result.final_url}: {exc}")
        return None
    if not rendered.html:
        return None
    result.html = rendered.html
    return rendered.engine


class _SliceRunner:
    """Claims, fetches and stores pages for one slice of a batch."""

    def __init__(self, ctx: _SliceContext, control: _ControlState, worker_id: str):
        self.ctx = ctx
        self.control = control
        self.worker_id = worker_id

    def claim(self) -> Optional[Dict[str, Any]]:
        ctx = self.ctx
        policy = ctx.policy
        now = time.monotonic()
        skip: Set[str] = set(ctx.down_hosts)
        with ctx.lock:
            for host, count in ctx.inflight_hosts.items():
                if count >= policy.concurrency_per_host:
                    skip.add(host)
            for host, ready in ctx.host_ready_at.items():
                if ready > now:
                    skip.add(host)
        return ctx.jobs.claim_next(ctx.batch_id, skip, worker_id=self.worker_id)

    def process(self, job: Dict[str, Any]) -> None:
        ctx = self.ctx
        policy = ctx.policy
        started = time.monotonic()
        job_id = job["_id"]
        url = job["url"]
        host = job.get("onion_host") or ""
        is_seed = job.get("kind") == "seed"
        outcome = "ok"
        with ctx.lock:
            ctx.inflight_hosts[host] += 1
        try:
            existing = ctx.storage.get_document_by_url(url)
            if existing and not is_seed and _is_fresh(existing, policy):
                if job.get("parent_document_id"):
                    ctx.edges.add_many(
                        [
                            {
                                "batch_id": ctx.batch_id,
                                "from_document_id": job["parent_document_id"],
                                "from_url": job.get("parent_url"),
                                "from_host": job.get("parent_host"),
                                "to_url": url,
                                "to_host": host,
                                "to_document_id": existing.get("_id"),
                                "anchor_text": (job.get("anchor_text") or "")[:200],
                                "kind": job.get("kind", "link"),
                                "is_onion": True,
                                "is_followed": False,
                                "reason": "already_indexed",
                                "depth": int(job.get("depth") or 0),
                            }
                        ]
                    )
                ctx.jobs.finish(
                    job_id,
                    JOB_SKIPPED,
                    reason="already_indexed",
                    document_id=existing.get("_id"),
                    http_status=existing.get("status"),
                    total_ms=int((time.monotonic() - started) * 1000),
                )
                ctx.count("pages_skipped")
                ctx.publish("page.skipped", url=url, reason="already_indexed", depth=int(job.get("depth") or 0))
                return

            result = fetch(
                url,
                redirect_hops=policy.max_redirect_hops,
                timeout=policy.request_timeout,
                attempts=policy.max_attempts,
                allow_redirect=redirect_guard(policy, url),
            )
            ctx.count("bytes_downloaded", result.size_bytes)

            if result.error:
                self._handle_failure(job, existing, result, started)
                return

            extracted = extract_page(result, policy)
            if not policy.record_clearnet and extracted and extracted.get("links"):
                extracted["links"] = [link for link in extracted["links"] if link.get("is_onion")]
            if (
                policy.js_render != "off"
                and extracted
                and extracted.get("html")
                and 200 <= result.status < 400
                and should_render_page(policy.js_render, extracted.get("html") or "", extracted.get("body") or "")
            ):
                render_engine = _maybe_render_page(ctx, result, policy)
                if render_engine:
                    extracted = extract_page(result, policy) or extracted
                    if not policy.record_clearnet and extracted.get("links"):
                        extracted["links"] = [link for link in extracted["links"] if link.get("is_onion")]
                    extracted["render_engine"] = render_engine
                    ctx.count("pages_rendered")
                    ctx.publish("page.rendered", url=url, engine=render_engine, depth=int(job.get("depth") or 0))
            content = _content_fields(extracted)
            now = datetime.utcnow()
            first_disc = _first_discovered(job, ctx.batch_id_str, now)

            # Onion redirects are stored under their canonical URL, so an
            # http -> https hop on the same onion stays one document.
            final_url = canonicalize_url(result.final_url) or result.final_url
            redirect_source_id = None
            if result.redirected:
                source_status = int(result.redirect_chain[0].get("status") or result.status)
                if result.redirect_error or final_url != url:
                    redirect_source_id = _upsert_document(
                        ctx,
                        job,
                        url=url,
                        final_url=result.final_url,
                        status=source_status,
                        content=dict(STUB_CONTENT_FIELDS),
                        existing=existing,
                        first_discovered=first_disc,
                        crawl_status="redirect_blocked" if result.redirect_error else "redirect",
                        result=result,
                    )
                    if result.redirect_error:
                        target = result.redirect_chain[-1].get("location") if result.redirect_chain else ""
                        target_info = classify_url(target)
                        ctx.edges.add_many(
                            [
                                _edge(
                                    ctx,
                                    job,
                                    redirect_source_id,
                                    to_url=target_info.url or target,
                                    to_host=target_info.onion_host,
                                    anchor="",
                                    kind="redirect",
                                    is_followed=False,
                                    reason=result.redirect_error,
                                    depth=int(job.get("depth") or 0),
                                )
                            ]
                        )
                        ctx.count("redirects_blocked")
                        ctx.count("pages_done")
                        ctx.jobs.finish(
                            job_id,
                            JOB_SUCCEEDED,
                            document_id=redirect_source_id,
                            http_status=result.status,
                            reason=result.redirect_error,
                            links_found=0,
                            fetch_ms=result.fetch_ms,
                            total_ms=int((time.monotonic() - started) * 1000),
                        )
                        ctx.hosts.record_result(ctx.batch_id, host, ok=True)
                        ctx.publish("page.done", url=url, status=result.status, depth=int(job.get("depth") or 0), reason=result.redirect_error)
                        return

            final_existing = existing if final_url == url else ctx.storage.get_document_by_url(final_url)
            if final_url == url:
                final_first_disc = first_disc
            else:
                final_first_disc = {
                    "type": "redirect",
                    "batch_id": ctx.batch_id_str,
                    "parent_document_id": str(redirect_source_id) if redirect_source_id else None,
                    "parent_url": url,
                    "anchor_text": job.get("anchor_text"),
                    "discovered_at": now,
                    "depth": int(job.get("depth") or 0),
                }
            if 200 <= result.status < 300:
                crawl_status = "redirected" if result.redirected else "ok"
            else:
                crawl_status = "http_error"
            document_id = _upsert_document(
                ctx,
                job,
                url=final_url,
                final_url=result.final_url,
                status=result.status,
                content=content,
                existing=final_existing,
                first_discovered=final_first_disc,
                crawl_status=crawl_status,
                result=result,
                include_redirect=(final_url == url),
            )
            if result.redirected:
                if redirect_source_id is not None:
                    final_info = classify_url(final_url)
                    ctx.edges.add_many(
                        [
                            _edge(
                                ctx,
                                job,
                                redirect_source_id,
                                to_url=final_info.url,
                                to_host=final_info.onion_host,
                                to_document_id=document_id,
                                anchor="",
                                kind="redirect",
                                is_followed=True,
                                reason="",
                                depth=int(job.get("depth") or 0),
                            )
                        ]
                    )
                ctx.count("redirects_followed")

            n_links = _enqueue_discoveries(ctx, job, document_id, result, extracted)
            has_capture = bool(final_existing and final_existing.get("capture_id"))
            _maybe_screenshot(ctx, job, result, document_id, has_capture)

            if 200 <= result.status < 300:
                ctx.count("pages_live")
            elif result.status != HTTP_SERVICE_UNAVAILABLE:
                ctx.count("pages_http_error")
            ctx.count("pages_done")
            ctx.count("links_found", n_links)
            ctx.hosts.record_result(ctx.batch_id, host, ok=True)
            ctx.jobs.finish(
                job_id,
                JOB_SUCCEEDED,
                document_id=document_id,
                redirect_document_id=redirect_source_id,
                http_status=result.status,
                links_found=n_links,
                fetch_ms=result.fetch_ms,
                total_ms=int((time.monotonic() - started) * 1000),
                reason=None,
                outcome=("redirected" if result.redirected else "ok"),
            )
            ctx.publish(
                "page.done",
                url=url,
                final_url=final_url,
                status=result.status,
                depth=int(job.get("depth") or 0),
                links=n_links,
                ms=result.fetch_ms,
                redirected=result.redirected,
            )
        except Exception as exc:
            logger.exception(f"Page job crashed for {url}: {exc}")
            ctx.count("pages_failed")
            try:
                existing_job = ctx.jobs.find_by_id(job_id) or {}
                ctx.jobs.finish(
                    job_id,
                    JOB_FAILED,
                    error=f"{type(exc).__name__}: {exc}"[:500],
                    dead_letter=True,
                    dead_letter_attempts=int(existing_job.get("dead_letter_attempts") or 0) + 1,
                    total_ms=int((time.monotonic() - started) * 1000),
                )
            except Exception:
                pass
        finally:
            with ctx.lock:
                ctx.inflight_hosts[host] -= 1
                if ctx.inflight_hosts[host] <= 0:
                    ctx.inflight_hosts.pop(host, None)
                delay = policy.per_host_delay_ms / 1000.0
                if delay > 0:
                    ctx.host_ready_at[host] = time.monotonic() + delay + random.uniform(0, delay * 0.5)

    def _handle_failure(self, job: Dict[str, Any], existing: Optional[Dict[str, Any]], result: FetchResult, started: float) -> None:
        ctx = self.ctx
        policy = ctx.policy
        job_id = job["_id"]
        url = job["url"]
        host = job.get("onion_host") or ""
        now = datetime.utcnow()
        stub = {} if existing else dict(STUB_CONTENT_FIELDS)
        document_id = _upsert_document(
            ctx,
            job,
            url=url,
            final_url=url,
            status=HTTP_SERVICE_UNAVAILABLE,
            content=stub,
            existing=existing,
            first_discovered=_first_discovered(job, ctx.batch_id_str, now),
            crawl_status="fetch_error",
            result=result,
        )
        ctx.jobs.finish(
            job_id,
            JOB_FAILED,
            error=(result.error or "fetch failed")[:500],
            http_status=HTTP_SERVICE_UNAVAILABLE,
            document_id=document_id,
            dead_letter=True,
            dead_letter_attempts=int(job.get("dead_letter_attempts") or 0) + 1,
            fetch_ms=result.fetch_ms,
            total_ms=int((time.monotonic() - started) * 1000),
        )
        ctx.count("pages_failed")
        ctx.publish("page.failed", url=url, error=(result.error or "")[:120], depth=int(job.get("depth") or 0))
        host_doc = ctx.hosts.record_result(ctx.batch_id, host, ok=False)
        failures = int((host_doc or {}).get("consecutive_failures") or 1)
        if failures >= policy.host_failure_attempts:
            declare = False
            with ctx.lock:
                if host not in ctx.down_hosts:
                    ctx.down_hosts.add(host)
                    declare = True
            if declare:
                ctx.hosts.mark_down(ctx.batch_id, host)
                skipped = ctx.jobs.skip_queued_for_host(ctx.batch_id, host, "host_down")
                ctx.count("hosts_down")
                ctx.count("pages_skipped", skipped)
                logger.info(f"Host {host} declared down after {failures} failures ({skipped} queued pages skipped)")
                ctx.publish("host.down", host=host, failures=failures, skipped=skipped)


def _run_loop(runner: _SliceRunner, control: _ControlState, settings: Settings, deadline: float) -> str:
    ctx = runner.ctx
    policy = ctx.policy
    executor = ThreadPoolExecutor(max_workers=policy.concurrency_total, thread_name_prefix="crawl")
    futures: Set[Future] = set()
    stop_reason = "slice_end"
    idle_since: Optional[float] = None
    try:
        while True:
            for future in [item for item in futures if item.done()]:
                futures.discard(future)
                exc = future.exception()
                if exc is not None:
                    logger.error(f"Page worker crashed: {exc}")

            reason = control.check(ctx.batches, settings)
            if reason:
                stop_reason = reason
                break
            if time.monotonic() >= deadline or ctx.pages_started >= BATCH_SLICE_MAX_PAGES:
                stop_reason = "slice_end"
                break

            claimed_any = False
            while len(futures) < policy.concurrency_total:
                job = runner.claim()
                if job is None:
                    break
                claimed_any = True
                ctx.pages_started += 1
                futures.add(executor.submit(runner.process, job))

            if not claimed_any and not futures:
                queued = ctx.jobs.count({"batch_id": ctx.batch_id, "status": JOB_QUEUED})
                if queued == 0:
                    stop_reason = "frontier_empty"
                    break
                idle_since = idle_since or time.monotonic()
                if time.monotonic() - idle_since > IDLE_LIMIT_SECONDS:
                    skipped = ctx.jobs.update_many(
                        ctx.batch_id,
                        {"status": JOB_QUEUED},
                        {"$set": {"status": JOB_SKIPPED, "reason": "stalled", "finished_at": datetime.utcnow()}},
                    )
                    ctx.count("pages_skipped", skipped)
                    logger.warning(f"Frontier stalled; skipped {skipped} queued jobs")
                    stop_reason = "frontier_empty"
                    break
                time.sleep(0.5)
                continue
            idle_since = None
            time.sleep(0.05)
    finally:
        for future in list(futures):
            try:
                future.result()
            except Exception as exc:
                logger.error(f"Page worker failed while draining: {exc}")
        executor.shutdown(wait=True)
    return stop_reason


def _finalize_slice(ctx: _SliceContext, control: _ControlState, stop_reason: str, settings: Settings, queue_factory: QueueFactory) -> None:
    batches = ctx.batches
    bid = ctx.batch_id
    jobs = ctx.jobs
    now = datetime.utcnow()

    if stop_reason == "pause":
        ctx.publish("batch.paused")
        batches.collection.update_one(
            {"_id": bid},
            {
                "$set": {
                    "status": "paused",
                    "control.pause": False,
                    "current_token": None,
                    "heartbeat_at": now,
                    "updated_at": now,
                }
            },
        )
        return
    if stop_reason == "status_changed":
        return
    if stop_reason == "cancel":
        cancelled = jobs.update_many(
            bid, {"status": JOB_QUEUED}, {"$set": {"status": JOB_CANCELLED, "reason": "cancelled", "finished_at": now}}
        )
        ctx.count("pages_skipped", cancelled)
        ctx.flush_stats(force=True)
        batches.collection.update_one(
            {"_id": bid},
            {"$set": {"status": "cancelled", "stop_reason": "cancelled", "finished_at": now, "current_token": None, "updated_at": now}},
        )
        _notify(batches, bid, "batch.cancelled", settings)
        return
    if stop_reason in ("time_budget", "disk"):
        skipped = jobs.update_many(
            bid, {"status": JOB_QUEUED}, {"$set": {"status": JOB_SKIPPED, "reason": stop_reason, "finished_at": now}}
        )
        ctx.count("pages_skipped", skipped)
        ctx.flush_stats(force=True)
        batches.collection.update_one(
            {"_id": bid},
            {
                "$set": {
                    "status": "budget_exhausted",
                    "stop_reason": stop_reason,
                    "finished_at": now,
                    "current_token": None,
                    "heartbeat_at": now,
                    "updated_at": now,
                }
            },
        )
        _notify(batches, bid, "batch.budget_exhausted", settings)
        return
    if stop_reason == "frontier_empty":
        if ctx.had_budget_skips:
            status, stop = "budget_exhausted", "pages_budget"
        else:
            status, stop = "completed", "frontier_empty"
        ctx.flush_stats(force=True)
        batches.collection.update_one(
            {"_id": bid},
            {"$set": {"status": status, "stop_reason": stop, "finished_at": now, "current_token": None, "updated_at": now}},
        )
        _notify(batches, bid, "batch.completed" if status == "completed" else "batch.budget_exhausted", settings)
        return

    # slice_end: keep running and queue the next slice
    ctx.flush_stats(force=True)
    enqueue_batch_slice(str(bid), queue_factory, settings)


def _notify(batches: SeedBatchRepository, batch_id: Any, event: str, settings: Settings) -> None:
    try:
        batch = batches.find_by_id(batch_id)
        if not batch:
            return
        batch = dict(batch)
        batch.setdefault("status", event.split(".")[-1])
        logger.info(f"Batch {batch_id} {event} ({batch.get('stop_reason') or 'done'})")
        notify_batch(batch, event, settings)
        if batch.get("source") == "watchlist":
            try:
                from application.services.watch_service import WatchService

                result = WatchService(batches.database, QueueFactory(settings), settings).evaluate_batch(batch_id)
                if result:
                    logger.info(f"Watchlist evaluation for batch {batch_id}: {result['checked']} checked, {result['events']} change(s)")
            except Exception as exc:
                logger.warning(f"Watchlist evaluation failed for batch {batch_id}: {exc}")
    except Exception as exc:
        logger.warning(f"Could not send {event} notification: {exc}")


def enqueue_batch_slice(
    batch_id: str,
    queue_factory: Optional[QueueFactory] = None,
    settings: Optional[Settings] = None,
) -> Optional[str]:
    """
    Give a batch a fresh slice token and enqueue its next slice job.

    A stale slice job (old token) that is still queued exits immediately when it
    starts, so re-enqueuing is always safe.

    Args:
        batch_id: Seed batch ID
        queue_factory: Queue factory (built from settings when omitted)
        settings: Application settings

    Returns:
        RQ job ID, or None when the batch is not queued/running
    """
    settings = settings or _current_settings()
    queue_factory = queue_factory or QueueFactory(settings)
    batches = SeedBatchRepository(get_database())
    oid = to_object_id(batch_id)
    if oid is None:
        return None
    token = uuid.uuid4().hex
    now = datetime.utcnow()
    batch = batches.collection.find_one_and_update(
        {"_id": oid, "status": {"$in": ["queued", "running"]}},
        {"$set": {"current_token": token, "updated_at": now, "heartbeat_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    if not batch:
        return None
    queue_name = QUEUE_BATCH_HIGH if (batch.get("priority") or "normal") == "high" else QUEUE_BATCH
    queue = queue_factory.get_queue(WorkerType.CRAWLER, queue_name)
    # One page can spend at most request_timeout * max_attempts on a single
    # hop; redirects only add time on successful (fast) hops. The RQ job
    # timeout must stay above slice + slowest in-flight page + screenshot drain.
    policy = CrawlPolicy.from_dict(batch.get("policy"))
    fetch_budget = policy.request_timeout * max(1, policy.max_attempts)
    job_timeout = settings.BATCH_SLICE_SECONDS + 180 + min(fetch_budget, 900)
    job = queue.enqueue_call(
        func=run_batch_slice,
        args=(str(oid), token),
        timeout=job_timeout,
        result_ttl=0,
        failure_ttl=86400,
        description=f"poopak batch {batch.get('label') or str(oid)}",
    )
    batches.collection.update_one({"_id": oid, "current_token": token}, {"$set": {"rq_job_id": job.id, "updated_at": now}})
    logger.info(f"Enqueued slice {job.id} for batch {oid}")
    return job.id


ENGINE_READY_KEY = "poopak:engine-ready"
ENGINE_READY_TTL = 300


def _ensure_engine_ready(settings: Settings) -> None:
    """
    Create indexes and recover stranded batches, at most once per few minutes.

    Runs inside the RQ job (the forked child), never in the worker's parent
    process: a MongoDB client opened before the fork must not be reused by the
    children.
    """
    try:
        if not redis_connection.set(ENGINE_READY_KEY, "1", nx=True, ex=ENGINE_READY_TTL):
            return
    except Exception:
        return  # Redis hiccup: skip for this slice, the db work below is idempotent anyway
    try:
        from application.services.job_service import prepare_crawl_engine

        prepare_crawl_engine(settings, get_database(), QueueFactory(settings))
    except Exception as exc:
        logger.warning(f"Crawl engine preparation failed inside slice: {exc}")


def run_batch_slice(batch_id: str, token: str) -> None:
    """
    RQ entry point: process one slice of a seed batch.

    Args:
        batch_id: Seed batch ID
        token: Slice token that must match the batch's current token
    """
    settings = _current_settings()
    _ensure_engine_ready(settings)
    database = get_database()
    batches = SeedBatchRepository(database)
    jobs = CrawlJobRepository(database)
    hosts = CrawlHostRepository(database)
    edges = EdgeRepository(database)
    events = BatchEvents(redis_connection)
    worker_id = getattr(settings, "CRAWL_WORKER_ID", "crawler-worker") or "crawler-worker"

    batch = batches.acquire_slice(batch_id, token, worker_id)
    if batch is None:
        logger.debug(f"Slice token for batch {batch_id} is stale; nothing to do")
        return

    batch_id = batch["_id"]
    policy = CrawlPolicy.from_dict(batch.get("policy"))
    errors = policy.validate()
    if errors:
        message = "Invalid crawl policy: " + "; ".join(errors)
        logger.error(f"Batch {batch_id} cannot run: {message}")
        batches.set_status(batch_id, "failed", error=message, finished=True)
        return

    started_at = batch.get("started_at")
    if not started_at:
        started_at = datetime.utcnow()
        batches.collection.update_one({"_id": batch_id, "started_at": None}, {"$set": {"started_at": started_at}})
    warehouse = DataStorage()
    ctx = _SliceContext(batch, policy, settings, worker_id, batches, jobs, hosts, edges, warehouse, events)
    control = _ControlState(batch_id, token, policy, started_at)
    log_handler = RedisLogHandler(events, ctx.batch_id_str)
    root_logger = logging.getLogger()
    log_handler_attached = False
    try:
        root_logger.addHandler(log_handler)
        log_handler_attached = True
        reset = jobs.reset_running(batch_id)
        if reset:
            logger.info(f"Returned {reset} orphaned running jobs to the queue")
        logger.info(
            f"Slice started for batch {ctx.batch_id_str} (policy: depth={'unlimited' if policy.target_depth is None else policy.target_depth}, "
            f"concurrency={policy.concurrency_total})"
        )
        ctx.publish("slice.started", worker_id=worker_id)
        runner = _SliceRunner(ctx, control, worker_id)
        deadline = time.monotonic() + settings.BATCH_SLICE_SECONDS
        stop_reason = _run_loop(runner, control, settings, deadline)
        logger.info(f"Slice stopping: {stop_reason}")
        ctx.screenshots.close()
        _finalize_slice(ctx, control, stop_reason, settings, QueueFactory(settings))
    except Exception as exc:
        logger.exception(f"Batch slice crashed for {ctx.batch_id_str}: {exc}")
        message = f"{type(exc).__name__}: {exc}"[:500]
        try:
            batches.push_error(ctx.batch_id, message)
            failures = int(batch.get("slice_failures") or 0) + 1
            if failures >= 3:
                batches.collection.update_one(
                    {"_id": batch_id},
                    {"$set": {"status": "failed", "error": message, "finished_at": datetime.utcnow(), "current_token": None, "updated_at": datetime.utcnow()}},
                )
                _notify(batches, batch_id, "batch.failed", settings)
            else:
                batches.collection.update_one(
                    {"_id": batch_id},
                    {"$set": {"slice_failures": failures, "heartbeat_at": None, "updated_at": datetime.utcnow()}},
                )
                ctx.flush_stats(force=True)
                enqueue_batch_slice(ctx.batch_id_str, QueueFactory(settings), settings)
        except Exception:
            logger.exception("Could not record slice failure")
    finally:
        try:
            ctx.screenshots.close(timeout=5)
            ctx.flush_stats(force=True)
        except Exception:
            pass
        try:
            shutdown_browser(timeout=5)
        except Exception:
            pass
        if log_handler_attached:
            root_logger.removeHandler(log_handler)
