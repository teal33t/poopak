"""
Token-authenticated JSON API (v1).

Authentication: ``Authorization: Bearer <token>`` against ``api_tokens``
(hashed, scoped, revocable). Out of scope for CSRF (stateless) and independent
from the HTML login session: an API token never grants UI access.

Scopes: read (stats/search/batches), submit (create seed batches),
admin (pause/resume/cancel/retry batches).
"""

import functools
import logging

from flask import current_app, g, jsonify, request

from application.crawler.url_policy import CrawlPolicy
from application.repositories.seed_batch_repository import SeedBatchRepository
from application.services.job_service import jsonable
from application.services.seed_service import normalize_labels
from application.utils.exceptions import ValidationError
from application.services.search_filters import filters_from_args

from . import api_bp

logger = logging.getLogger(__name__)


def _error(status: int, code: str, message: str, headers=None):
    response = jsonify({"error": {"code": code, "message": message}})
    for name, value in (headers or {}).items():
        response.headers[name] = value
    return response, status


def require_scope(scope: str):
    """Decorator enforcing a bearer token carrying the given scope."""

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            header = request.headers.get("Authorization", "")
            parts = header.split(None, 1)
            if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
                return _error(401, "missing_token", "Send Authorization: Bearer <token>", headers={"WWW-Authenticate": "Bearer"})
            token = current_app.api_token_service.authenticate(parts[1].strip())
            if token is None:
                return _error(401, "invalid_token", "Token is invalid, expired or revoked", headers={"WWW-Authenticate": "Bearer"})
            if scope not in (token.get("scopes") or []):
                return _error(403, "insufficient_scope", f"Token lacks the '{scope}' scope")
            g.api_token = token
            return func(*args, **kwargs)

        return wrapper

    return decorator


@api_bp.route("/stats")
@require_scope("read")
def api_stats():
    """Index and batch totals."""
    repo = current_app.document_repository
    batches = SeedBatchRepository(current_app.db_connection.get_database())
    return jsonify(
        {
            "documents": {"total": repo.count(), "alive": repo.count({"status": 200})},
            "services": len([host for host in repo.collection.distinct("onion_host") if host]),
            "last_crawled": jsonable(repo.get_last_crawled_time()),
            "batches": {
                "total": batches.count(),
                "active": batches.count({"status": {"$in": ["queued", "running", "paused"]}}),
            },
        }
    )


@api_bp.route("/search")
@require_scope("read")
def api_search():
    """Full-text search with the same filters as the web search (?q=...)."""
    phrase = (request.args.get("q") or request.args.get("phrase") or "").strip()
    if not phrase:
        return _error(400, "missing_query", "Provide ?q=<phrase>")
    try:
        page = max(1, int(request.args.get("page") or 1))
    except ValueError:
        page = 1
    per_page = 20
    filters = filters_from_args(request.args)
    documents, total = current_app.search_service.search_documents(phrase, page, per_page, filters=filters)
    results = []
    for doc in documents:
        results.append(
            {
                "id": str(doc.get("_id")),
                "url": doc.get("url"),
                "title": doc.get("title"),
                "status": doc.get("status"),
                "onion_host": doc.get("onion_host"),
                "depth": doc.get("depth"),
                "labels": doc.get("labels") or [],
                "seed_batch_id": doc.get("seed_batch_id"),
                "seen_time": jsonable(doc.get("seen_time")),
                "snippet": (doc.get("body") or "")[:300] or None,
            }
        )
    return jsonify(
        {"query": phrase, "page": page, "per_page": per_page, "total": total, "filters": filters, "results": results}
    )


@api_bp.route("/batches")
@require_scope("read")
def api_batches():
    """Recent crawl batches with progress."""
    batches = current_app.job_service.list_batches(limit=50)
    keys = ("id", "label", "status", "stop_reason", "source", "preset", "priority", "created_at", "finished_at", "stats", "progress")
    return jsonify({"batches": [{key: batch.get(key) for key in keys} for batch in batches]})


@api_bp.route("/batches/<batch_id>")
@require_scope("read")
def api_batch(batch_id: str):
    """Watcher snapshot of one batch."""
    snapshot = current_app.job_service.snapshot(batch_id)
    if snapshot is None:
        return _error(404, "not_found", "Batch not found")
    return jsonify(snapshot)


@api_bp.route("/seeds", methods=["POST"])
@require_scope("submit")
def api_seeds():
    """Create a seed batch from JSON: {"urls": [...], "label", "labels", "preset", "policy", "priority"}."""
    payload = request.get_json(silent=True) or {}
    urls = payload.get("urls")
    if isinstance(urls, str):
        urls = [urls]
    if not isinstance(urls, list) or not urls:
        return _error(400, "missing_urls", "Provide 'urls' as a list of onion URLs")
    text = "\n".join(str(url) for url in urls[:200000])
    raw_policy = payload.get("policy") if isinstance(payload.get("policy"), dict) else {}
    policy = CrawlPolicy.from_dict(raw_policy)
    if policy.follow_clearnet:
        return _error(400, "clearnet_not_allowed", "Clearnet crawling is not available through the API; keep follow_clearnet false")
    errors = policy.validate()
    if errors:
        return _error(400, "invalid_policy", "; ".join(errors))
    token = g.api_token
    try:
        batch_id = current_app.seed_service.commit(
            text,
            label=str(payload.get("label") or "")[:160],
            labels=normalize_labels(payload.get("labels")),
            policy=policy,
            preset=str(payload.get("preset") or "custom")[:40],
            source="api",
            submitted_by=f"api:{token.get('prefix', 'token')}",
            priority=str(payload.get("priority") or "normal"),
        )
    except ValidationError as exc:
        return _error(400, "invalid_seeds", str(exc))
    return jsonify({"batch_id": batch_id, "watcher": f"/dashboard/jobs/{batch_id}"}), 201


@api_bp.route("/batches/<batch_id>/<action>", methods=["POST"])
@require_scope("admin")
def api_batch_action(batch_id: str, action: str):
    """Control a batch: pause, resume, cancel or retry."""
    service = current_app.job_service
    handlers = {
        "pause": service.pause,
        "resume": service.resume,
        "cancel": service.cancel,
        "retry": service.retry,
    }
    handler = handlers.get(action)
    if handler is None:
        return _error(404, "unknown_action", "Unknown action; use pause, resume, cancel or retry")
    ok, message = handler(batch_id)
    return jsonify({"ok": bool(ok), "message": message}), (200 if ok else 409)
