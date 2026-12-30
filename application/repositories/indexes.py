"""
MongoDB indexes for the crawl engine.

Called at web startup and before the crawler worker starts, so a fresh
deployment and an existing one converge on the same schema. Index creation is
idempotent and failures are logged, never fatal — the crawler keeps running on
a collection without an index, just slower.
"""

import logging
from typing import Dict, Iterable, List, Tuple

from pymongo import ASCENDING, DESCENDING

from application.crawler.url_policy import UrlKind, classify_url

logger = logging.getLogger(__name__)


def _single(documents, keys: List[Tuple], name: str, unique: bool = False) -> None:
    try:
        documents.create_index(keys, name=name, unique=unique)
    except Exception as exc:
        logger.warning(f"Could not create index {name}: {exc}")


def _existing_names(documents) -> Iterable[str]:
    try:
        return set(documents.index_information().keys())
    except Exception as exc:
        logger.warning(f"Could not read index list: {exc}")
        return set()


def ensure_crawl_indexes(database) -> None:
    """
    Create every index the crawl engine relies on.

    Args:
        database: MongoDB database instance
    """
    documents = database["documents"]
    names = _existing_names(documents)

    # A unique index on url stops concurrent workers from both inserting the
    # same page. Legacy data may already contain duplicates, so fall back to a
    # plain lookup index in that case.
    if "crawl_url_unique" not in names:
        try:
            documents.create_index([("url", ASCENDING)], name="crawl_url_unique", unique=True)
        except Exception as exc:
            logger.warning(f"Unique url index unavailable ({exc}); using a plain index")
            if "crawl_url_lookup" not in names:
                _single(documents, [("url", ASCENDING)], "crawl_url_lookup")
    for keys, name in (
        ([("onion_host", ASCENDING)], "crawl_onion_host"),
        ([("seed_batch_id", ASCENDING)], "crawl_seed_batch"),
        ([("seen_time", DESCENDING)], "crawl_seen_time"),
        ([("first_discovered.parent_document_id", ASCENDING)], "crawl_parent_discovery"),
        ([("content_hash", ASCENDING)], "crawl_content_hash"),
        ([("status", ASCENDING)], "crawl_status"),
        ([("enrichment.emails", ASCENDING)], "crawl_enrichment_emails"),
        ([("enrichment.wallets.btc", ASCENDING)], "crawl_enrichment_btc"),
        ([("enrichment.wallets.eth", ASCENDING)], "crawl_enrichment_eth"),
        ([("enrichment.wallets.monero", ASCENDING)], "crawl_enrichment_xmr"),
        ([("enrichment.wallets.nano", ASCENDING)], "crawl_enrichment_nano"),
        ([("enrichment.telegram", ASCENDING)], "crawl_enrichment_telegram"),
        ([("enrichment.onion_mentions", ASCENDING)], "crawl_enrichment_onions"),
    ):
        if name not in names:
            _single(documents, keys, name)

    jobs = database["crawl_jobs"]
    names = _existing_names(jobs)
    for keys, name in (
        ([("batch_id", ASCENDING), ("status", ASCENDING), ("priority", ASCENDING), ("depth", ASCENDING), ("_id", ASCENDING)], "crawl_claim"),
        ([("batch_id", ASCENDING), ("onion_host", ASCENDING), ("status", ASCENDING)], "crawl_host_skip"),
        ([("batch_id", ASCENDING), ("status", ASCENDING), ("finished_at", DESCENDING)], "crawl_recent"),
        ([("batch_id", ASCENDING), ("status", ASCENDING)], "crawl_batch_status"),
        ([("dead_letter", ASCENDING), ("finished_at", DESCENDING)], "crawl_dead_letter"),
    ):
        if name not in names:
            _single(jobs, keys, name)

    batches = database["seed_batches"]
    names = _existing_names(batches)
    for keys, name in (
        ([("status", ASCENDING), ("updated_at", DESCENDING)], "batch_status"),
        ([("created_at", DESCENDING)], "batch_created"),
    ):
        if name not in names:
            _single(batches, keys, name)

    hosts = database["crawl_hosts"]
    names = _existing_names(hosts)
    if "host_unique" not in names:
        _single(hosts, [("batch_id", ASCENDING), ("host", ASCENDING)], "host_unique", unique=True)
    if "host_done" not in names:
        _single(hosts, [("batch_id", ASCENDING), ("done", DESCENDING)], "host_done")

    edges = database["edges"]
    names = _existing_names(edges)
    for keys, name in (
        ([("from_document_id", ASCENDING)], "edge_from"),
        ([("to_document_id", ASCENDING)], "edge_to"),
        ([("to_url", ASCENDING)], "edge_to_url"),
        ([("batch_id", ASCENDING)], "edge_batch"),
    ):
        if name not in names:
            _single(edges, keys, name)

    schedules = database["crawl_schedules"]
    names = _existing_names(schedules)
    for keys, name in (
        ([("enabled", ASCENDING), ("next_run_at", ASCENDING)], "schedule_due"),
        ([("created_at", DESCENDING)], "schedule_created"),
    ):
        if name not in names:
            _single(schedules, keys, name)

    watchlists = database["watchlists"]
    names = _existing_names(watchlists)
    for keys, name in (
        ([("enabled", ASCENDING), ("next_run_at", ASCENDING)], "watch_due"),
        ([("created_at", DESCENDING)], "watch_created"),
    ):
        if name not in names:
            _single(watchlists, keys, name)

    watch_state = database["watch_state"]
    names = _existing_names(watch_state)
    if "watch_state_key" not in names:
        _single(watch_state, [("watchlist_id", ASCENDING), ("url", ASCENDING)], "watch_state_key", unique=True)

    api_tokens = database["api_tokens"]
    names = _existing_names(api_tokens)
    if "api_token_hash" not in names:
        _single(api_tokens, [("token_hash", ASCENDING)], "api_token_hash", unique=True)
    if "api_token_created" not in names:
        _single(api_tokens, [("created_at", DESCENDING)], "api_token_created")

    share_tokens = database["share_tokens"]
    names = _existing_names(share_tokens)
    if "share_token_hash" not in names:
        _single(share_tokens, [("token_hash", ASCENDING)], "share_token_hash", unique=True)
    if "share_batch" not in names:
        _single(share_tokens, [("batch_id", ASCENDING), ("created_at", DESCENDING)], "share_batch")
    if "share_expiry_ttl" not in names:
        try:
            share_tokens.create_index([("expires_at", ASCENDING)], name="share_expiry_ttl", expireAfterSeconds=0)
        except Exception as exc:
            logger.warning(f"Could not create share_expiry_ttl index: {exc}")

    saved_searches = database["saved_searches"]
    names = _existing_names(saved_searches)
    if "saved_search_key" not in names:
        _single(saved_searches, [("user_id", ASCENDING), ("name_key", ASCENDING)], "saved_search_key", unique=True)

    watch_events = database["watch_events"]
    names = _existing_names(watch_events)
    for keys, name in (
        ([("watchlist_id", ASCENDING), ("detected_at", DESCENDING)], "watch_event_watchlist"),
        ([("detected_at", DESCENDING)], "watch_event_recent"),
    ):
        if name not in names:
            _single(watch_events, keys, name)


def backfill_schedule_name_keys(database, limit: int = 2000) -> int:
    """
    Fill ``name_key`` on schedules created before duplicate-name checks existed.

    Args:
        database: MongoDB database instance
        limit: Maximum number of schedules to touch

    Returns:
        Number of schedules updated
    """
    schedules = database["crawl_schedules"]
    updated = 0
    try:
        cursor = schedules.find({"name_key": {"$exists": False}}, {"name": 1}).limit(limit)
        for doc in cursor:
            name_key = (doc.get("name") or "").strip().lower()
            if not name_key:
                continue
            schedules.update_one({"_id": doc["_id"]}, {"$set": {"name_key": name_key}})
            updated += 1
    except Exception as exc:
        logger.warning(f"Schedule name_key backfill stopped: {exc}")
    if updated:
        logger.info(f"Backfilled name_key on {updated} schedule(s)")
    return updated


def backfill_document_provenance(database, limit: int = 5000) -> int:
    """
    Fill ``onion_host`` on documents crawled before provenance existed.

    Args:
        database: MongoDB database instance
        limit: Maximum number of documents to touch in this run

    Returns:
        Number of documents updated
    """
    documents = database["documents"]
    updated = 0
    try:
        cursor = documents.find(
            {"onion_host": {"$exists": False}, "url": {"$type": "string"}},
            {"url": 1},
        ).limit(limit)
        for doc in cursor:
            info = classify_url(doc.get("url", ""))
            if info.kind == UrlKind.ONION:
                documents.update_one({"_id": doc["_id"]}, {"$set": {"onion_host": info.onion_host}})
                updated += 1
    except Exception as exc:
        logger.warning(f"Provenance backfill stopped: {exc}")
    if updated:
        logger.info(f"Backfilled onion_host on {updated} legacy documents")
    return updated
