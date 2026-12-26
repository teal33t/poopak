"""
MCP tool definitions and handlers for Poopak.

Each tool declares a JSON-schema input and the API-token scope it requires:
read (search, documents, batches, profiles), submit (seed submission,
watchlist scheduling), admin (batch controls, scanner).
"""

import base64
import json
import logging
import os
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from application.crawler.url_policy import CrawlPolicy, canonicalize_url
from application.services.job_service import jsonable
from application.services.search_filters import filters_from_args, mongo_filter
from application.services.seed_service import normalize_labels
from application.utils.exceptions import ValidationError

logger = logging.getLogger(__name__)

CAPTURE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024


def screenshot_path(settings, capture_id: Any) -> Optional[str]:
    """Resolve a capture id to a screenshot file path, rejecting unsafe names."""
    capture = str(capture_id or "")
    if not CAPTURE_ID_RE.match(capture):
        return None
    return os.path.join(settings.SCREENSHOT_UPLOAD_DIR, f"{capture}.png")


class JsonRpcError(Exception):
    """JSON-RPC level error (protocol errors, unknown tools/resources)."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _json_text(payload: Any) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False, default=str)


def _tool_result(payload: Any, extra_content: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    content = list(extra_content or [])
    text = payload if isinstance(payload, str) else _json_text(payload)
    content.insert(0, {"type": "text", "text": text})
    result: Dict[str, Any] = {"content": content, "isError": False}
    if isinstance(payload, dict):
        result["structuredContent"] = payload
    return result


def _error_result(message: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": f"Error: {message}"}], "isError": True}


def _actor(token: Dict[str, Any]) -> str:
    return f"mcp:{token.get('prefix', 'token')}"


def _doc_or_none(ctx, args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    repo = ctx.repository
    doc_id = args.get("document_id") or args.get("id")
    url = args.get("url")
    doc = None
    if doc_id:
        try:
            doc = repo.find_by_id(str(doc_id))
        except Exception:
            doc = None
    if doc is None and url:
        try:
            doc = repo.find_by_url(str(url)) or repo.find_by_url(canonicalize_url(str(url)))
        except Exception:
            doc = None
    return doc


def _search_documents(ctx, phrase: str, filters: Dict[str, Any], page: int, per_page: int):
    skip = (page - 1) * per_page
    es = ctx.es
    if es is not None:
        try:
            if es.is_available():
                return es.search(query=phrase, skip=skip, limit=per_page, filters=filters)
        except Exception as exc:
            logger.warning(f"MCP search: Elasticsearch failed, falling back to MongoDB: {exc}")
    repo = ctx.repository
    clause = mongo_filter(filters)
    if phrase:
        docs = repo.find_by_text_search(phrase, skip=skip, limit=per_page, extra_filter=clause)
        total = repo.count_by_text_search(phrase, extra_filter=clause)
    elif clause:
        docs = repo.find_all(filter=clause, skip=skip, limit=per_page)
        total = repo.count(clause)
    else:
        docs = repo.find_all(skip=skip, limit=per_page)
        total = repo.count()
    return docs, total


def _slim_search_result(doc: Dict[str, Any]) -> Dict[str, Any]:
    body = doc.get("body") or ""
    return {
        "id": str(doc.get("_id")),
        "url": doc.get("url"),
        "title": doc.get("title"),
        "status": doc.get("status"),
        "onion_host": doc.get("onion_host"),
        "depth": doc.get("depth"),
        "labels": doc.get("labels") or [],
        "seed_batch_id": doc.get("seed_batch_id"),
        "seen_time": jsonable(doc.get("seen_time")),
        "snippet": body[:280] if body else None,
    }


def _document_payload(ctx, doc: Dict[str, Any]) -> Dict[str, Any]:
    enrichment = ctx.enrichment.enrichment_for(doc)
    return {
        "id": str(doc["_id"]),
        "url": doc.get("url"),
        "final_url": doc.get("final_url"),
        "title": doc.get("title"),
        "status": doc.get("status"),
        "onion_host": doc.get("onion_host"),
        "depth": doc.get("depth"),
        "labels": doc.get("labels") or [],
        "seed_batch_id": doc.get("seed_batch_id"),
        "first_discovered": doc.get("first_discovered"),
        "content_hash": doc.get("content_hash"),
        "crawl_status": doc.get("crawl_status"),
        "seen_time": jsonable(doc.get("seen_time")),
        "last_crawled_at": jsonable(doc.get("last_crawled_at")),
        "http": doc.get("http") or {},
        "capture_id": doc.get("capture_id"),
        "archive": doc.get("archive"),
        "links_count": len(doc.get("links") or []),
        "emails": doc.get("emails") or [],
        "addresses": doc.get("addresses") or {},
        "pgp_count": len(doc.get("pgp") or []),
        "subjects": doc.get("subjects") or [],
        "exif": doc.get("exif") or [],
        "enrichment": {
            key: enrichment.get(key)
            for key in ("emails", "wallets", "social", "telegram", "matrix", "pgp", "onion_mentions")
        },
        "body_excerpt": (doc.get("body") or "")[:2000],
    }


def _compact_snapshot(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    stats = snapshot.get("stats") or {}
    keep_stats = (
        "pages_done", "pages_failed", "pages_skipped", "pages_live", "enqueued", "hosts_seen",
        "hosts_new", "hosts_down", "onions_found", "links_found", "redirects_followed",
        "redirects_blocked", "bytes_downloaded", "screenshots",
    )
    return {
        "batch_id": snapshot.get("id"),
        "label": snapshot.get("label"),
        "status": snapshot.get("status"),
        "stop_reason": snapshot.get("stop_reason"),
        "error": snapshot.get("error"),
        "errors": (snapshot.get("errors") or [])[-3:],
        "progress": snapshot.get("progress"),
        "stats": {key: stats.get(key, 0) for key in keep_stats},
        "depth": snapshot.get("depth"),
        "host_summary": snapshot.get("host_summary"),
        "hosts": (snapshot.get("hosts") or [])[:5],
        "can": snapshot.get("can"),
    }


def _slim_edge(edge: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "from_url": edge.get("from_url"),
        "to_url": edge.get("to_url"),
        "from_document_id": jsonable(edge.get("from_document_id")),
        "to_document_id": jsonable(edge.get("to_document_id")),
        "kind": edge.get("kind"),
        "anchor_text": edge.get("anchor_text") or "",
        "is_followed": bool(edge.get("is_followed")),
        "reason": edge.get("reason") or "",
        "depth": edge.get("depth"),
    }


# ---- handlers --------------------------------------------------------------


def _tool_search_index(ctx, token, args):
    phrase = str(args.get("query") or args.get("q") or "").strip()
    if not phrase:
        raise ValidationError("query is required")
    try:
        page = max(1, int(args.get("page") or 1))
        per_page = max(1, min(int(args.get("per_page") or 10), 50))
    except (TypeError, ValueError):
        raise ValidationError("page and per_page must be integers")
    filters = filters_from_args(args)
    docs, total = _search_documents(ctx, phrase, filters, page, per_page)
    return {
        "query": phrase,
        "page": page,
        "per_page": per_page,
        "total": total,
        "filters": filters,
        "results": [_slim_search_result(doc) for doc in docs],
    }


def _tool_get_document(ctx, token, args):
    doc = _doc_or_none(ctx, args)
    if doc is None:
        raise ValidationError("Document not found")
    return _document_payload(ctx, doc)


def _tool_get_screenshot(ctx, token, args):
    doc = _doc_or_none(ctx, args)
    if doc is None:
        raise ValidationError("Document not found")
    capture = doc.get("capture_id")
    if not capture:
        return _error_result("No screenshot captured for this document")
    path = screenshot_path(ctx.settings, capture)
    if path is None:
        return _error_result("Screenshot reference is invalid")
    if not os.path.isfile(path):
        return _error_result("Screenshot file is missing on disk")
    with open(path, "rb") as handle:
        data = handle.read()
    if len(data) > MAX_SCREENSHOT_BYTES:
        return _error_result("Screenshot is larger than 5 MB")
    metadata = {
        "document_id": str(doc["_id"]),
        "url": doc.get("url"),
        "capture_id": capture,
        "bytes": len(data),
        "mime_type": "image/png",
    }
    return _tool_result(
        metadata,
        extra_content=[{"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": "image/png"}],
    )


def _tool_list_directory(ctx, token, args):
    try:
        page = max(1, int(args.get("page") or 1))
        per_page = max(1, min(int(args.get("per_page") or 20), 50))
    except (TypeError, ValueError):
        raise ValidationError("page and per_page must be integers")
    alive_raw = args.get("alive", True)
    alive_only = alive_raw in (True, 1, "1", "true", "alive")
    skip = (page - 1) * per_page
    repo = ctx.repository
    if alive_only:
        docs = repo.find_by_status(status=200, skip=skip, limit=per_page)
        total = repo.count({"status": 200})
    else:
        docs = repo.find_all(skip=skip, limit=per_page)
        total = repo.count()
    return {
        "page": page,
        "per_page": per_page,
        "total": total,
        "alive_only": alive_only,
        "results": [_slim_search_result(doc) for doc in docs],
    }


def _tool_get_stats(ctx, token, args):
    repo = ctx.repository
    return {
        "documents": {"total": repo.count(), "alive": repo.count({"status": 200})},
        "services": len([host for host in repo.collection.distinct("onion_host") if host]),
        "last_crawled": jsonable(repo.get_last_crawled_time()),
        "batches": {
            "total": ctx.batches.count(),
            "active": ctx.batches.count({"status": {"$in": ["queued", "running", "paused"]}}),
        },
        "watchlists": ctx.database["watchlists"].count_documents({}),
    }


def _tool_get_document_links(ctx, token, args):
    doc = _doc_or_none(ctx, args)
    if doc is None:
        raise ValidationError("Document not found")
    outbound = [_slim_edge(edge) for edge in ctx.edges.find_outbound(doc["_id"], limit=200)]
    inbound = [_slim_edge(edge) for edge in ctx.edges.find_inbound(doc["_id"], limit=200, url=doc.get("url"))]
    return {
        "document_id": str(doc["_id"]),
        "url": doc.get("url"),
        "links": doc.get("links") or [],
        "outbound_edges": outbound,
        "inbound_edges": inbound,
    }


def _tool_get_subjects(ctx, token, args):
    doc = _doc_or_none(ctx, args)
    if doc is None:
        raise ValidationError("Document not found")
    return {
        "document_id": str(doc["_id"]),
        "subjects": doc.get("subjects") or [],
        "exif": doc.get("exif") or [],
    }


def _tool_get_provenance(ctx, token, args):
    doc = _doc_or_none(ctx, args)
    if doc is None:
        raise ValidationError("Document not found")
    first = doc.get("first_discovered") or {}
    chain: List[Dict[str, Any]] = []
    parent_id = first.get("parent_document_id") or doc.get("parent")
    seen = {str(doc["_id"])}
    while parent_id and len(chain) < 5:
        try:
            parent = ctx.repository.find_by_id(str(parent_id))
        except Exception:
            parent = None
        if parent is None or str(parent["_id"]) in seen:
            break
        seen.add(str(parent["_id"]))
        parent_first = parent.get("first_discovered") or {}
        chain.append(
            {
                "id": str(parent["_id"]),
                "url": parent.get("url"),
                "title": parent.get("title"),
                "status": parent.get("status"),
                "depth": parent.get("depth"),
                "anchor_text": parent_first.get("anchor_text") or first.get("anchor_text"),
                "relationship": first.get("type") or "link",
            }
        )
        first = parent_first
        parent_id = parent_first.get("parent_document_id") or parent.get("parent")
    batch = None
    if doc.get("seed_batch_id"):
        batch_doc = ctx.batches.find_by_id(doc.get("seed_batch_id"))
        if batch_doc:
            batch = {
                "id": str(batch_doc["_id"]),
                "label": batch_doc.get("label"),
                "labels": batch_doc.get("labels") or [],
                "status": batch_doc.get("status"),
                "source": batch_doc.get("source"),
            }
    return {
        "document_id": str(doc["_id"]),
        "url": doc.get("url"),
        "first_discovered": doc.get("first_discovered"),
        "batch": batch,
        "parent_chain": chain,
        "inbound_edges": [_slim_edge(edge) for edge in ctx.edges.find_inbound(doc["_id"], limit=50, url=doc.get("url"))],
        "outbound_edges": [_slim_edge(edge) for edge in ctx.edges.find_outbound(doc["_id"], limit=50)],
    }


def _tool_get_osint_profile(ctx, token, args):
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValidationError("query is required")
    try:
        limit = int(args.get("max_documents") or 60)
    except (TypeError, ValueError):
        limit = 60
    return ctx.enrichment.osint_profile(query, max_documents=limit)


def _tool_export_document_json(ctx, token, args):
    doc = _doc_or_none(ctx, args)
    if doc is None:
        raise ValidationError("Document not found")
    payload = dict(doc)
    html = payload.pop("html", None)
    if args.get("include_html") and html:
        if len(html) <= 2 * 1024 * 1024:
            payload["html"] = html
        else:
            payload["html_omitted_reason"] = f"html larger than 2 MB ({len(html)} chars)"
    else:
        payload["html_omitted_reason"] = "pass include_html=true to include raw HTML"
    return jsonable(payload)


def _tool_get_relationship_graph(ctx, token, args):
    try:
        limit = max(1, min(int(args.get("limit") or 60), 200))
    except (TypeError, ValueError):
        limit = 60
    document_id = args.get("document_id")
    batch_id = args.get("batch_id")
    onion_host = args.get("onion_host")
    edges: List[Dict[str, Any]] = []
    if document_id:
        oid = None
        try:
            from bson import ObjectId

            oid = ObjectId(str(document_id))
        except Exception:
            oid = None
        if oid is None:
            raise ValidationError("document_id must be a 24-hex document id")
        edges = list(ctx.edges.find_outbound(oid, limit=limit)) + list(ctx.edges.find_inbound(oid, limit=limit))
    elif batch_id:
        from application.repositories.seed_batch_repository import to_object_id

        oid = to_object_id(batch_id)
        if oid is None:
            raise ValidationError("batch_id must be a 24-hex batch id")
        edges = ctx.edges.find_for_batch(oid, limit=limit)
    elif onion_host:
        host = str(onion_host).strip().lower()
        doc_ids = [doc["_id"] for doc in ctx.repository.collection.find({"onion_host": host}, {"_id": 1}).limit(50)]
        if doc_ids:
            rows = ctx.edges.collection.find({"$or": [{"from_document_id": {"$in": doc_ids}}, {"to_host": host}]}).limit(limit)
            edges = list(rows)
    else:
        raise ValidationError("Provide document_id, batch_id or onion_host")
    unique_edges = {}
    for edge in edges:
        key = (str(edge.get("from_url")), str(edge.get("to_url")), edge.get("kind"))
        unique_edges.setdefault(key, edge)
    edges = list(unique_edges.values())[:limit]
    doc_id_values = set()
    urls = []
    for edge in edges:
        if edge.get("from_document_id"):
            doc_id_values.add(edge["from_document_id"])
        if edge.get("to_document_id"):
            doc_id_values.add(edge["to_document_id"])
        for value in (edge.get("from_url"), edge.get("to_url")):
            if value and value not in urls:
                urls.append(value)
    nodes: List[Dict[str, Any]] = []
    seen_urls = set()
    docs_by_id = {}
    if doc_id_values:
        for doc in ctx.repository.collection.find({"_id": {"$in": list(doc_id_values)}}, {"url": 1, "title": 1, "status": 1, "onion_host": 1}):
            docs_by_id[str(doc["_id"])] = doc
            seen_urls.add(doc.get("url"))
    for doc_id, doc in docs_by_id.items():
        nodes.append({"id": doc_id, "url": doc.get("url"), "title": doc.get("title"), "status": doc.get("status"), "onion_host": doc.get("onion_host")})
    for url in urls:
        if url in seen_urls:
            continue
        seen_urls.add(url)
        nodes.append({"id": url, "url": url, "title": None, "status": None, "onion_host": None})
    return {
        "nodes": nodes,
        "edges": [
            {
                "source": jsonable(edge.get("from_document_id")) or edge.get("from_url"),
                "target": jsonable(edge.get("to_document_id")) or edge.get("to_url"),
                "from_url": edge.get("from_url"),
                "to_url": edge.get("to_url"),
                "kind": edge.get("kind"),
                "anchor_text": edge.get("anchor_text") or "",
                "is_followed": bool(edge.get("is_followed")),
                "reason": edge.get("reason") or "",
            }
            for edge in edges
        ],
        "node_count": len(nodes),
        "edge_count": len(edges),
    }


def _tool_submit_seed(ctx, token, args):
    urls = args.get("urls")
    if isinstance(urls, str):
        urls = [urls]
    if not isinstance(urls, list) or not urls:
        raise ValidationError("urls must be a non-empty list of onion URLs")
    raw_policy = args.get("policy") if isinstance(args.get("policy"), dict) else {}
    policy = CrawlPolicy.from_dict(raw_policy)
    if policy.follow_clearnet:
        raise ValidationError("Clearnet crawling is not available; keep follow_clearnet false")
    errors = policy.validate()
    if errors:
        raise ValidationError("Invalid policy: " + "; ".join(errors))
    batch_id = ctx.seed_service.commit(
        "\n".join(str(url) for url in urls[:200000]),
        label=str(args.get("label") or "")[:160],
        labels=normalize_labels(args.get("labels")),
        policy=policy,
        preset=str(args.get("preset") or "custom")[:40],
        source="mcp",
        submitted_by=_actor(token),
        priority=str(args.get("priority") or "normal"),
    )
    return {"batch_id": batch_id, "watcher": f"/dashboard/jobs/{batch_id}"}


def _tool_get_job_status(ctx, token, args):
    batch_id = str(args.get("batch_id") or "")
    if not batch_id:
        raise ValidationError("batch_id is required")
    snapshot = ctx.job_service.snapshot(batch_id)
    if snapshot is None:
        raise ValidationError("Batch not found")
    return _compact_snapshot(snapshot)


def _control_tool(action: str):
    def handler(ctx, token, args):
        batch_id = str(args.get("batch_id") or "")
        if not batch_id:
            raise ValidationError("batch_id is required")
        ok, message = getattr(ctx.job_service, action)(batch_id)
        return {"ok": bool(ok), "message": message}

    return handler


def _tool_run_scanner(ctx, token, args):
    doc = _doc_or_none(ctx, args)
    if doc is None:
        raise ValidationError("Document not found")
    scan = str(args.get("scan") or "all").lower()
    if scan not in ("subjects", "exif", "all"):
        raise ValidationError("scan must be subjects, exif or all")
    result: Dict[str, Any] = {"document_id": str(doc["_id"]), "scan": scan}
    if scan in ("subjects", "all"):
        result["subjects_job"] = ctx.detection_service.enqueue_subject_detection(str(doc["_id"]))
    if scan in ("exif", "all"):
        result["exif_queued"] = ctx.detection_service.enqueue_exif_detection(str(doc["_id"]), doc.get("images") or [])
    return result


def _tool_schedule_recrawl(ctx, token, args):
    try:
        interval = max(1, min(int(args.get("interval_minutes") or 1440), 525600))
    except (TypeError, ValueError):
        raise ValidationError("interval_minutes must be an integer")
    watchlist_id = args.get("watchlist_id")
    if watchlist_id:
        from application.repositories.seed_batch_repository import to_object_id
        from application.services.scheduler_service import next_run_time

        oid = to_object_id(watchlist_id)
        watchlist = ctx.database["watchlists"].find_one({"_id": oid}) if oid else None
        if watchlist is None:
            raise ValidationError("Watchlist not found")
        now = datetime.utcnow()
        ctx.database["watchlists"].update_one(
            {"_id": watchlist["_id"]},
            {"$set": {"interval_minutes": interval, "enabled": True, "next_run_at": next_run_time(now, interval), "updated_at": now}},
        )
        return {"watchlist_id": str(watchlist["_id"]), "name": watchlist.get("name"), "interval_minutes": interval, "enabled": True}
    urls = args.get("urls") or args.get("targets") or ""
    if isinstance(urls, list):
        urls = "\n".join(str(url) for url in urls)
    if not str(urls).strip():
        raise ValidationError("Provide urls or watchlist_id")
    watchlist_id = ctx.watch_service.create(
        str(args.get("name") or "MCP watchlist"),
        args.get("labels") or "",
        str(urls),
        interval,
        enabled=True,
        created_by=_actor(token),
    )
    return {"watchlist_id": watchlist_id, "interval_minutes": interval, "enabled": True}


def _tool_watch_job(ctx, token, args):
    batch_id = str(args.get("batch_id") or "")
    if not batch_id:
        raise ValidationError("batch_id is required")
    try:
        timeout = max(0, min(int(args.get("timeout_seconds") or 15), 60))
    except (TypeError, ValueError):
        timeout = 15
    terminal = ("completed", "failed", "cancelled", "budget_exhausted")
    started = time.monotonic()
    snapshot = None
    while True:
        snapshot = ctx.job_service.snapshot(batch_id)
        if snapshot is None:
            raise ValidationError("Batch not found")
        if snapshot.get("status") in terminal or (time.monotonic() - started) >= timeout:
            break
        time.sleep(1.0)
    payload = _compact_snapshot(snapshot)
    payload["stopped"] = snapshot.get("status") in terminal
    payload["waited_seconds"] = round(time.monotonic() - started, 1)
    return payload


_DOC_ID_SCHEMA = {"type": "string", "description": "24-hex document id (or pass url instead)"}
_BATCH_ID_SCHEMA = {"type": "string", "description": "24-hex crawl batch id"}

TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "search_index",
        "description": "Full-text search over the crawled onion index with optional filters (alive, label, batch, since days, max depth).",
        "scope": "read",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "page": {"type": "integer", "minimum": 1},
                "per_page": {"type": "integer", "minimum": 1, "maximum": 50},
                "status": {"type": "string", "enum": ["alive"]},
                "label": {"type": "string"},
                "batch": {"type": "string", "description": "seed batch id"},
                "since": {"type": "integer", "description": "captured in the last N days"},
                "depth": {"type": "integer", "description": "maximum crawl depth"},
            },
        },
        "handler": _tool_search_index,
    },
    {
        "name": "get_document",
        "description": "Document metadata, provenance and deterministic OSINT enrichment for one document (by id or url).",
        "scope": "read",
        "inputSchema": {"type": "object", "properties": {"document_id": _DOC_ID_SCHEMA, "url": {"type": "string"}}},
        "handler": _tool_get_document,
    },
    {
        "name": "get_screenshot",
        "description": "Return the captured screenshot of a document as an image content block.",
        "scope": "read",
        "inputSchema": {"type": "object", "properties": {"document_id": _DOC_ID_SCHEMA, "url": {"type": "string"}}},
        "handler": _tool_get_screenshot,
    },
    {
        "name": "list_directory",
        "description": "Browse the crawled pages (alive only by default), newest first.",
        "scope": "read",
        "inputSchema": {
            "type": "object",
            "properties": {"page": {"type": "integer", "minimum": 1}, "per_page": {"type": "integer", "maximum": 50}, "alive": {"type": "boolean"}},
        },
        "handler": _tool_list_directory,
    },
    {
        "name": "get_stats",
        "description": "Index statistics: document totals, services, last crawl, batches and watchlists.",
        "scope": "read",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": _tool_get_stats,
    },
    {
        "name": "get_document_links",
        "description": "Extracted links plus inbound and outbound provenance edges for a document.",
        "scope": "read",
        "inputSchema": {"type": "object", "properties": {"document_id": _DOC_ID_SCHEMA, "url": {"type": "string"}}},
        "handler": _tool_get_document_links,
    },
    {
        "name": "get_subjects",
        "description": "NLP subjects and EXIF metadata stored on a document.",
        "scope": "read",
        "inputSchema": {"type": "object", "properties": {"document_id": _DOC_ID_SCHEMA, "url": {"type": "string"}}},
        "handler": _tool_get_subjects,
    },
    {
        "name": "get_provenance",
        "description": "Provenance for a document: discovery type, parent chain, batch, and edges.",
        "scope": "read",
        "inputSchema": {"type": "object", "properties": {"document_id": _DOC_ID_SCHEMA, "url": {"type": "string"}}},
        "handler": _tool_get_provenance,
    },
    {
        "name": "get_osint_profile",
        "description": "Cross-document OSINT profile for an onion host/URL, e-mail, wallet address, messenger handle or text: aggregated contacts, wallets, related onion hosts and document citations. Deterministic extraction only (no LLM).",
        "scope": "read",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {"query": {"type": "string"}, "max_documents": {"type": "integer", "maximum": 200}},
        },
        "handler": _tool_get_osint_profile,
    },
    {
        "name": "export_document_json",
        "description": "Full document JSON export (raw HTML optional via include_html).",
        "scope": "read",
        "inputSchema": {
            "type": "object",
            "properties": {"document_id": _DOC_ID_SCHEMA, "url": {"type": "string"}, "include_html": {"type": "boolean"}},
        },
        "handler": _tool_export_document_json,
    },
    {
        "name": "get_relationship_graph",
        "description": "Nodes and edges of the provenance/link graph around a document, batch or onion host.",
        "scope": "read",
        "inputSchema": {
            "type": "object",
            "properties": {"document_id": {"type": "string"}, "batch_id": {"type": "string"}, "onion_host": {"type": "string"}, "limit": {"type": "integer", "maximum": 200}},
        },
        "handler": _tool_get_relationship_graph,
    },
    {
        "name": "submit_seed",
        "description": "Create a seed crawl batch from onion URLs (source=mcp). Supports label, labels, preset, policy overrides and priority.",
        "scope": "submit",
        "inputSchema": {
            "type": "object",
            "required": ["urls"],
            "properties": {
                "urls": {"type": "array", "items": {"type": "string"}},
                "label": {"type": "string"},
                "labels": {"type": ["string", "array"]},
                "preset": {"type": "string"},
                "policy": {"type": "object"},
                "priority": {"type": "string", "enum": ["normal", "high"]},
            },
        },
        "handler": _tool_submit_seed,
    },
    {
        "name": "get_job_status",
        "description": "Compact status of a crawl batch: progress, stats, depth histogram, hosts, errors.",
        "scope": "read",
        "inputSchema": {"type": "object", "required": ["batch_id"], "properties": {"batch_id": _BATCH_ID_SCHEMA}},
        "handler": _tool_get_job_status,
    },
    {
        "name": "cancel_job",
        "description": "Cancel a queued/running/paused crawl batch.",
        "scope": "admin",
        "inputSchema": {"type": "object", "required": ["batch_id"], "properties": {"batch_id": _BATCH_ID_SCHEMA}},
        "handler": _control_tool("cancel"),
    },
    {
        "name": "pause_job",
        "description": "Pause a crawl batch.",
        "scope": "admin",
        "inputSchema": {"type": "object", "required": ["batch_id"], "properties": {"batch_id": _BATCH_ID_SCHEMA}},
        "handler": _control_tool("pause"),
    },
    {
        "name": "resume_job",
        "description": "Resume a paused crawl batch.",
        "scope": "admin",
        "inputSchema": {"type": "object", "required": ["batch_id"], "properties": {"batch_id": _BATCH_ID_SCHEMA}},
        "handler": _control_tool("resume"),
    },
    {
        "name": "retry_job",
        "description": "Requeue failed/skipped/cancelled pages of a terminal batch.",
        "scope": "admin",
        "inputSchema": {"type": "object", "required": ["batch_id"], "properties": {"batch_id": _BATCH_ID_SCHEMA}},
        "handler": _control_tool("retry"),
    },
    {
        "name": "run_scanner",
        "description": "Enqueue the NLP subject and/or EXIF detector for a document.",
        "scope": "admin",
        "inputSchema": {
            "type": "object",
            "required": ["document_id"],
            "properties": {"document_id": _DOC_ID_SCHEMA, "scan": {"type": "string", "enum": ["subjects", "exif", "all"]}},
        },
        "handler": _tool_run_scanner,
    },
    {
        "name": "schedule_recrawl",
        "description": "Create a watchlist (or update an existing watchlist's interval) so the URLs are re-crawled on a schedule.",
        "scope": "submit",
        "inputSchema": {
            "type": "object",
            "properties": {
                "urls": {"type": "array", "items": {"type": "string"}},
                "watchlist_id": {"type": "string"},
                "interval_minutes": {"type": "integer", "minimum": 1},
                "name": {"type": "string"},
                "labels": {"type": ["string", "array"]},
            },
        },
        "handler": _tool_schedule_recrawl,
    },
    {
        "name": "watch_job",
        "description": "Poll a crawl batch until it reaches a terminal status or the timeout expires; returns progress and structured errors.",
        "scope": "read",
        "inputSchema": {
            "type": "object",
            "required": ["batch_id"],
            "properties": {"batch_id": _BATCH_ID_SCHEMA, "timeout_seconds": {"type": "integer", "minimum": 0, "maximum": 60}},
        },
        "handler": _tool_watch_job,
    },
]

_TOOLS_BY_NAME = {definition["name"]: definition for definition in TOOL_DEFINITIONS}


def tool_schemas() -> List[Dict[str, Any]]:
    """MCP tools/list payload (schemas only)."""
    return [
        {"name": definition["name"], "description": definition["description"], "inputSchema": definition["inputSchema"]}
        for definition in TOOL_DEFINITIONS
    ]


def resource_templates() -> List[Dict[str, Any]]:
    """MCP resources/templates/list payload."""
    return [
        {"uriTemplate": "poopak://documents/{id}", "name": "Document JSON", "description": "Document metadata, provenance and enrichment", "mimeType": "application/json"},
        {"uriTemplate": "poopak://documents/{id}/screenshot", "name": "Document screenshot", "description": "Captured PNG screenshot", "mimeType": "image/png"},
        {"uriTemplate": "poopak://batches/{id}/events", "name": "Batch events", "description": "Recent live events and log tail of a crawl batch", "mimeType": "application/json"},
    ]


def call_tool(ctx, token: Dict[str, Any], name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Dispatch a tools/call request: scope check, handler, result wrapping."""
    definition = _TOOLS_BY_NAME.get(name)
    if definition is None:
        raise JsonRpcError(-32602, f"Unknown tool: {name}")
    if definition["scope"] not in (token.get("scopes") or []):
        return _error_result(f"Token lacks the '{definition['scope']}' scope required for '{name}'")
    try:
        value = definition["handler"](ctx, token, arguments or {})
    except ValidationError as exc:
        return _error_result(str(exc))
    except JsonRpcError:
        raise
    except Exception as exc:
        logger.exception(f"MCP tool {name} failed: {exc}")
        return _error_result(f"{type(exc).__name__}: {exc}")
    if isinstance(value, dict) and "content" in value and "isError" in value:
        return value
    return _tool_result(value)


def read_resource(ctx, uri: str) -> Dict[str, Any]:
    """Read an MCP resource URI (document, screenshot, batch events)."""
    if not isinstance(uri, str) or not uri.startswith("poopak://"):
        raise JsonRpcError(-32602, "Unsupported resource URI")
    parts = [part for part in uri[len("poopak://"):].split("/") if part]
    if parts and parts[0] == "documents" and len(parts) == 2:
        doc = _doc_or_none(ctx, {"document_id": parts[1]}) or _doc_or_none(ctx, {"url": parts[1]})
        if doc is None:
            raise JsonRpcError(-32002, "Resource not found")
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": _json_text(_document_payload(ctx, doc))}]}
    if parts and parts[0] == "documents" and len(parts) == 3 and parts[2] == "screenshot":
        doc = _doc_or_none(ctx, {"document_id": parts[1]})
        if doc is None or not doc.get("capture_id"):
            raise JsonRpcError(-32002, "Resource not found")
        path = screenshot_path(ctx.settings, doc.get("capture_id"))
        if path is None or not os.path.isfile(path):
            raise JsonRpcError(-32002, "Resource not found")
        if os.path.getsize(path) > MAX_SCREENSHOT_BYTES:
            raise JsonRpcError(-32002, "Screenshot is larger than 5 MB")
        with open(path, "rb") as handle:
            data = handle.read()
        return {"contents": [{"uri": uri, "mimeType": "image/png", "blob": base64.b64encode(data).decode("ascii")}]}
    if parts and parts[0] == "batches" and len(parts) == 3 and parts[2] == "events":
        snapshot = ctx.job_service.snapshot(parts[1])
        if snapshot is None:
            raise JsonRpcError(-32002, "Resource not found")
        _, events = ctx.events.read_events(str(parts[1]), "0-0", count=500)
        payload = {
            "batch_id": parts[1],
            "status": snapshot.get("status"),
            "progress": snapshot.get("progress"),
            "stats": snapshot.get("stats"),
            "errors": snapshot.get("errors"),
            "events": events[-100:],
            "log": (snapshot.get("log") or [])[:20],
        }
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": _json_text(payload)}]}
    raise JsonRpcError(-32002, "Resource not found")
