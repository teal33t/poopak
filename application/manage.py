"""
Worker management CLI commands.

This module provides Click commands for starting RQ workers for different
worker types (panel, app, detector, crawler). All worker logic is delegated
to the WorkerService to eliminate code duplication.
"""

from typing import Optional

import logging

import click

from application.config import settings
from application.config.constants import QUEUE_HIGH_PRIORITY
from application.infrastructure.queue import WorkerType
from application.services.worker_service import WorkerService

# Initialize worker service with application settings
worker_service = WorkerService(settings)


def _initialize_search_service():
    """
    Initialize SearchService with all required dependencies.
    
    Returns:
        Configured SearchService instance
        
    Raises:
        RuntimeError: If Elasticsearch is not available
    """
    from application.infrastructure.database import DatabaseConnection
    from application.repositories.document_repository import DocumentRepository
    from application.services.elasticsearch_service import ElasticsearchService
    from application.web.services.search_service import SearchService
    
    # Initialize database connection
    db_connection = DatabaseConnection(settings)
    database = db_connection.get_database()
    
    # Initialize Elasticsearch service if enabled
    elasticsearch_service = None
    if settings.ELASTICSEARCH_ENABLED:
        try:
            # Parse hosts from comma-separated string to list
            es_hosts = [host.strip() for host in settings.ELASTICSEARCH_HOSTS.split(',')]
            
            elasticsearch_service = ElasticsearchService(
                hosts=es_hosts,
                index_name=settings.ELASTICSEARCH_INDEX,
                timeout=settings.ELASTICSEARCH_TIMEOUT
            )
            
            if not elasticsearch_service.is_available():
                raise RuntimeError("Elasticsearch service is not available")
                
        except Exception as e:
            raise RuntimeError(f"Failed to initialize Elasticsearch: {e}")
    else:
        raise RuntimeError("Elasticsearch is disabled in configuration")
    
    # Initialize document repository with Elasticsearch
    document_repository = DocumentRepository(database, elasticsearch_service)
    
    # Initialize and return search service
    return SearchService(document_repository, elasticsearch_service)


@click.group()
def cli() -> None:
    """Management commands for workers and maintenance tasks."""
    pass


@click.group()
def workers() -> None:
    """Worker management commands."""
    pass


@click.command(name="run_panel_worker")
@click.option("--queue", default=QUEUE_HIGH_PRIORITY, help=f"Queue name to process (default: {QUEUE_HIGH_PRIORITY})")
def run_panel_worker(queue: str) -> None:
    """
    Start the panel worker.

    The panel worker processes jobs from the panel queue (Redis DB 0).

    Args:
        queue: Name of the queue to process
    """
    worker_service.start_worker(WorkerType.PANEL, queue)


@click.command(name="run_app_worker")
@click.option("--queue", default=QUEUE_HIGH_PRIORITY, help=f"Queue name to process (default: {QUEUE_HIGH_PRIORITY})")
def run_app_worker(queue: str) -> None:
    """
    Start the app worker.

    The app worker processes jobs from the app queue (Redis DB 1).

    Args:
        queue: Name of the queue to process
    """
    worker_service.start_worker(WorkerType.APP, queue)


@click.command(name="run_detector_worker")
@click.option("--queue", default=QUEUE_HIGH_PRIORITY, help=f"Queue name to process (default: {QUEUE_HIGH_PRIORITY})")
def run_detector_worker(queue: str) -> None:
    """
    Start the detector worker.

    The detector worker processes jobs from the detector queue (Redis DB 2).

    Args:
        queue: Name of the queue to process
    """
    worker_service.start_worker(WorkerType.DETECTOR, queue)


@click.command(name="run_crawler_worker")
@click.option("--queue", default=QUEUE_HIGH_PRIORITY, help=f"Queue name to process (default: {QUEUE_HIGH_PRIORITY})")
def run_crawler_worker(queue: str) -> None:
    """
    Start the crawler worker.

    The crawler worker processes single-URL crawls on the high queue and seed
    batch slices on the batch queue (Redis DB 3).

    Args:
        queue: Name of the queue to process
    """
    worker_service.start_crawler_worker(queue)


@click.command(name="reconcile_batches")
def reconcile_batches() -> None:
    """Re-queue crawl batch slices whose RQ job or heartbeat died."""
    from application.infrastructure.database import get_database
    from application.infrastructure.queue import QueueFactory
    from application.services.job_service import JobService, prepare_crawl_engine

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    prepare_crawl_engine(settings, get_database(), QueueFactory(settings))
    count = JobService(get_database(), QueueFactory(settings), settings).reconcile_stale()
    click.echo(f"Re-queued {count} stale batch(es)")


@click.command(name="run_scheduler")
def run_scheduler() -> None:
    """Run the recurring schedule and watchlist scheduler loop."""
    import time

    from application.infrastructure.database import get_database
    from application.infrastructure.queue import QueueFactory
    from application.services.job_service import prepare_crawl_engine
    from application.services.scheduler_service import SchedulerService
    from application.services.worker_service import _configure_worker_logging

    _configure_worker_logging()
    database = get_database()
    queue_factory = QueueFactory(settings)
    prepare_crawl_engine(settings, database, queue_factory)
    service = SchedulerService(database, queue_factory, settings)
    tick = max(5, int(settings.SCHEDULER_TICK_SECONDS))
    loop_logger = logging.getLogger("application.scheduler")
    loop_logger.info(f"Scheduler loop started (tick {tick}s)")
    while True:
        try:
            summary = service.tick()
            if any(summary.values()):
                loop_logger.info(f"Scheduler tick: {summary}")
        except Exception:
            loop_logger.exception("Scheduler tick failed")
        try:
            time.sleep(tick)
        except KeyboardInterrupt:
            break


@click.command(name="mcp_stdio")
@click.option("--token", envvar="POOPAK_MCP_TOKEN", default="", help="API token (read/submit/admin scopes)")
def mcp_stdio(token: str) -> None:
    """Serve MCP JSON-RPC over stdio using an API token (stdout carries protocol only)."""
    import json as json_lib
    import sys

    from application.infrastructure.database import get_database
    from application.infrastructure.queue import QueueFactory
    from application.mcp.context import McpContext
    from application.mcp.server import handle_http_message
    from application.services.api_token_service import ApiTokenService

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    database = get_database()
    token_doc = ApiTokenService(database).authenticate(token or "")
    if token_doc is None:
        click.echo("mcp_stdio: a valid API token is required (--token or POOPAK_MCP_TOKEN)", err=True)
        sys.exit(1)
    ctx = McpContext(settings, database, QueueFactory(settings))
    logging.getLogger(__name__).info(
        f"MCP stdio server ready (token prefix {token_doc.get('prefix')}, scopes {token_doc.get('scopes')})"
    )
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request_payload = json_lib.loads(line)
        except ValueError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            response = handle_http_message(ctx, token_doc, request_payload)
        if response is not None:
            sys.stdout.write(json_lib.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


@click.command(name="enrich_documents")
@click.option("--limit", default=1000, help="Maximum documents to enrich (default: 1000)")
def enrich_documents(limit: int) -> None:
    """Backfill deterministic OSINT enrichment on documents."""
    from application.infrastructure.database import get_database
    from application.services.enrichment_service import EnrichmentService

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    count = EnrichmentService(get_database()).backfill(limit=limit)
    click.echo(f"Enriched {count} document(s)")


# Register commands with the workers group
workers.add_command(run_panel_worker)
workers.add_command(run_app_worker)
workers.add_command(run_detector_worker)
workers.add_command(run_crawler_worker)


@click.command(name="reindex_elasticsearch")
@click.option("--batch-size", default=1000, help="Number of documents to process per batch (default: 1000)")
def reindex_elasticsearch(batch_size: int) -> None:
    """
    Reindex all documents from MongoDB to Elasticsearch.
    
    This command fetches all documents from MongoDB and indexes them
    in Elasticsearch using bulk operations for efficiency. Progress
    is displayed during the operation.
    
    Args:
        batch_size: Number of documents to process per batch
    """
    import sys
    import time
    
    click.echo("=" * 60)
    click.echo("Elasticsearch Bulk Reindex Operation")
    click.echo("=" * 60)
    click.echo()
    
    try:
        # Initialize search service
        click.echo("Initializing services...")
        search_service = _initialize_search_service()
        click.echo("✓ Services initialized successfully")
        click.echo()
        
        # Start reindex operation
        click.echo(f"Starting reindex with batch size: {batch_size}")
        click.echo()
        
        start_time = time.time()
        
        # Call reindex method
        total_indexed = search_service.reindex_all_documents(batch_size=batch_size)
        
        end_time = time.time()
        elapsed_time = end_time - start_time
        
        # Display summary statistics
        click.echo()
        click.echo("=" * 60)
        click.echo("Reindex Summary")
        click.echo("=" * 60)
        click.echo(f"Total documents indexed: {total_indexed}")
        click.echo(f"Elapsed time: {elapsed_time:.2f} seconds")
        
        if total_indexed > 0:
            docs_per_second = total_indexed / elapsed_time
            click.echo(f"Average speed: {docs_per_second:.2f} documents/second")
        
        click.echo()
        click.echo("✓ Reindex completed successfully")
        
    except RuntimeError as e:
        click.echo()
        click.echo(f"✗ Error: {str(e)}", err=True)
        click.echo()
        click.echo("Please ensure:")
        click.echo("  1. Elasticsearch is enabled in configuration (ELASTICSEARCH_ENABLED=true)")
        click.echo("  2. Elasticsearch service is running and accessible")
        click.echo("  3. Connection settings are correct (ELASTICSEARCH_HOSTS)")
        sys.exit(1)
        
    except Exception as e:
        click.echo()
        click.echo(f"✗ Unexpected error: {str(e)}", err=True)
        click.echo()
        click.echo("Check the application logs for more details.")
        sys.exit(1)


@click.command(name="continue_batch")
@click.argument("batch_id")
@click.option("--max-pages-per-host", type=int, default=5000, show_default=True, help="Per-host page budget for the resumed batch")
@click.option("--max-duration-hours", type=int, default=720, show_default=True, help="Time budget for the resumed batch")
def continue_batch(batch_id: str, max_pages_per_host: int, max_duration_hours: int) -> None:
    """Resume a finished batch and queue onion targets skipped for batch_budget."""
    from application.infrastructure.database import DatabaseConnection
    from application.infrastructure.queue import QueueFactory
    from application.services.job_service import JobService

    database = DatabaseConnection(settings).get_database()
    service = JobService(database, QueueFactory(settings), settings)
    ok, message = service.continue_budget_skipped(
        batch_id,
        overrides={"max_pages_per_host": max_pages_per_host, "max_duration_hours": max_duration_hours},
    )
    click.echo(message)
    if not ok:
        raise SystemExit(1)


# Register command groups and commands
cli.add_command(workers)
cli.add_command(run_panel_worker)
cli.add_command(run_app_worker)
cli.add_command(run_detector_worker)
cli.add_command(run_crawler_worker)
cli.add_command(reindex_elasticsearch)
cli.add_command(reconcile_batches)
cli.add_command(run_scheduler)
cli.add_command(mcp_stdio)
cli.add_command(enrich_documents)
cli.add_command(continue_batch)


if __name__ == "__main__":
    cli()
