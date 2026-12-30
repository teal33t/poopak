"""
Deterministic OSINT enrichment.

Extracts contact, social and wallet entities from crawled documents without any
external LLM: e-mails, cryptocurrency addresses, PGP fingerprints, social
profiles and messenger handles (Telegram, Matrix) and onion hosts mentioned on
the page. Stored on each document under ``enrichment`` and aggregated
cross-document by ``EnrichmentService.osint_profile()``.
"""

import logging
import re
from collections import Counter
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from application.crawler.url_policy import UrlKind, classify_url, extract_onion_hosts
from application.utils.exceptions import ValidationError

logger = logging.getLogger(__name__)

ENRICHMENT_VERSION = 1

# Hostname (without www) -> platform label.
SOCIAL_HOSTS = {
    "twitter.com": "twitter",
    "x.com": "twitter",
    "mobile.twitter.com": "twitter",
    "facebook.com": "facebook",
    "m.facebook.com": "facebook",
    "instagram.com": "instagram",
    "github.com": "github",
    "gitlab.com": "gitlab",
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "reddit.com": "reddit",
    "t.me": "telegram",
    "telegram.me": "telegram",
    "telegram.dog": "telegram",
    "matrix.to": "matrix",
    "keybase.io": "keybase",
    "medium.com": "medium",
    "linkedin.com": "linkedin",
    "tiktok.com": "tiktok",
    "mastodon.social": "mastodon",
}

MATRIX_ID_RE = re.compile(r"@[a-z0-9._=\-/]+:[a-z0-9.-]+\.[a-z]{2,}", re.IGNORECASE)
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
PGP_FINGERPRINT_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{40}(?![0-9A-Fa-f])")
BTC_VALUE_RE = re.compile(r"^(?:[13][a-km-zA-HJ-NP-Z1-9]{25,34}|bc1[a-zA-HJ-NP-Z0-9]{20,62})$")
ETH_VALUE_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
XMR_VALUE_RE = re.compile(r"^4[0-9AB][1-9A-HJ-NP-Za-km-z]{93}$")
NANO_VALUE_RE = re.compile(r"^(?:nano|xrb)_[13][13-9a-km-uw-z]{59}$")

MAX_ITEMS = 200


def _clean(values: Optional[Iterable[Any]]) -> List[str]:
    result: List[str] = []
    for value in values or []:
        text = str(value or "").strip()
        if text and text not in result:
            result.append(text)
        if len(result) >= MAX_ITEMS:
            break
    return result


def _handle_from_url(platform: str, url: str) -> str:
    """Extract a profile/chat handle from a social URL."""
    try:
        segments = [part for part in (urlsplit(url).path or "").split("/") if part]
    except ValueError:
        return ""
    if not segments:
        return ""
    # t.me/s/<channel> is the web preview of a channel.
    if platform == "telegram" and segments[0] == "s" and len(segments) > 1:
        segments = segments[1:]
    if platform == "matrix":
        return segments[-1][:80]
    handle = segments[0]
    if handle.startswith("+") and platform == "telegram":
        return ""  # invite links are join codes, not handles
    return handle[:80]


def enrichment_from_fields(
    emails: Optional[Iterable[Any]] = None,
    addresses: Optional[Dict[str, Any]] = None,
    pgp: Optional[Iterable[Any]] = None,
    links: Optional[Iterable[Dict[str, Any]]] = None,
    body: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Build an enrichment dictionary from extracted page fields.

    Args:
        emails: Extracted e-mail addresses
        addresses: {"btc": [...], "eth": [...], "monero": [...], "nano": [...]}
        pgp: Armored PGP public key blocks
        links: Extracted link dictionaries (with "url")
        body: Visible page text

    Returns:
        Plain dictionary suitable for storing on a document
    """
    addresses = addresses or {}
    clean_emails = _clean(email.lower() for email in (emails or []) if email and EMAIL_RE.match(str(email).strip()))
    wallets = {
        "btc": _clean(addresses.get("btc") or []),
        "eth": _clean(value.lower() for value in (addresses.get("eth") or [])),
        "monero": _clean(addresses.get("monero") or []),
        "nano": _clean(addresses.get("nano") or []),
    }

    social: List[Dict[str, str]] = []
    seen_profiles = set()
    for link in links or []:
        if not isinstance(link, dict):
            continue
        url = str(link.get("url") or "").strip()
        if not url:
            continue
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            continue
        host = host[4:] if host.startswith("www.") else host
        platform = SOCIAL_HOSTS.get(host)
        if not platform:
            continue
        handle = _handle_from_url(platform, url)
        key = (platform, handle.lower())
        if key in seen_profiles:
            continue
        seen_profiles.add(key)
        social.append({"platform": platform, "handle": handle, "url": url[:300]})
        if len(social) >= MAX_ITEMS:
            break
    telegram = [entry["handle"] for entry in social if entry["platform"] == "telegram" and entry["handle"]]

    matrix: List[str] = []
    for match in MATRIX_ID_RE.findall(body or ""):
        candidate = match.strip().lower()
        if candidate not in matrix:
            matrix.append(candidate)
        if len(matrix) >= 50:
            break

    pgp_blocks = list(pgp or [])
    fingerprints: List[str] = []
    for block in pgp_blocks[:50]:
        for match in PGP_FINGERPRINT_RE.findall(str(block)):
            upper = match.upper()
            if upper not in fingerprints:
                fingerprints.append(upper)
        if len(fingerprints) >= 50:
            break

    onion_mentions = extract_onion_hosts(body or "")[:MAX_ITEMS]

    return {
        "version": ENRICHMENT_VERSION,
        "emails": clean_emails,
        "wallets": wallets,
        "social": social,
        "telegram": _clean(telegram),
        "matrix": matrix,
        "pgp": {"count": len(pgp_blocks), "fingerprints": fingerprints},
        "onion_mentions": onion_mentions,
    }


def _iso(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        naive = value.replace(tzinfo=None) if value.tzinfo else value
        return naive.isoformat(timespec="seconds") + "Z"
    if isinstance(value, str) and value:
        return value
    return None


class EnrichmentService:
    """Stores deterministic enrichment on documents and builds OSINT profiles."""

    def __init__(self, database):
        self.database = database
        self.documents = database["documents"]

    # ---- document enrichment --------------------------------------------

    def enrich_document(self, doc: Dict[str, Any]) -> Dict[str, Any]:
        """Compute enrichment for a document that has not been enriched yet."""
        return enrichment_from_fields(
            doc.get("emails"), doc.get("addresses"), doc.get("pgp"), doc.get("links"), doc.get("body")
        )

    def enrichment_for(self, doc: Dict[str, Any]) -> Dict[str, Any]:
        """Return stored enrichment when current, else compute it on the fly."""
        stored = doc.get("enrichment")
        if isinstance(stored, dict) and stored.get("version") == ENRICHMENT_VERSION:
            return stored
        return self.enrich_document(doc)

    def enrich_and_store(self, doc: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
        """Compute and persist enrichment on the document."""
        if not force and isinstance(doc.get("enrichment"), dict) and doc["enrichment"].get("version") == ENRICHMENT_VERSION:
            return doc["enrichment"]
        enrichment = self.enrich_document(doc)
        self.documents.update_one({"_id": doc["_id"]}, {"$set": {"enrichment": enrichment, "enriched_at": datetime.utcnow()}})
        return enrichment

    def backfill(self, limit: int = 1000) -> int:
        """Enrich up to ``limit`` documents whose enrichment is missing or old."""
        query = {
            "$or": [
                {"enrichment": {"$exists": False}},
                {"enrichment.version": {"$ne": ENRICHMENT_VERSION}},
            ]
        }
        projection = {"body": 1, "emails": 1, "addresses": 1, "pgp": 1, "links": 1}
        updated = 0
        try:
            for doc in self.documents.find(query, projection).limit(limit):
                self.enrich_and_store(doc, force=True)
                updated += 1
        except Exception as exc:
            logger.warning(f"Enrichment backfill stopped after {updated} documents: {exc}")
        if updated:
            logger.info(f"Enriched {updated} document(s)")
        return updated

    # ---- OSINT profile ---------------------------------------------------

    def _find(self, query: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
        projection = {"body": 1, "emails": 1, "addresses": 1, "pgp": 1, "links": 1, "enrichment": 1,
                      "url": 1, "title": 1, "status": 1, "onion_host": 1, "seen_time": 1, "labels": 1, "depth": 1}
        return list(self.documents.find(query, projection).sort("seen_time", -1).limit(limit))

    def osint_profile(self, query: str, max_documents: int = 60) -> Dict[str, Any]:
        """
        Cross-document profile for an indicator (onion host/URL, e-mail, wallet,
        Telegram handle or arbitrary text).

        Aggregates contacts and wallets found on every matching document and
        returns document citations.
        """
        raw = (query or "").strip()
        if not raw:
            raise ValidationError("query is required")
        lowered = raw.lower()
        max_documents = max(1, min(int(max_documents or 60), 200))
        match_type = "text"
        docs: List[Dict[str, Any]] = []

        if "://" in raw or lowered.endswith(".onion") or "/" in raw and ".onion" in lowered:
            info = classify_url(raw)
            if info.kind == UrlKind.ONION and info.onion_host:
                match_type = "onion"
                host = info.onion_host
                docs = self._find(
                    {
                        "$or": [
                            {"onion_host": host},
                            {"url": {"$regex": f"^{re.escape(raw)}$", "$options": "i"}},
                            {"enrichment.onion_mentions": host},
                        ]
                    },
                    max_documents,
                )
        elif EMAIL_RE.match(raw):
            match_type = "email"
            email = lowered
            docs = self._find(
                {
                    "$or": [
                        {"enrichment.emails": email},
                        {"emails": {"$regex": f"^{re.escape(raw)}$", "$options": "i"}},
                    ]
                },
                max_documents,
            )
        elif ETH_VALUE_RE.match(raw):
            match_type = "wallet_eth"
            docs = self._find({"$or": [{"enrichment.wallets.eth": lowered}, {"addresses.eth": {"$regex": f"^{re.escape(raw)}$", "$options": "i"}}]}, max_documents)
        elif BTC_VALUE_RE.match(raw):
            match_type = "wallet_btc"
            docs = self._find({"$or": [{"enrichment.wallets.btc": raw}, {"addresses.btc": raw}]}, max_documents)
        elif XMR_VALUE_RE.match(raw):
            match_type = "wallet_monero"
            docs = self._find({"$or": [{"enrichment.wallets.monero": raw}, {"addresses.monero": raw}]}, max_documents)
        elif NANO_VALUE_RE.match(lowered):
            match_type = "wallet_nano"
            nano = "nano_" + lowered.split("_", 1)[1]
            docs = self._find({"$or": [{"enrichment.wallets.nano": nano}, {"addresses.nano": nano}]}, max_documents)
        elif lowered.startswith("@") or "t.me/" in lowered or MATRIX_ID_RE.match(raw):
            match_type = "messenger"
            matrix_id = MATRIX_ID_RE.match(raw)
            if matrix_id:
                value = raw.lower()
                docs = self._find({"enrichment.matrix": value}, max_documents)
            else:
                handle = lowered.rstrip("/").split("/")[-1].lstrip("@")
                docs = self._find(
                    {"$or": [{"enrichment.telegram": {"$regex": f"^{re.escape(handle)}$", "$options": "i"}}, {"enrichment.social.handle": {"$regex": f"^{re.escape(handle)}$", "$options": "i"}}]},
                    max_documents,
                )
        if not docs and match_type != "text":
            # Fall back to a text scan when no structured match exists.
            match_type = "text"
        if match_type == "text":
            pattern = re.escape(raw)
            docs = self._find({"$or": [{"body": {"$regex": pattern, "$options": "i"}}, {"title": {"$regex": pattern, "$options": "i"}}]}, max_documents)

        emails: List[str] = []
        wallets: Dict[str, List[str]] = {"btc": [], "eth": [], "monero": [], "nano": []}
        social: Dict[Tuple[str, str], Dict[str, str]] = {}
        telegram: List[str] = []
        matrix: List[str] = []
        fingerprints: List[str] = []
        onion_hosts: List[str] = []
        labels: Counter = Counter()
        first_seen: Optional[datetime] = None
        last_seen: Optional[datetime] = None

        for doc in docs:
            enrichment = self.enrichment_for(doc)
            for email in enrichment.get("emails") or []:
                if email not in emails:
                    emails.append(email)
            for coin in ("btc", "eth", "monero", "nano"):
                for value in (enrichment.get("wallets") or {}).get(coin) or []:
                    if value not in wallets[coin]:
                        wallets[coin].append(value)
            for profile in enrichment.get("social") or []:
                key = (profile.get("platform", ""), str(profile.get("handle", "")).lower())
                if key not in social:
                    social[key] = profile
            for handle in enrichment.get("telegram") or []:
                if handle not in telegram:
                    telegram.append(handle)
            for value in enrichment.get("matrix") or []:
                if value not in matrix:
                    matrix.append(value)
            for value in (enrichment.get("pgp") or {}).get("fingerprints") or []:
                if value not in fingerprints:
                    fingerprints.append(value)
            hosts = enrichment.get("onion_mentions") or []
            doc_host = doc.get("onion_host")
            if doc_host and doc_host not in onion_hosts:
                onion_hosts.append(doc_host)
            for host in hosts:
                if host not in onion_hosts:
                    onion_hosts.append(host)
            for label in doc.get("labels") or []:
                labels[label] += 1
            seen = doc.get("seen_time")
            if isinstance(seen, datetime):
                first_seen = seen if first_seen is None or seen < first_seen else first_seen
                last_seen = seen if last_seen is None or seen > last_seen else last_seen

        summary = []
        for doc in docs[:30]:
            summary.append(
                {
                    "id": str(doc.get("_id")),
                    "url": doc.get("url"),
                    "title": doc.get("title"),
                    "status": doc.get("status"),
                    "onion_host": doc.get("onion_host"),
                    "depth": doc.get("depth"),
                    "seen_time": _iso(doc.get("seen_time")),
                    "labels": doc.get("labels") or [],
                }
            )
        return {
            "query": raw,
            "match_type": match_type,
            "documents_count": len(docs),
            "documents": summary,
            "contacts": {
                "emails": sorted(emails),
                "telegram": sorted(telegram),
                "matrix": sorted(matrix),
                "social": sorted(social.values(), key=lambda item: (item.get("platform", ""), item.get("handle", ""))),
            },
            "wallets": {"btc": sorted(wallets["btc"]), "eth": sorted(wallets["eth"]), "monero": sorted(wallets["monero"]), "nano": sorted(wallets["nano"])},
            "pgp_fingerprints": sorted(fingerprints),
            "onion_hosts": sorted(onion_hosts)[:100],
            "labels": [{"label": label, "documents": count} for label, count in labels.most_common(15)],
            "first_seen": _iso(first_seen),
            "last_seen": _iso(last_seen),
            "method": "deterministic extraction (no LLM)",
        }
