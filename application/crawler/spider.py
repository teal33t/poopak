"""
Crawl entry points.

Batches are the one way pages get crawled: ``crawl_with_depth`` and
``CrawlerService.crawl_url`` keep their signatures for callers written against
the old single-URL crawler, but both create a seed batch governed by a
CrawlPolicy snapshot (unlimited depth, onion-only by default).
"""

import logging
from typing import Optional

from application.config.constants import DEFAULT_CRAWL_DEPTH, MAX_CRAWL_DEPTH

logger = logging.getLogger(__name__)


def crawl_with_depth(
    target: str,
    parent: Optional[str],
    depth: int = 0,
    is_onion: bool = True,
    in_scope: bool = False,
    use_proxy: bool = True,
    re_crawl: bool = True,
) -> None:
    """
    Crawl a target URL with specified depth.

    Compatibility wrapper: creates a single-seed batch whose target depth is
    ``depth`` (0 = only the seed page, None semantics unchanged for callers).

    Args:
        target: Target URL to crawl
        parent: Parent document ID (unused, kept for signature compatibility)
        depth: Maximum link depth (0 crawls only the seed page)
        is_onion: Whether the URL is an onion address (policy decides instead)
        in_scope: Ignored by the policy engine
        use_proxy: Ignored, all onion fetches go through Tor
        re_crawl: Seeds are always fetched
    """
    from application.config import settings
    from application.infrastructure.database import get_database
    from application.infrastructure.queue import QueueFactory
    from application.crawler.url_policy import CrawlPolicy
    from application.services.seed_service import SeedService

    policy = CrawlPolicy.from_dict({"target_depth": max(0, int(depth or 0))})
    service = SeedService(get_database(), QueueFactory(settings), settings)
    batch_id = service.commit(
        target,
        label=f"Single URL crawl (depth {depth})",
        policy=policy,
        preset="single_page" if int(depth or 0) == 0 else "custom",
        source="legacy",
    )
    logger.info(f"Single-URL crawl for {target} queued as batch {batch_id} (depth={depth})")
