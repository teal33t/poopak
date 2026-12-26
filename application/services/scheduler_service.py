"""
Scheduler service.

One tick (every ``SCHEDULER_TICK_SECONDS``) does three things:

1. recovers batches whose slice died (``JobService.reconcile_stale``)
2. runs due recurring seed schedules
3. runs due watchlists

Both kinds of run create an ordinary seed batch; batches carry ``schedule_id``
or ``watchlist_id`` so their history stays linked.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple

from application.config import Settings
from application.crawler.url_policy import CrawlPolicy
from application.infrastructure.queue import QueueFactory
from application.repositories.seed_batch_repository import (
    ACTIVE_BATCH_STATUSES,
    SeedBatchRepository,
    to_object_id,
)
from application.repositories.schedule_repository import ScheduleRepository
from application.services.job_service import JobService
from application.services.seed_service import SeedService
from application.utils.exceptions import ValidationError

logger = logging.getLogger(__name__)


def next_run_time(now: datetime, interval_minutes: int) -> datetime:
    """Compute the next run time for an interval in minutes (minimum 1)."""
    return now + timedelta(minutes=max(1, int(interval_minutes or 1)))


class SchedulerService:
    """Drives recurring seed schedules and watchlists plus stale-batch recovery."""

    def __init__(self, database, queue_factory: QueueFactory, settings: Settings):
        self.database = database
        self.queue_factory = queue_factory
        self.settings = settings
        self.schedules = ScheduleRepository(database)
        self.batches = SeedBatchRepository(database)
        self.job_service = JobService(database, queue_factory, settings)
        self._watch_service = None

    @property
    def watch_service(self):
        if self._watch_service is None:
            from application.services.watch_service import WatchService

            self._watch_service = WatchService(self.database, self.queue_factory, self.settings)
        return self._watch_service

    def tick(self) -> Dict[str, int]:
        """Run everything that is due right now and return counters."""
        now = datetime.utcnow()
        summary = {
            "reconciled": 0,
            "schedules_run": 0,
            "schedules_skipped": 0,
            "watchlists_run": 0,
            "watchlists_skipped": 0,
        }
        try:
            summary["reconciled"] = self.job_service.reconcile_stale()
        except Exception as exc:
            logger.warning(f"Scheduler reconcile failed: {exc}")
        for schedule in self.schedules.find_due(now):
            try:
                ok, _ = self.run_schedule(schedule, trigger="timer")
                summary["schedules_run" if ok else "schedules_skipped"] += 1
            except Exception as exc:
                logger.exception(f"Schedule {schedule.get('name')} run failed: {exc}")
                interval = max(1, int(schedule.get("interval_minutes") or 1440))
                self.schedules.update(schedule["_id"], {"last_trigger": "timer", "last_run_at": now, "last_status": "failed", "next_run_at": next_run_time(now, interval)})
                summary["schedules_skipped"] += 1
        try:
            ran, skipped = self.watch_service.run_due(now)
            summary["watchlists_run"] += ran
            summary["watchlists_skipped"] += skipped
        except Exception as exc:
            logger.warning(f"Watchlist scheduling failed: {exc}")
        return summary

    def run_schedule(self, schedule: Dict[str, Any], trigger: str = "manual") -> Tuple[bool, str]:
        """
        Create a seed batch from a schedule.

        Args:
            schedule: Schedule document
            trigger: "timer" or "manual"

        Returns:
            Tuple of (created batch id or skip message, message)
        """
        oid = schedule["_id"]
        now = datetime.utcnow()
        interval = max(1, int(schedule.get("interval_minutes") or 1440))
        next_at = next_run_time(now, interval)
        active = self.batches.count({"schedule_id": oid, "status": {"$in": list(ACTIVE_BATCH_STATUSES)}})
        if active:
            self.schedules.update(
                oid,
                {"last_trigger": trigger, "last_status": "skipped_active", "next_run_at": next_at, "updated_at": now},
            )
            logger.info(f"Schedule {schedule.get('name')} skipped ({trigger}): previous batch is still active")
            return False, "Previous batch is still active; skipped this run"
        policy = CrawlPolicy.from_dict(schedule.get("policy"))
        errors = policy.validate()
        if errors:
            raise ValidationError("Invalid schedule policy: " + "; ".join(errors))
        batch_id = SeedService(self.database, self.queue_factory, self.settings).commit(
            schedule.get("seeds_text") or "",
            label=f"Schedule: {schedule.get('name') or 'seed batch'}",
            labels=schedule.get("labels") or [],
            policy=policy,
            preset=schedule.get("preset") or "custom",
            source="schedule",
            submitted_by="scheduler",
            priority=schedule.get("priority") or "normal",
        )
        batch_oid = to_object_id(batch_id)
        if batch_oid is not None:
            self.batches.collection.update_one(
                {"_id": batch_oid},
                {"$set": {"schedule_id": oid, "schedule_trigger": trigger}},
            )
        self.schedules.update(
            oid,
            {
                "last_trigger": trigger,
                "last_run_at": now,
                "last_batch_id": batch_oid,
                "last_status": "queued",
                "next_run_at": next_at,
                "updated_at": now,
            },
        )
        logger.info(f"Schedule {schedule.get('name')} created batch {batch_id} ({trigger})")
        return True, batch_id

    def recent_batches_for_schedule(self, schedule_id: Any, limit: int = 10) -> list:
        oid = to_object_id(schedule_id)
        if oid is None:
            return []
        return self.batches.find_all(
            filter={"schedule_id": oid}, limit=limit, sort_by="created_at", sort_order=-1
        )
