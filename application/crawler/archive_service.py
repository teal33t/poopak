"""
Full-page archive capture for indexed documents.

An archive is a rendered snapshot of a document stored next to screenshots:
the rendered DOM (``.html``), a full-page screenshot (``.png``) and a PDF
(``.pdf``, Playwright only). Capture happens on the crawler worker because
headless Chromium lives in the crawler image; the admin UI enqueues one job per
document and polls the request on page reload.

Archives are served from ``/archives/<file>`` behind the admin login. HTML is
always downloaded as an attachment with a sandbox CSP (untrusted page content
must never render on the Poopak origin with an admin session); PDFs are inline
with a sandbox CSP (``?download=1`` forces download); PNG previews are inline.
"""

import hashlib
import logging
import os
from datetime import datetime
from typing import Any, Dict, Optional

from application.crawler.browser_render import RenderUnavailable, render_page, shutdown_browser
from application.crawler.url_policy import UrlKind, classify_url
from application.config.constants import HTTP_OK, JOB_RESULT_TTL, JOB_TTL, QUEUE_HIGH_PRIORITY
from application.infrastructure.queue import QueueFactory, WorkerType
from application.repositories.seed_batch_repository import to_object_id

logger = logging.getLogger(__name__)

ARCHIVE_TIMEOUT_SECONDS = 45
STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"


def _current_settings():
    from application.config import settings as default_settings

    return default_settings


def archive_files(document_id: str) -> Dict[str, str]:
    """File names (not paths) written for a document archive."""
    return {
        "dom": f"{document_id}.html",
        "screenshot": f"{document_id}.png",
        "pdf": f"{document_id}.pdf",
    }


def _archive_dir(settings) -> str:
    directory = getattr(settings, "ARCHIVE_UPLOAD_DIR", "/application/files/archives/")
    os.makedirs(directory, exist_ok=True)
    return directory


def enqueue_archive(document_id: str, database, queue_factory: QueueFactory, settings) -> bool:
    """
    Mark a document archive queued and enqueue the capture job.

    Args:
        document_id: Document ObjectId as string
        database: MongoDB database
        queue_factory: Queue factory
        settings: Application settings

    Returns:
        True when the job was queued, False when the document does not exist
    """
    oid = to_object_id(document_id)
    if oid is None:
        return False
    now = datetime.utcnow()
    result = database["documents"].update_one(
        {"_id": oid},
        {
            "$set": {
                "archive_status": STATUS_QUEUED,
                "archive_requested_at": now,
                "archive_error": None,
            }
        },
    )
    if result.matched_count == 0:
        return False
    try:
        queue = queue_factory.get_queue(WorkerType.CRAWLER, QUEUE_HIGH_PRIORITY)
        queue.enqueue_call(
            func=archive_document,
            args=(str(oid),),
            timeout=ARCHIVE_TIMEOUT_SECONDS + 120,
            result_ttl=JOB_RESULT_TTL,
            failure_ttl=86400,
            description=f"poopak archive {oid}",
        )
    except Exception:
        database["documents"].update_one(
            {"_id": oid, "archive_status": STATUS_QUEUED},
            {"$set": {"archive_status": STATUS_FAILED, "archive_error": "Could not queue the archive job"}},
        )
        raise
    return True


def _write_file(directory: str, name: str, data: bytes) -> int:
    path = os.path.join(directory, name)
    with open(path, "wb") as handle:
        handle.write(data)
    return len(data)


def archive_document(document_id: str) -> Dict[str, Any]:
    """
    RQ entry point: render one document and store DOM, screenshot and PDF.

    Args:
        document_id: Document ObjectId as string

    Returns:
        Small status dictionary (also stored as the RQ result)
    """
    from application.infrastructure.database import get_database

    settings = _current_settings()
    database = get_database()
    documents = database["documents"]
    oid = to_object_id(document_id)
    if oid is None:
        return {"ok": False, "error": "invalid document id"}
    document = documents.find_one({"_id": oid})
    if not document:
        return {"ok": False, "error": "document not found"}

    now = datetime.utcnow()
    documents.update_one({"_id": oid}, {"$set": {"archive_status": STATUS_RUNNING, "archive_started_at": now}})

    url = document.get("final_url") or document.get("url") or ""
    info = classify_url(url)
    if info.kind != UrlKind.ONION:
        return _fail(documents, oid, "only v3 onion documents can be archived")

    try:
        result = render_page(
            info.url,
            settings=settings,
            timeout=ARCHIVE_TIMEOUT_SECONDS,
            screenshot=True,
            pdf=True,
        )
    except RenderUnavailable as exc:
        logger.warning(f"Archive capture failed for {info.url}: {exc}")
        return _fail(documents, oid, str(exc)[:300])
    except Exception as exc:
        logger.exception(f"Archive capture crashed for {info.url}: {exc}")
        return _fail(documents, oid, f"{type(exc).__name__}: {exc}"[:300])
    finally:
        # Archive jobs are one-shot; do not keep Chromium around afterwards.
        shutdown_browser(timeout=5)

    captured_at = datetime.utcnow()
    directory = _archive_dir(settings)
    names = archive_files(str(oid))
    html_bytes = (result.html or "").encode("utf-8", "replace")
    archive: Dict[str, Any] = {
        "engine": result.engine,
        "url": info.url,
        "final_url": result.final_url or info.url,
        "captured_at": captured_at,
        "dom_file": None,
        "dom_bytes": 0,
        "dom_sha1": None,
        "screenshot_file": None,
        "screenshot_bytes": 0,
        "pdf_file": None,
        "pdf_bytes": 0,
    }
    try:
        if html_bytes:
            archive["dom_bytes"] = _write_file(directory, names["dom"], html_bytes)
            archive["dom_file"] = names["dom"]
            archive["dom_sha1"] = hashlib.sha1(html_bytes).hexdigest()
        if result.png:
            archive["screenshot_bytes"] = _write_file(directory, names["screenshot"], result.png)
            archive["screenshot_file"] = names["screenshot"]
        if result.pdf:
            archive["pdf_bytes"] = _write_file(directory, names["pdf"], result.pdf)
            archive["pdf_file"] = names["pdf"]
    except OSError as exc:
        logger.warning(f"Could not write archive files for {document_id}: {exc}")
        return _fail(documents, oid, f"could not write archive files: {exc}"[:300])

    if not archive["dom_file"] and not archive["screenshot_file"]:
        return _fail(documents, oid, "renderer returned no content")

    documents.update_one(
        {"_id": oid},
        {
            "$set": {
                "archive": archive,
                "archive_status": STATUS_DONE,
                "archive_error": None,
                "archive_at": captured_at,
            }
        },
    )
    logger.info(
        f"Archived document {document_id} via {result.engine} "
        f"(DOM {archive['dom_bytes']} B, PNG {archive['screenshot_bytes']} B, PDF {archive['pdf_bytes']} B)"
    )
    return {
        "ok": True,
        "engine": result.engine,
        "dom_bytes": archive["dom_bytes"],
        "screenshot_bytes": archive["screenshot_bytes"],
        "pdf_bytes": archive["pdf_bytes"],
    }


def _fail(documents, oid, message: str) -> Dict[str, Any]:
    documents.update_one(
        {"_id": oid},
        {"$set": {"archive_status": STATUS_FAILED, "archive_error": message[:300], "archive_at": datetime.utcnow()}},
    )
    return {"ok": False, "error": message[:300]}
