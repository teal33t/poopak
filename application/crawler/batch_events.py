"""
Redis event stream and log tail for crawl batches.

The batch runner publishes progress events to a capped Redis stream per batch
and mirrors its log lines into a capped list. The watcher reads both through
the web app; MongoDB stays the source of truth for job and batch state, so a
Redis restart only loses the live tail, never crawl progress.
"""

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

MAX_EVENTS = 500
MAX_LOG_LINES = 200
TAIL_TTL_SECONDS = 86400  # idle tails expire after a day


def events_key(batch_id: str) -> str:
    """Redis key of a batch's event stream."""
    return f"poopak:batch:{batch_id}:events"


def log_key(batch_id: str) -> str:
    """Redis key of a batch's log tail list."""
    return f"poopak:batch:{batch_id}:log"


class BatchEvents:
    """Publishes and reads a batch's live event stream and log tail."""

    def __init__(self, redis_connection):
        """
        Args:
            redis_connection: Redis client (crawler database)
        """
        self.redis = redis_connection

    def publish(self, batch_id: str, event: Dict[str, Any]) -> None:
        """Append one event to the batch stream."""
        try:
            payload = json.dumps(event, default=str)
            pipe = self.redis.pipeline()
            pipe.xadd(events_key(batch_id), {"data": payload}, maxlen=MAX_EVENTS, approximate=True)
            pipe.expire(events_key(batch_id), TAIL_TTL_SECONDS)
            pipe.execute()
        except Exception as exc:
            logger.debug(f"Could not publish event for batch {batch_id}: {exc}")

    def append_log(self, batch_id: str, line: str) -> None:
        """Append one formatted log line to the batch log tail."""
        pipe = self.redis.pipeline()
        pipe.lpush(log_key(batch_id), line[:500])
        pipe.ltrim(log_key(batch_id), 0, MAX_LOG_LINES - 1)
        pipe.expire(log_key(batch_id), TAIL_TTL_SECONDS)
        pipe.execute()

    def read_log(self, batch_id: str, limit: int = 100) -> List[str]:
        """Newest-first log lines of a batch."""
        try:
            raw = self.redis.lrange(log_key(batch_id), 0, limit - 1)
        except Exception as exc:
            logger.debug(f"Could not read log for batch {batch_id}: {exc}")
            return []
        return [value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value) for value in raw]

    def read_events(
        self, batch_id: str, last_id: str = "0-0", count: int = 100, block_ms: int = 0
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """
        Read events after a stream ID.

        Args:
            batch_id: Seed batch ID
            last_id: Stream ID after which to read ("0-0" for the beginning)
            count: Maximum events to return
            block_ms: Time to wait for new events, in milliseconds

        Returns:
            Tuple of (next stream ID, decoded events)
        """
        try:
            response = self.redis.xread({events_key(batch_id): last_id}, count=count, block=block_ms or None)
        except Exception as exc:
            logger.debug(f"Could not read events for batch {batch_id}: {exc}")
            return last_id, []
        next_id = last_id
        events: List[Dict[str, Any]] = []
        for _stream, entries in response or []:
            for entry_id, fields in entries:
                next_id = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
                raw = fields.get("data") if isinstance(fields, dict) else None
                if raw is None and isinstance(fields, dict) and b"data" in fields:
                    raw = fields[b"data"]
                if raw is None:
                    continue
                try:
                    events.append(json.loads(raw))
                except (TypeError, ValueError):
                    continue
        return next_id, events


class RedisLogHandler(logging.Handler):
    """Logging handler that mirrors crawl log lines into a batch's Redis tail."""

    # Library chatter (Elasticsearch request lines, HTTP pool debug) would crowd
    # the 200-line tail; keep the crawler's own logs and RQ worker lines.
    SKIPPED_LOGGERS = ("elastic_transport", "urllib3", "pymongo", "asyncio")

    def __init__(self, events: BatchEvents, batch_id: str, level: int = logging.INFO):
        super().__init__(level)
        self.events = events
        self.batch_id = batch_id
        # logging.Formatter uses %-mapping with an asctime field, not strftime directives.
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(self.SKIPPED_LOGGERS):
            return
        try:
            self.events.append_log(self.batch_id, self.format(record))
        except Exception:
            # Logging must never break crawling.
            pass
