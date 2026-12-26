"""
Search filter helpers shared by the search view, saved searches and the API.

Filters are carried as URL query parameters: ``status`` (alive), ``label``,
``batch`` (seed batch id), ``since`` (days) and ``depth`` (max depth).
"""

import re
from datetime import datetime, timedelta
from typing import Any, Dict, Mapping, Optional

from urllib.parse import urlencode

ALLOWED_FILTER_KEYS = ("status", "label", "batch", "since_days", "depth_max")


def filters_from_args(args: Mapping[str, Any]) -> Dict[str, Any]:
    """
    Parse and sanitize filter values from a query/form mapping.

    Args:
        args: request.args, request.form or an API argument mapping

    Returns:
        Clean filter dictionary (empty keys are omitted)
    """
    filters: Dict[str, Any] = {}
    status = (args.get("status") or "").strip().lower()
    if status == "alive":
        filters["status"] = "alive"
    label = (args.get("label") or "").strip().lower()[:48]
    if label:
        filters["label"] = label
    batch = (args.get("batch") or "").strip()
    if re.fullmatch(r"[0-9a-f]{24}", batch):
        filters["batch"] = batch
    since = (args.get("since") or "").strip()
    if since.isdigit() and int(since) > 0:
        filters["since_days"] = min(int(since), 3650)
    depth = (args.get("depth") or "").strip()
    if depth.isdigit():
        filters["depth_max"] = min(int(depth), 50)
    return filters


def filter_query_params(filters: Mapping[str, Any]) -> Dict[str, str]:
    """URL query parameters representing the filters (empty values omitted)."""
    params: Dict[str, str] = {}
    if filters.get("status"):
        params["status"] = str(filters["status"])
    if filters.get("label"):
        params["label"] = str(filters["label"])
    if filters.get("batch"):
        params["batch"] = str(filters["batch"])
    if filters.get("since_days"):
        params["since"] = str(filters["since_days"])
    if filters.get("depth_max") is not None:
        params["depth"] = str(filters["depth_max"])
    return {key: value for key, value in params.items() if key in ("status", "label", "batch", "since", "depth")}


def filter_query_string(filters: Mapping[str, Any]) -> str:
    """Encoded query string for the filters (empty string when none)."""
    params = filter_query_params(filters)
    return urlencode(params) if params else ""


def describe_filters(filters: Mapping[str, Any]) -> str:
    """Human-readable summary of the active filters."""
    parts = []
    if filters.get("status") == "alive":
        parts.append("alive only")
    if filters.get("label"):
        parts.append(f"label {filters['label']}")
    if filters.get("batch"):
        parts.append(f"batch {str(filters['batch'])[:8]}…")
    if filters.get("since_days"):
        parts.append(f"last {filters['since_days']} days")
    if filters.get("depth_max") is not None:
        parts.append(f"depth ≤ {filters['depth_max']}")
    return " · ".join(parts) if parts else "no filters"

def safe_next_url(value: Any, fallback: str) -> str:
    """
    Return a same-origin relative path from user input, else the fallback.

    Rejects absolute URLs, protocol-relative paths and backslash forms that
    browsers may normalize into another host.
    """
    candidate = str(value or "").strip()
    if not candidate.startswith("/") or candidate.startswith("//"):
        return fallback
    if "\\" in candidate or any(ord(char) < 32 for char in candidate):
        return fallback
    return candidate

def mongo_filter(filters: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Translate search filters into a MongoDB query fragment (None when empty)."""
    clauses: Dict[str, Any] = {}
    if filters.get("status") == "alive":
        clauses["status"] = 200
    if filters.get("label"):
        clauses["labels"] = filters["label"]
    if filters.get("batch"):
        clauses["seed_batch_id"] = filters["batch"]
    if filters.get("depth_max") is not None:
        clauses["depth"] = {"$lte": int(filters["depth_max"]), "$gte": 0}
    if filters.get("since_days"):
        clauses["seen_time"] = {"$gte": datetime.utcnow() - timedelta(days=int(filters["since_days"]))}
    return clauses or None
