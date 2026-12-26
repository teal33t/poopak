"""
Shared service context for the MCP server (HTTP and stdio).

Services are built lazily and cached per context. Nothing here imports the
Flask web package, so the stdio entrypoint (`manage.py mcp_stdio`) stays
lightweight and avoids creating a Flask app.
"""

from typing import Any, Optional

from application.config import Settings
from application.infrastructure.database import get_database
from application.infrastructure.queue import QueueFactory, WorkerType


class McpContext:
    """Lazy container of the repositories and services MCP tools need."""

    def __init__(self, settings: Settings, database=None, queue_factory: Optional[QueueFactory] = None):
        self.settings = settings
        self.database = database if database is not None else get_database()
        self.queue_factory = queue_factory if queue_factory is not None else QueueFactory(settings)
        self._cache: dict = {}

    def _get(self, key: str, factory):
        if key not in self._cache:
            self._cache[key] = factory()
        return self._cache[key]

    @property
    def storage(self):
        from application.crawler.data_storage import DataStorage

        return self._get("storage", DataStorage)

    @property
    def repository(self):
        return self.storage.repository

    @property
    def es(self):
        return self.repository.elasticsearch_service

    @property
    def seed_service(self):
        from application.services.seed_service import SeedService

        return self._get("seed_service", lambda: SeedService(self.database, self.queue_factory, self.settings))

    @property
    def job_service(self):
        from application.services.job_service import JobService

        return self._get("job_service", lambda: JobService(self.database, self.queue_factory, self.settings))

    @property
    def watch_service(self):
        from application.services.watch_service import WatchService

        return self._get("watch_service", lambda: WatchService(self.database, self.queue_factory, self.settings))

    @property
    def enrichment(self):
        from application.services.enrichment_service import EnrichmentService

        return self._get("enrichment", lambda: EnrichmentService(self.database))

    @property
    def detection_service(self):
        from application.services.detection_service import DetectionService

        return self._get("detection_service", lambda: DetectionService(self.repository, self.queue_factory, self.settings))

    @property
    def batches(self):
        from application.repositories.seed_batch_repository import SeedBatchRepository

        return self._get("batches", lambda: SeedBatchRepository(self.database))

    @property
    def jobs(self):
        from application.repositories.crawl_job_repository import CrawlJobRepository

        return self._get("jobs", lambda: CrawlJobRepository(self.database))

    @property
    def edges(self):
        from application.repositories.edge_repository import EdgeRepository

        return self._get("edges", lambda: EdgeRepository(self.database))

    @property
    def events(self):
        from application.crawler.batch_events import BatchEvents

        return self._get("events", lambda: BatchEvents(self.queue_factory.get_connection(WorkerType.CRAWLER)))
