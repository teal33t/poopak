"""
Watchlist service: periodic re-crawls with change detection.

A watchlist is a named set of onion URLs monitored on an interval. Each run is
an ordinary seed batch (``source="watchlist"``, depth 0 — no link following,
no screenshots). When that batch finishes, ``evaluate_batch`` compares the
fresh snapshots against the last stored state per target and records change
events (``appeared``, ``disappeared``, ``changed``) plus alerts.
"""

import logging
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from application.config import Settings
from application.crawler.url_policy import CrawlPolicy, classify_url
from application.infrastructure.queue import QueueFactory
from application.repositories.crawl_job_repository import CrawlJobRepository
from application.repositories.seed_batch_repository import ACTIVE_BATCH_STATUSES, SeedBatchRepository, to_object_id
from application.repositories.watch_repository import WatchRepository
from application.services.alert_service import notify_watchlist
from application.services.seed_service import SeedService, canonical_seed_targets, normalize_labels
from application.utils.exceptions import ValidationError

logger = logging.getLogger(__name__)

WATCH_MAX_TARGETS = 2000
WATCH_INTERVAL_MAX_MINUTES = 525600

# Watchlist targets get their own batch policy: seed pages only, no screenshots,
# no skipping of recently-crawled documents (that is the whole point).
WATCH_POLICY_OVERRIDES = {
    "target_depth": 0,
    "screenshot_policy": "off",
    "recrawl_after_days": 0,
    "max_duration_hours": 6,
}


def is_alive(status: Any) -> bool:
    """Whether an HTTP status counts as alive (2xx)."""
    try:
        return 200 <= int(status or 0) < 300
    except (TypeError, ValueError):
        return False


def build_watch_policy(targets: List[Any]) -> CrawlPolicy:
    """
    Build the crawl policy for a watchlist run.

    Args:
        targets: UrlInfo list of the watchlist targets

    Returns:
        CrawlPolicy with budgets sized to the target list
    """
    per_host = Counter(info.onion_host for info in targets)
    most_on_host = max(per_host.values()) if per_host else 1
    values = dict(WATCH_POLICY_OVERRIDES)
    values.update(
        {
            "max_pages_per_host": min(5000, max(10, most_on_host)),
            "max_pages_per_batch": max(1, len(targets)),
        }
    )
    return CrawlPolicy.from_dict(values)


def classify_change(old: Optional[Dict[str, Any]], new: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Compare a stored watch state with a fresh crawl snapshot.

    Args:
        old: Previous state (None means first observation — the caller records a
            silent baseline instead)
        new: Fresh snapshot with status/title/content_hash/body_len/links_count

    Returns:
        Event dictionary (kind, title_changed, content_changed, detail) or None
    """
    if old is None:
        return None
    old_alive = is_alive(old.get("status"))
    new_alive = is_alive(new.get("status"))
    if new_alive and not old_alive:
        return {"kind": "appeared", "title_changed": False, "content_changed": False, "detail": f"Service is reachable (HTTP {new.get('status')})"}
    if old_alive and not new_alive:
        return {"kind": "disappeared", "title_changed": False, "content_changed": False, "detail": f"Service is unreachable (HTTP {new.get('status')})"}
    if not (old_alive and new_alive):
        return None
    old_hash = old.get("content_hash") or ""
    new_hash = new.get("content_hash") or ""
    old_title = old.get("title") or ""
    new_title = new.get("title") or ""
    content_changed = bool(new_hash and old_hash and old_hash != new_hash)
    title_changed = new_title != old_title
    if not content_changed and not title_changed:
        return None
    parts: List[str] = []
    if title_changed:
        parts.append(f"title: “{old_title[:60] or '—'}” → “{new_title[:60] or '—'}”")
    if content_changed:
        delta = int(new.get("body_len") or 0) - int(old.get("body_len") or 0)
        parts.append(f"content {old_hash} → {new_hash} ({delta:+d} chars)")
    old_links = int(old.get("links_count") or 0)
    new_links = int(new.get("links_count") or 0)
    if new_links != old_links:
        parts.append(f"links {old_links} → {new_links}")
    return {"kind": "changed", "title_changed": title_changed, "content_changed": content_changed, "detail": "; ".join(parts)[:300]}


class WatchService:
    """Creates watchlists, runs their batches and evaluates changes."""

    def __init__(self, database, queue_factory: QueueFactory, settings: Settings):
        self.database = database
        self.queue_factory = queue_factory
        self.settings = settings
        self.repo = WatchRepository(database)
        self.batches = SeedBatchRepository(database)
        self.jobs = CrawlJobRepository(database)
        self.documents = database["documents"]

    # ---- CRUD -----------------------------------------------------------

    def list_watchlists(self) -> List[Dict[str, Any]]:
        watchlists = self.repo.find_all(limit=100)
        result = []
        for watchlist in watchlists:
            item = dict(watchlist)
            item["state_count"] = self.repo.state_count(watchlist["_id"])
            item["event_count"] = self.repo.event_count(watchlist["_id"], kinds=["appeared", "disappeared", "changed"])
            item["last_event"] = self.repo.latest_event_by_kind(watchlist["_id"])
            result.append(item)
        return result

    def get(self, watchlist_id: Any) -> Optional[Dict[str, Any]]:
        watchlist = self.repo.find_by_id(watchlist_id)
        if watchlist is None:
            return None
        return {
            "watchlist": watchlist,
            "states": self.repo.list_states(watchlist["_id"], limit=500),
            "events": self.repo.recent_events(watchlist["_id"], limit=50),
            "event_count": self.repo.event_count(watchlist["_id"], kinds=["appeared", "disappeared", "changed"]),
        }

    def recent_events(self, limit: int = 20) -> List[Dict[str, Any]]:
        return self.repo.recent_events_all(limit)

    def create(self, name: str, labels: Any, targets_text: str, interval_minutes: int, enabled: bool = True, created_by: str = "admin") -> str:
        """Create a watchlist from raw target text."""
        targets = canonical_seed_targets(targets_text)
        if not targets:
            raise ValidationError("Add at least one valid v3 onion URL to watch")
        if len(targets) > WATCH_MAX_TARGETS:
            raise ValidationError(f"A watchlist holds at most {WATCH_MAX_TARGETS} targets")
        interval = int(interval_minutes)
        if not 1 <= interval <= WATCH_INTERVAL_MAX_MINUTES:
            raise ValidationError(f"Interval must be between 1 and {WATCH_INTERVAL_MAX_MINUTES} minutes")
        policy = build_watch_policy(targets)
        now = datetime.utcnow()
        return self.repo.create(
            {
                "name": (name or "").strip()[:160] or "Watchlist",
                "labels": normalize_labels(labels),
                "targets": [info.url for info in targets],
                "target_count": len(targets),
                "interval_minutes": interval,
                "enabled": bool(enabled),
                "next_run_at": now + timedelta(minutes=interval),
                "last_run_at": None,
                "last_batch_id": None,
                "last_trigger": None,
                "last_status": None,
                "last_eval_at": None,
                "last_events": None,
                "last_checked": None,
                "policy": policy.to_dict(),
                "created_by": created_by,
            }
        )

    def update(self, watchlist_id: Any, name: str, labels: Any, targets_text: str, interval_minutes: int) -> None:
        """Replace a watchlist's definition (keeps stored state for unchanged URLs)."""
        watchlist = self.repo.find_by_id(watchlist_id)
        if watchlist is None:
            raise ValidationError("Watchlist not found")
        targets = canonical_seed_targets(targets_text)
        if not targets:
            raise ValidationError("Add at least one valid v3 onion URL to watch")
        if len(targets) > WATCH_MAX_TARGETS:
            raise ValidationError(f"A watchlist holds at most {WATCH_MAX_TARGETS} targets")
        interval = int(interval_minutes)
        if not 1 <= interval <= WATCH_INTERVAL_MAX_MINUTES:
            raise ValidationError(f"Interval must be between 1 and {WATCH_INTERVAL_MAX_MINUTES} minutes")
        policy = build_watch_policy(targets)
        now = datetime.utcnow()
        self.repo.update(
            watchlist["_id"],
            {
                "name": (name or "").strip()[:160] or watchlist.get("name") or "Watchlist",
                "labels": normalize_labels(labels),
                "targets": [info.url for info in targets],
                "target_count": len(targets),
                "interval_minutes": interval,
                "policy": policy.to_dict(),
                "next_run_at": now + timedelta(minutes=interval),
            },
        )
        # Drop state for targets that are no longer watched.
        current = [info.url for info in targets]
        self.repo.state.delete_many({"watchlist_id": watchlist["_id"], "url": {"$nin": current}})

    def delete(self, watchlist_id: Any) -> bool:
        watchlist = self.repo.find_by_id(watchlist_id)
        if watchlist is None:
            return False
        self.repo.delete(watchlist_id)
        self.repo.delete_watchlist_data(watchlist_id)
        return True

    def set_enabled(self, watchlist_id: Any, enabled: bool) -> bool:
        watchlist = self.repo.find_by_id(watchlist_id)
        if watchlist is None:
            return False
        interval = max(1, int(watchlist.get("interval_minutes") or 1440))
        fields: Dict[str, Any] = {"enabled": bool(enabled)}
        if enabled:
            fields["next_run_at"] = datetime.utcnow() + timedelta(minutes=interval)
        self.repo.update(watchlist["_id"], fields)
        return True

    # ---- execution ------------------------------------------------------

    def run_now(self, watchlist_id: Any) -> Tuple[bool, str]:
        watchlist = self.repo.find_by_id(watchlist_id)
        if watchlist is None:
            return False, "Watchlist not found"
        return self.run_watchlist(watchlist, trigger="manual")

    def run_watchlist(self, watchlist: Dict[str, Any], trigger: str = "timer") -> Tuple[bool, str]:
        """Create a seed batch that re-fetches every watchlist target."""
        oid = watchlist["_id"]
        now = datetime.utcnow()
        interval = max(1, int(watchlist.get("interval_minutes") or 1440))
        next_at = now + timedelta(minutes=interval)
        active = self.batches.count({"watchlist_id": oid, "status": {"$in": list(ACTIVE_BATCH_STATUSES)}})
        if active:
            self.repo.update(watchlist["_id"], {"last_trigger": trigger, "last_status": "skipped_active", "next_run_at": next_at})
            logger.info(f"Watchlist {watchlist.get('name')} skipped ({trigger}): previous batch is still active")
            return False, "Another run of this watchlist is still active"
        policy = CrawlPolicy.from_dict(watchlist.get("policy") or build_watch_policy(canonical_seed_targets("\n".join(watchlist.get("targets") or []))).to_dict())
        errors = policy.validate()
        if errors:
            raise ValidationError("Invalid watchlist policy: " + "; ".join(errors))
        batch_id = SeedService(self.database, self.queue_factory, self.settings).commit(
            "\n".join(watchlist.get("targets") or []),
            label=f"Watchlist: {watchlist.get('name') or 'watchlist'}",
            labels=watchlist.get("labels") or [],
            policy=policy,
            preset="watchlist",
            source="watchlist",
            submitted_by="watchlist",
            priority="normal",
        )
        batch_oid = to_object_id(batch_id)
        if batch_oid is not None:
            self.batches.collection.update_one(
                {"_id": batch_oid},
                {"$set": {"watchlist_id": oid, "watch_trigger": trigger}},
            )
        self.repo.update(
            oid,
            {
                "last_trigger": trigger,
                "last_run_at": now,
                "last_batch_id": batch_oid,
                "last_status": "queued",
                "next_run_at": next_at,
            },
        )
        logger.info(f"Watchlist {watchlist.get('name')} created batch {batch_id} ({trigger})")
        return True, batch_id

    def run_due(self, now: Optional[datetime] = None) -> Tuple[int, int]:
        """Run watchlists whose next run time has passed."""
        now = now or datetime.utcnow()
        ran = skipped = 0
        for watchlist in self.repo.find_due_watchlists(now):
            try:
                ok, _ = self.run_watchlist(watchlist, trigger="timer")
                if ok:
                    ran += 1
                else:
                    skipped += 1
            except Exception as exc:
                logger.exception(f"Watchlist {watchlist.get('name')} run failed: {exc}")
                interval = max(1, int(watchlist.get("interval_minutes") or 1440))
                self.repo.update(
                    watchlist["_id"],
                    {"last_trigger": "timer", "last_run_at": now, "last_status": "failed", "next_run_at": now + timedelta(minutes=interval)},
                )
                skipped += 1
        return ran, skipped

    # ---- change detection ----------------------------------------------

    def _snapshot(self, url: str) -> Dict[str, Any]:
        info = classify_url(url)
        doc = self.documents.find_one(
            {"url": url}, {"status": 1, "title": 1, "content_hash": 1, "body": 1, "links": 1}
        )
        if not doc:
            return {"status": 0, "title": "", "content_hash": "", "body_len": 0, "links_count": 0, "onion_host": info.onion_host}
        return {
            "status": int(doc.get("status") or 0),
            "title": doc.get("title") or "",
            "content_hash": doc.get("content_hash") or "",
            "body_len": len(doc.get("body") or ""),
            "links_count": len(doc.get("links") or []),
        }

    def evaluate_batch(self, batch_id: Any) -> Optional[Dict[str, Any]]:
        """
        Compare a finished watchlist batch against stored state.

        Idempotent: the batch is marked ``watch_evaluated`` atomically so a
        retried notification cannot double-report changes.

        Returns:
            Summary dict, or None when the batch is not an unevaluated watchlist run
        """
        batch = self.batches.find_by_id(batch_id)
        if batch is None or batch.get("source") != "watchlist" or not batch.get("watchlist_id"):
            return None
        claimed = self.batches.collection.find_one_and_update(
            {"_id": batch["_id"], "watch_evaluated": {"$ne": True}},
            {"$set": {"watch_evaluated": True}},
        )
        if claimed is None:
            return None
        watchlist = self.repo.find_by_id(batch["watchlist_id"])
        if watchlist is None:
            return None
        urls = self.jobs.seed_urls(batch["_id"])
        now = datetime.utcnow()
        events: List[Dict[str, Any]] = []
        checked = 0
        for url in urls:
            info = classify_url(url)
            new_state = self._snapshot(url)
            old = self.repo.get_state(watchlist["_id"], url)
            if old is None:
                self.repo.save_state(
                    watchlist["_id"],
                    url,
                    info.onion_host,
                    new_state,
                    batch["_id"],
                    last_event_kind="baseline",
                    last_event_at=now,
                    checked_at=now,
                )
                checked += 1
                continue
            change = classify_change(old, new_state)
            if change:
                event = {
                    "watchlist_id": watchlist["_id"],
                    "batch_id": batch["_id"],
                    "url": url,
                    "onion_host": info.onion_host,
                    "kind": change["kind"],
                    "title_changed": change["title_changed"],
                    "content_changed": change["content_changed"],
                    "detail": change["detail"],
                    "old": {key: old.get(key) for key in ("status", "title", "content_hash", "body_len", "links_count")},
                    "new": {key: new_state.get(key) for key in ("status", "title", "content_hash", "body_len", "links_count")},
                    "detected_at": now,
                }
                events.append(event)
                self.repo.save_state(
                    watchlist["_id"], url, info.onion_host, new_state, batch["_id"], last_event_kind=change["kind"], last_event_at=now, checked_at=now
                )
            else:
                self.repo.save_state(
                    watchlist["_id"],
                    url,
                    info.onion_host,
                    new_state,
                    batch["_id"],
                    last_event_kind=old.get("last_event_kind"),
                    last_event_at=old.get("last_event_at"),
                    checked_at=now,
                )
            checked += 1
        if events:
            self.repo.add_events(events)
        self.repo.update(
            watchlist["_id"],
            {
                "last_eval_at": now,
                "last_events": len(events),
                "last_checked": checked,
                "updated_at": now,
            },
        )
        if events:
            try:
                notify_watchlist(dict(watchlist), events, self.settings)
            except Exception as exc:
                logger.warning(f"Watchlist alert failed: {exc}")
        logger.info(f"Watchlist evaluation for batch {batch['_id']}: {checked} checked, {len(events)} change(s)")
        return {"checked": checked, "events": len(events), "batch_id": str(batch["_id"])}
