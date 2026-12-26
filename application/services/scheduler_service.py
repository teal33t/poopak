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


_CRON_BOUNDS = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]


def _cron_field(text: str, low: int, high: int) -> Optional[set]:
    """Expand one cron field (``*``, lists, ranges, steps) into values, or None."""
    values = set()
    for part in text.split(","):
        if not part:
            return None
        pieces = part.split("/")
        if len(pieces) > 2:
            return None
        base = pieces[0]
        step = 1
        if len(pieces) == 2:
            try:
                step = int(pieces[1])
            except ValueError:
                return None
            if step <= 0:
                return None
        if base == "*":
            start, end = low, high
        elif "-" in base:
            a, b = base.split("-", 1)
            try:
                start, end = int(a), int(b)
            except ValueError:
                return None
            if len(pieces) == 2:
                return None  # range with step is not supported
        else:
            try:
                start = int(base)
            except ValueError:
                return None
            end = high if len(pieces) == 2 else start
        if start < low or end > high or start > end:
            return None
        values.update(range(start, end + 1, step))
    return values


def parse_cron(expression: str) -> Optional[Dict[str, Any]]:
    """
    Parse a 5-field cron expression (minute hour day-of-month month weekday).

    Weekday 0 = Sunday (7 is accepted as Sunday too). No names, no @macros.

    Returns:
        Dict with the five value sets and wildcard flags, or None when invalid
    """
    fields = (expression or "").split()
    if len(fields) != 5:
        return None
    sets = []
    for text, (low, high) in zip(fields, _CRON_BOUNDS):
        values = _cron_field(text, low, high)
        if values is None:
            return None
        sets.append(values)
    minute, hour, dom, month, dow = sets
    if 7 in dow:
        dow.discard(7)
        dow.add(0)
    return {
        "minute": minute,
        "hour": hour,
        "dom": dom,
        "month": month,
        "dow": dow,
        "dom_star": fields[2] == "*",
        "dow_star": fields[4] == "*",
    }


def cron_next_after(expression: str, now: datetime, limit_days: int = 730) -> Optional[datetime]:
    """First minute strictly after ``now`` matching the cron expression."""
    parsed = parse_cron(expression)
    if parsed is None:
        return None
    day = now.replace(second=0, microsecond=0)
    deadline = day + timedelta(days=limit_days)
    while day <= deadline:
        if day.month not in parsed["month"]:
            day = (day.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
            continue
        cron_dow = (day.weekday() + 1) % 7  # Python Monday=0 -> cron Sunday=0
        dom_match = day.day in parsed["dom"]
        dow_match = cron_dow in parsed["dow"]
        if parsed["dom_star"] and parsed["dow_star"]:
            day_ok = True
        elif parsed["dom_star"]:
            day_ok = dow_match
        elif parsed["dow_star"]:
            day_ok = dom_match
        else:
            day_ok = dom_match or dow_match
        if day_ok:
            for hour in sorted(parsed["hour"]):
                for minute in sorted(parsed["minute"]):
                    candidate = day.replace(hour=hour, minute=minute)
                    if candidate > now:
                        return candidate
        day = (day + timedelta(days=1)).replace(hour=0, minute=0)
    return None


def next_schedule_run(schedule: Dict[str, Any], now: datetime) -> datetime:
    """Next run from the schedule's cron expression, else from its interval."""
    expression = (schedule.get("cron_expression") or "").strip()
    if expression:
        computed = cron_next_after(expression, now)
        if computed is not None:
            return computed
        logger.warning(f"Schedule {schedule.get('name')} has an invalid cron expression; falling back to interval")
    return next_run_time(now, schedule.get("interval_minutes") or 1440)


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
                self.schedules.update(schedule["_id"], {"last_trigger": "timer", "last_run_at": now, "last_status": "failed", "next_run_at": next_schedule_run(schedule, now)})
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
        next_at = next_schedule_run(schedule, now)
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
