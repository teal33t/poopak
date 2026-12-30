import logging
from collections import Counter
from typing import Any, Dict, List, Optional, Union

import dateutil.parser
from bson import ObjectId
from flask import Response, current_app, flash, redirect, render_template, request, url_for
from flask_login import login_required
from pymongo import DESCENDING

from application.config import Settings
from application.config.constants import (
    DEFAULT_PAGE_SIZE,
    HTTP_NOT_FOUND,
    HTTP_OK,
    HTTP_SERVER_ERROR,
    JOB_RESULT_TTL,
    JOB_TTL,
)
from application.repositories.edge_repository import EdgeRepository
from application.repositories.seed_batch_repository import SeedBatchRepository
from application.services.crawler_service import CrawlerService
from application.services.job_service import JobService
from application.utils.exceptions import DatabaseConnectionError, DocumentNotFoundError
from application.web.decorators import inject_crawler_service, inject_services, inject_settings
from application.web.paginate import create_pagination
from application.web.queues import detector_q
from application.web.scanner import exif_data, text_subjects
from application.web.scanner.exif_data import detect_exif_metadata
from application.web.search.forms import SearchForm
from application.web.stats import onion_stats as oss

from . import dashboardbp
from .forms import RangeStats

logger = logging.getLogger(__name__)


def _document_provenance(document: Dict[str, Any]) -> Dict[str, Any]:
    """Collect batch, parent and inbound-edge context for the provenance panel."""
    database = current_app.db_connection.get_database()
    batches = SeedBatchRepository(database)
    edges = EdgeRepository(database)
    batch = None
    if document.get("seed_batch_id"):
        batch = batches.find_by_id(document.get("seed_batch_id"))
    first = document.get("first_discovered") or {}
    parent_document = None
    parent_id = first.get("parent_document_id") or document.get("parent")
    if parent_id:
        try:
            parent_document = current_app.document_repository.find_by_id(str(parent_id))
        except Exception:
            parent_document = None
    try:
        inbound = edges.find_inbound(document["_id"], limit=15, url=document.get("url"))
    except Exception as exc:
        logger.debug(f"Could not read inbound edges: {exc}")
        inbound = []
    return {"batch": batch, "first": first, "parent": parent_document, "inbound": inbound}


@dashboardbp.route("/hs/<document_id>", methods=["GET"])
@login_required
@inject_crawler_service
def hs_view(document_id: str = "1", crawler_service: CrawlerService = None) -> Union[str, tuple]:
    """
    Display a single document with its child documents.

    Args:
        document_id: Document ID
        crawler_service: Injected CrawlerService instance

    Returns:
        Rendered template with document and children
    """
    search_form = SearchForm()

    try:
        # Get document with children
        result_data = crawler_service.get_document_with_children(document_id)
        document = result_data["document"]
        children = result_data["children"]
        provenance = _document_provenance(document)

        return render_template(
            "dashboard/hs.html",
            item=document,
            child_data=children,
            search_form=search_form,
            provenance=provenance,
        )

    except DocumentNotFoundError:
        logger.warning(f"Document not found: {document_id}")
        flash("Document not found", "error")
        return redirect(url_for("dashboard.hs_directory")), HTTP_NOT_FOUND

    except DatabaseConnectionError as e:
        logger.error(f"Database error retrieving document {document_id}: {str(e)}")
        flash("An error occurred while retrieving the document", "error")
        return redirect(url_for("dashboard.hs_directory")), HTTP_SERVER_ERROR

    except Exception as e:
        logger.error(f"Unexpected error in hs_view for document {document_id}: {str(e)}")
        flash("An unexpected error occurred", "error")
        return redirect(url_for("dashboard.hs_directory")), HTTP_SERVER_ERROR


@dashboardbp.route("/hs_directory/", methods=["GET"])
@dashboardbp.route("/hs_directory/<int:page_number>", methods=["GET"])
@login_required
@inject_services("crawler_service", "settings")
def hs_directory(page_number: int = 1, crawler_service: CrawlerService = None, settings: Settings = None) -> Union[str, tuple]:
    """
    Display directory of out-of-scope documents with pagination.

    Args:
        page_number: Page number for pagination (default: 1)
        crawler_service: Injected CrawlerService instance
        settings: Injected Settings instance

    Returns:
        Rendered template with paginated documents
    """
    search_form = SearchForm()

    try:
        # Get documents by status with pagination
        result_data = crawler_service.get_documents_by_status(
            status=HTTP_OK, in_scope=False, page_number=page_number, page_size=settings.ITEMS_PER_PAGE
        )

        documents = result_data["documents"]
        total_count = result_data["total_count"]

        # Create pagination object
        pagination = create_pagination(page_number, settings.ITEMS_PER_PAGE, total_count)

        return render_template(
            "dashboard/hs_directory.html",
            results=documents,
            pagination=pagination,
            search_form=search_form,
            all_count=total_count,
        )

    except DatabaseConnectionError as e:
        logger.error(f"Database error retrieving directory page {page_number}: {str(e)}")
        flash("An error occurred while retrieving documents", "error")
        return render_template("dashboard/hs_directory.html", search_form=search_form, all_count=0), HTTP_SERVER_ERROR

    except Exception as e:
        logger.error(f"Unexpected error in hs_directory for page {page_number}: {str(e)}")
        flash("An unexpected error occurred", "error")
        return render_template("dashboard/hs_directory.html", search_form=search_form, all_count=0), HTTP_SERVER_ERROR


@dashboardbp.route("/hs/<document_id>/archive", methods=["POST"])
@login_required
def archive_document(document_id: str) -> Response:
    """Queue a full-page archive capture (DOM + PNG + PDF) for a document."""
    from application.crawler.archive_service import enqueue_archive

    try:
        queued = enqueue_archive(
            document_id,
            current_app.db_connection.get_database(),
            current_app.queue_factory,
            current_app.settings,
        )
    except Exception as exc:
        logger.exception(f"Could not queue archive for document {document_id}: {exc}")
        flash("Could not queue the archive capture.", "error")
    else:
        if queued:
            flash("Full archive capture queued — reload this page to see the files.", "success")
        else:
            flash("Document not found.", "error")
    return redirect(url_for("dashboard.hs_view", document_id=document_id))


@dashboardbp.route("/hs/detect_exif/<document_id>", methods=["GET", "POST"])
@login_required
def detect_exif_data(document_id: str) -> Response:
    if detect_exif_metadata(document_id):
        flash("EXIF detection started.")
        return redirect(url_for("dashboard.hs_view", document_id=document_id))
    return redirect(url_for("dashboard.hs_view", document_id=document_id))


@dashboardbp.route("/hs/detect_subject/<document_id>", methods=["GET", "POST"])
@login_required
def detect_subjects(document_id: str) -> Response:
    detector_q.enqueue_call(text_subjects._text_subject, args=(document_id,), ttl=JOB_TTL, result_ttl=JOB_RESULT_TTL)
    flash("Detecting started.", "success")
    return redirect(url_for("dashboard.hs_view", document_id=document_id))


@dashboardbp.route("/statistics", methods=["GET", "POST"])
@login_required
def statistics() -> str:
    search_form = SearchForm()
    status_breakdown = []
    top_hosts = []
    latest_docs = []
    total_docs = alive_docs = unique_hosts = 0
    last_crawled = None

    try:
        document_repository = current_app.document_repository
        collection = document_repository.collection
        status_breakdown = oss.get_requests_stats_all()
        if status_breakdown:
            total_docs = sum(item.get("count", 0) for item in status_breakdown)
            alive_docs = next((item.get("count", 0) for item in status_breakdown if item.get("type") == HTTP_OK), 0)
        else:
            total_docs = collection.estimated_document_count()
        latest_docs = document_repository.find_latest(limit=8)
        last_crawled = latest_docs[0].get("seen_time") if latest_docs else None
        host_counts: Counter = Counter()
        try:
            rows = collection.find(
                {"onion_host": {"$nin": [None, ""]}},
                {"onion_host": 1, "_id": 0},
            ).hint("crawl_onion_host")
            for doc in rows:
                host = doc.get("onion_host")
                if host:
                    host_counts[host] += 1
        except Exception as exc:
            logger.warning(f"Covered host scan unavailable: {exc}")
            unique_hosts = len([host for host in collection.distinct("onion_host") if host])
        else:
            unique_hosts = len(host_counts)
        top_hosts = [
            {"_id": host, "count": count}
            for host, count in sorted(host_counts.items(), key=lambda item: (-item[1], item[0]))[:10]
        ]
    except Exception as e:
        logger.error(f"Error retrieving statistics: {str(e)}")
        flash("Error retrieving statistics", "error")

    return render_template(
        "dashboard/statistics.html",
        search_form=search_form,
        status_breakdown=status_breakdown,
        top_hosts=top_hosts,
        latest_docs=latest_docs,
        total_docs=total_docs,
        alive_docs=alive_docs,
        unique_hosts=unique_hosts,
        last_crawled=last_crawled,
    )


def _format_duration(seconds: Optional[int]) -> str:
    if seconds is None:
        return "—"
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _format_bytes(value: Optional[int]) -> str:
    if value is None:
        return "—"
    value = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return "—"


def _tor_section(settings: Settings) -> Dict[str, Any]:
    """Runtime section with live Tor pool stats from the control port."""
    from application.services.tor_stats_service import TorStatsService

    snapshot = TorStatsService(settings).snapshot()
    host = f"{snapshot.get('host', 'torpool')}:{snapshot.get('port', 9051)}"
    if not snapshot.get("available"):
        return {
            "title": "Tor pool (live)",
            "eyebrow": "Control port",
            "icon": "globe",
            "items": [
                ("Control port", host),
                ("Status", f"Unavailable — {snapshot.get('error', 'control port did not answer')}"),
            ],
        }
    circuits = snapshot.get("circuits") or {}
    streams = snapshot.get("streams") or {}
    purposes = circuits.get("purposes") or {}
    purpose_text = ", ".join(f"{name} {count}" for name, count in sorted(purposes.items(), key=lambda item: (-item[1], item[0]))[:6]) or "—"
    statuses = circuits.get("statuses") or {}
    status_text = ", ".join(f"{name} {count}" for name, count in sorted(statuses.items(), key=lambda item: (-item[1], item[0]))[:6]) or "—"
    return {
        "title": "Tor pool (live)",
        "eyebrow": "Control port",
        "icon": "globe",
        "items": [
            ("Control port", host),
            ("Tor version", snapshot.get("version") or "—"),
            ("Uptime", _format_duration(snapshot.get("uptime"))),
            (
                "Traffic",
                f"↓ {_format_bytes(snapshot.get('traffic_read'))} · ↑ {_format_bytes(snapshot.get('traffic_written'))}",
            ),
            (
                "Circuits",
                f"{circuits.get('total', 0)} open · {circuits.get('built', 0)} built · {purpose_text}",
            ),
            ("Circuit states", status_text or "—"),
            (
                "Streams",
                f"{streams.get('total', 0)} total · {streams.get('succeeded', 0)} succeeded",
            ),
        ],
    }


@dashboardbp.route("/settings", methods=["GET", "POST"])
@login_required
@inject_services("settings")
def settings(settings: Settings = None) -> str:
    from application.config import constants as app_constants

    search_form = SearchForm()

    runtime_sections = [
        {
            "title": "Application",
            "eyebrow": "Runtime",
            "icon": "server",
            "items": [
                ("Environment", settings.ENVIRONMENT),
                ("App version", settings.APP_VERSION),
                ("Pagination", f"{settings.ITEMS_PER_PAGE} items / page"),
                ("Captcha", "Enabled" if settings.CAPTCHA_ENABLE else "Disabled"),
                ("Localhost mode", "Enabled" if settings.LOCALHOST else "Disabled"),
                ("Error tracking", "Enabled" if settings.ERROR_TRACKING_ENABLED else "Disabled"),
            ],
        },
        {
            "title": "Data stores",
            "eyebrow": "Storage",
            "icon": "database",
            "items": [
                ("MongoDB host", f"{settings.MONGODB_HOST}:{settings.MONGODB_PORT}"),
                ("MongoDB database", settings.MONGODB_DATABASE),
                ("Redis", f"{settings.REDIS_HOST}:{settings.REDIS_PORT}"),
                ("Elasticsearch", "Enabled" if settings.ELASTICSEARCH_ENABLED else "Disabled"),
                ("Elasticsearch hosts", settings.ELASTICSEARCH_HOSTS),
                ("Elasticsearch index", settings.ELASTICSEARCH_INDEX),
                ("Elasticsearch timeout", f"{settings.ELASTICSEARCH_TIMEOUT}s"),
            ],
        },
        {
            "title": "Crawler services",
            "eyebrow": "Network",
            "icon": "globe",
            "items": [
                ("Tor proxy", f"{settings.TOR_POOL_URL}:{settings.TOR_POOL_PORT}"),
                ("Spacy service", settings.SPACY_SERVER_URL),
                ("Screenshot dir", settings.SCREENSHOT_UPLOAD_DIR),
                ("Seed upload dir", settings.SEED_UPLOAD_DIR),
                ("EXIF dir", settings.EXIF_PATH),
                ("Archive dir", settings.ARCHIVE_UPLOAD_DIR),
                ("Playwright rendering", "Enabled" if settings.PLAYWRIGHT_ENABLED else "Disabled"),
            ],
        },
        _tor_section(settings),
    ]

    policy_items = [
        ("Request timeout", f"{app_constants.REQUEST_TIMEOUT}s"),
        ("Connection timeout", f"{app_constants.CONNECTION_TIMEOUT}s"),
        ("HTTP request timeout", f"{app_constants.HTTP_REQUEST_TIMEOUT}s"),
        ("Max retries", app_constants.MAX_TRY_COUNT),
        ("Default crawl depth", app_constants.DEFAULT_CRAWL_DEPTH),
        ("Max crawl depth", app_constants.MAX_CRAWL_DEPTH),
        ("Job TTL", f"{app_constants.JOB_TTL}s"),
        ("Max page size", app_constants.MAX_PAGE_SIZE),
    ]

    return render_template(
        "dashboard/settings.html",
        search_form=search_form,
        runtime_sections=runtime_sections,
        policy_items=policy_items,
    )


@dashboardbp.route("/upload_seed", methods=["GET", "POST"])
@login_required
def upload_seed() -> Response:
    """
    Legacy seed upload route.

    Seed submission moved to Seed Studio (classification preview, policy,
    checkboxes); this route only forwards old bookmarks there.
    """
    return redirect(url_for("dashboard.seeds"))


def _handle_search_form(search_form) -> Optional[Response]:
    """
    Handle search form submission.

    Args:
        search_form: SearchForm instance

    Returns:
        Redirect response if form is valid, None otherwise
    """
    if search_form.validate_on_submit():
        phrase = search_form.phrase.data.lower()
        logger.info(f"Search form submitted with phrase: {phrase}")
        return redirect(url_for(".search", phrase=phrase))
    return None


def _handle_range_stats_form(
    range_stats_form, search_form, status_count, last_200, last_all, active_batches=None
) -> Optional[str]:
    """
    Handle range statistics form submission.

    Args:
        range_stats_form: RangeStats form instance
        search_form: SearchForm instance
        status_count: Status count statistics
        last_200: Recent documents with status 200
        last_all: All recent documents

    Returns:
        Rendered template if form is valid, None otherwise
    """
    if range_stats_form.validate_on_submit():
        if range_stats_form.from_dt.data and range_stats_form.to_dt.data:
            try:
                from_date = dateutil.parser.parse(str(range_stats_form.from_dt.data))
                to_date = dateutil.parser.parse(str(range_stats_form.to_dt.data))

                time_series = oss.get_requests_stats(from_date, to_date)
                logger.info(f"Generated time series stats from {from_date} to {to_date}")

                return render_template(
                    "dashboard/dashboard.html",
                    search_form=search_form,
                    status_count=status_count,
                    range_stats=range_stats_form,
                    time_series=time_series,
                    last_200=last_200,
                    last_all=last_all,
                    active_batches=active_batches or [],
                )
            except Exception as e:
                logger.error(f"Error generating time series stats: {str(e)}")
                flash("Error generating statistics", "error")

    return None


@dashboardbp.route("/", methods=["GET", "POST"])
@login_required
@inject_services("crawler_service", "job_service")
def dashboard(crawler_service: CrawlerService = None, job_service: JobService = None) -> Union[str, Response]:
    """
    Display main dashboard with statistics and recent documents.

    Shows status counts, active crawl batches, recent documents, and allows
    searching and filtering by date range.

    Args:
        crawler_service: Injected CrawlerService instance
        job_service: Injected JobService instance

    Returns:
        Rendered dashboard template
    """
    search_form = SearchForm(request.form)
    range_stats_form = RangeStats()
    active_batches: List[Dict[str, Any]] = []

    try:
        # Get status count statistics
        status_count = oss.get_requests_stats_all()

        # Get recent documents (keep the dashboard compact)
        last_200 = crawler_service.get_recent_documents(status=HTTP_OK, limit=10)
        last_all = crawler_service.get_recent_documents(limit=10)
        active_batches = [
            batch for batch in job_service.list_batches(limit=10) if batch["status"] in ("queued", "running", "paused")
        ][:5]

        logger.info("Dashboard data retrieved successfully")

    except DatabaseConnectionError as e:
        logger.error(f"Database error retrieving dashboard data: {str(e)}")
        flash("Error retrieving dashboard data", "error")
        last_200 = []
        last_all = []
        status_count = []

    except Exception as e:
        logger.error(f"Unexpected error retrieving dashboard data: {str(e)}")
        flash("An unexpected error occurred", "error")
        last_200 = []
        last_all = []
        status_count = []

    # Handle search form submission
    search_redirect = _handle_search_form(search_form)
    if search_redirect:
        return search_redirect

    # Handle range stats form submission
    range_stats_response = _handle_range_stats_form(
        range_stats_form, search_form, status_count, last_200, last_all, active_batches
    )
    if range_stats_response:
        return range_stats_response

    # Render default dashboard
    return render_template(
        "dashboard/dashboard.html",
        search_form=search_form,
        status_count=status_count,
        range_stats=range_stats_form,
        last_200=last_200,
        last_all=last_all,
        active_batches=active_batches,
    )
