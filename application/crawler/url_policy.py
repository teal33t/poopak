"""
Crawl policy and URL classification.

Defines the CrawlPolicy dataclass (snapshotted on every seed batch), URL
canonicalization and classification (v3 onion, legacy v2, clearnet, malformed)
and the rules deciding whether a discovered URL may be crawled.

Onion v3 addresses are 56 base32 characters followed by ``.onion``. Shorter
addresses are legacy v2 and have been unreachable since Tor 0.4.6, so they are
classified but never crawled.
"""

import posixpath
import re
from dataclasses import asdict, dataclass, fields
from functools import lru_cache
from typing import Any, Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

ONION_V3_LABEL_RE = re.compile(r"^[a-z2-7]{56}$")
# Legacy v2 addresses were 16 base32 characters and are unreachable since
# Tor 0.4.6.
ONION_V2_LABEL_RE = re.compile(r"^[a-z2-7]{16}$")
# Onion hosts mentioned anywhere in text (directory pages, pastes, lists).
ONION_MENTION_RE = re.compile(r"(?<![a-z0-9])([a-z2-7]{56}\.onion)(?![a-z0-9])", re.IGNORECASE)
# Any .onion hostname, used to recognise legacy addresses in seed input.
ONION_HOST_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*\.onion$", re.IGNORECASE)

# Query parameters that only identify a campaign, never a different page.
TRACKING_PARAM_PREFIXES = ("utm_",)
TRACKING_PARAMS = {"fbclid", "gclid", "msclkid", "mc_cid", "mc_eid", "_hsenc", "_hsmi", "ref_src", "ref_url"}

SAFE_PATH_CHARS = "/%:@!$&'()*+,;=~-._"

# File types that cannot hold links worth following. Text-ish types (.txt,
# .xml, .json) stay crawlable because lists of onion addresses are often
# published as plain text.
BINARY_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".ico", ".tif", ".tiff", ".psd",
    ".css", ".map", ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac", ".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv", ".webm",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".iso", ".dmg",
    ".exe", ".dll", ".msi", ".apk", ".deb", ".rpm", ".bin", ".jar", ".torrent",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods",
}


class UrlKind:
    """Classification of a URL."""

    ONION = "onion"
    ONION_V2 = "onion_v2"
    CLEARNET = "clearnet"
    INVALID = "invalid"


class UrlInfo(NamedTuple):
    """Canonical form and classification of a URL."""

    kind: str
    url: str
    netloc: str
    onion_host: str
    reason: str


class UrlDecision(NamedTuple):
    """Whether a URL may be crawled under a policy, and why not if not."""

    allowed: bool
    info: UrlInfo
    reason: str


@dataclass
class CrawlPolicy:
    """
    Crawl rules for one seed batch.

    The defaults are the "coverage" preset: unlimited depth, onion-only, tuned
    to discover as many distinct onion hosts as possible while staying bounded
    by per-host, per-batch and time budgets.
    """

    target_depth: Optional[int] = None
    follow_cross_onion: bool = True
    record_clearnet: bool = True
    follow_clearnet: bool = False
    include_regex: str = ""
    exclude_regex: str = ""
    max_pages_per_host: int = 300
    max_pages_per_batch: int = 0  # 0 = unlimited
    max_duration_hours: int = 72
    max_links_per_page: int = 300
    max_redirect_hops: int = 5
    concurrency_total: int = 12
    concurrency_per_host: int = 2
    per_host_delay_ms: int = 1000
    request_timeout: int = 30
    max_attempts: int = 2
    host_failure_attempts: int = 2
    screenshot_policy: str = "one_per_host"
    js_render: str = "auto"
    recrawl_after_days: int = 30
    inherit_labels: bool = True

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the policy for storage on a seed batch."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "CrawlPolicy":
        """
        Build a policy from stored or submitted values.

        Unknown keys are ignored and values are coerced to the field type, so
        older batches and hand-written API input keep loading.

        Args:
            data: Stored policy mapping (None yields the defaults)

        Returns:
            A CrawlPolicy instance
        """
        policy = cls()
        if not isinstance(data, dict):
            return policy
        specs = {spec.name: spec for spec in fields(cls)}
        for key, value in data.items():
            spec = specs.get(key)
            if spec is None:
                continue
            try:
                if spec.name == "target_depth":
                    if value is None or str(value).strip().lower() in ("", "unlimited", "none"):
                        value = None
                    else:
                        value = int(value)
                elif isinstance(getattr(policy, spec.name), bool):
                    if not isinstance(value, bool):
                        value = str(value).strip().lower() in ("1", "true", "yes", "on")
                elif isinstance(getattr(policy, spec.name), int):
                    value = int(value)
                else:
                    value = str(value).strip()
            except (TypeError, ValueError):
                continue
            setattr(policy, spec.name, value)
        return policy

    def validate(self) -> List[str]:
        """
        Check every field against its allowed range.

        Returns:
            List of human-readable error messages (empty when valid)
        """
        errors: List[str] = []
        for name, (low, high) in POLICY_BOUNDS.items():
            value = getattr(self, name)
            if not low <= value <= high:
                errors.append(f"{name} must be between {low} and {high}")
        if self.target_depth is not None and not 0 <= self.target_depth <= MAX_TARGET_DEPTH:
            errors.append(f"target_depth must be between 0 and {MAX_TARGET_DEPTH} or unlimited")
        if self.concurrency_per_host > self.concurrency_total:
            errors.append("concurrency_per_host cannot exceed concurrency_total")
        if self.screenshot_policy not in SCREENSHOT_POLICIES:
            errors.append(f"screenshot_policy must be one of {', '.join(SCREENSHOT_POLICIES)}")
        if self.js_render not in JS_RENDER_MODES:
            errors.append(f"js_render must be one of {', '.join(JS_RENDER_MODES)}")
        for name in ("include_regex", "exclude_regex"):
            try:
                re.compile(getattr(self, name) or "")
            except re.error as exc:
                errors.append(f"{name} is not a valid regular expression: {exc}")
        return errors


# Upper bounds are deliberately generous: they are safety rails, not tuning
# knobs, so a larger VPS only needs different policy values.
MAX_TARGET_DEPTH = 10
SCREENSHOT_POLICIES = ("one_per_host", "all_live", "off")
JS_RENDER_MODES = ("auto", "always", "off")
POLICY_PRESETS: Dict[str, Dict[str, Any]] = {
    "coverage": {},
    "max_coverage": {
        "max_pages_per_host": 600,
        "max_pages_per_batch": 0,
        "max_duration_hours": 168,
        "concurrency_total": 20,
        "concurrency_per_host": 3,
    },
    "single_page": {"target_depth": 0, "max_pages_per_host": 1, "screenshot_policy": "all_live"},
}
POLICY_BOUNDS: Dict[str, Tuple[int, int]] = {
    "max_pages_per_host": (1, 5000),
    "max_pages_per_batch": (0, 1000000),
    "max_duration_hours": (1, 720),
    "max_links_per_page": (1, 2000),
    "max_redirect_hops": (0, 10),
    "concurrency_total": (1, 64),
    "concurrency_per_host": (1, 32),
    "per_host_delay_ms": (0, 60000),
    "request_timeout": (5, 120),
    "max_attempts": (1, 5),
    "host_failure_attempts": (1, 10),
    "recrawl_after_days": (0, 3650),
}


def policy_from_preset(name: str, **overrides: Any) -> CrawlPolicy:
    """
    Build a policy from a named preset.

    Args:
        name: Preset key in POLICY_PRESETS (unknown names fall back to "coverage")
        **overrides: Field values applied on top of the preset

    Returns:
        A CrawlPolicy instance
    """
    values = dict(POLICY_PRESETS.get(name, {}))
    values.update(overrides)
    return CrawlPolicy.from_dict(values)


@lru_cache(maxsize=256)
def _compile(pattern: str):
    try:
        return re.compile(pattern)
    except re.error:
        return None


def _normalize_path(path: str) -> str:
    """Resolve "." and ".." segments without touching already-clean paths."""
    if not path or "." not in path and "//" not in path:
        return path
    trailing = path.endswith("/")
    normalized = posixpath.normpath(path)
    if normalized == ".":
        normalized = ""
    if trailing and normalized and not normalized.endswith("/"):
        normalized += "/"
    if path.startswith("/") and not normalized.startswith("/"):
        normalized = "/" + normalized
    return normalized


def _is_tracking_param(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith(TRACKING_PARAM_PREFIXES) or lowered in TRACKING_PARAMS


def _clean_query(query: str) -> str:
    """Drop tracking parameters; keep the original string when nothing changes."""
    if not query:
        return ""
    pairs = parse_qsl(query, keep_blank_values=True)
    kept = [(name, value) for name, value in pairs if not _is_tracking_param(name)]
    if len(kept) == len(pairs):
        return query
    return urlencode(kept)


def canonicalize_url(url: str) -> str:
    """
    Normalize a URL so the same page always has the same canonical string.

    Lowercases scheme and host, forces plain HTTP for onion addresses, drops
    credentials, fragments, default ports and tracking parameters, and
    percent-encodes non-ASCII path characters.

    Args:
        url: Raw URL or bare hostname

    Returns:
        Canonical URL, or "" for empty input
    """
    raw = (url or "").strip().strip("\"'<>`")
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "http:" + raw
    try:
        parts = urlsplit(raw)
        if not parts.scheme:
            raw = "http://" + raw
            parts = urlsplit(raw)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            return raw
        path = _normalize_path(parts.path)
        host = (parts.hostname or "").lower().rstrip(".")
        if not host:
            return raw
        try:
            port = parts.port
        except ValueError:
            port = None
        default_port = 443 if scheme == "https" else 80
        if host.endswith(".onion"):
            scheme = "http"
        if ":" in host:
            host = f"[{host}]"
        netloc = host if not port or port == default_port else f"{host}:{port}"
        path = quote(path, safe=SAFE_PATH_CHARS)
        return urlunsplit((scheme, netloc, path, _clean_query(parts.query), ""))
    except ValueError:
        return raw


def onion_host_of(host: str) -> Tuple[str, bool]:
    """
    Extract the v3 onion identity from a hostname.

    Args:
        host: Hostname (lowercase, without port)

    Returns:
        Tuple of (onion host such as "<address>.onion", whether it is valid v3)
    """
    if not host.endswith(".onion"):
        return "", False
    labels = host.split(".")
    address = labels[-2] if len(labels) >= 2 else ""
    return f"{address}.onion", bool(ONION_V3_LABEL_RE.match(address))


def classify_url(url: str) -> UrlInfo:
    """
    Classify a URL and return its canonical form.

    Args:
        url: Raw URL or bare hostname

    Returns:
        UrlInfo with kind, canonical URL, netloc and onion host
    """
    raw = (url or "").strip()
    if not raw:
        return UrlInfo(UrlKind.INVALID, "", "", "", "empty")
    canonical = canonicalize_url(raw)
    try:
        parts = urlsplit(canonical)
    except ValueError:
        return UrlInfo(UrlKind.INVALID, raw, "", "", "malformed")
    if parts.scheme not in ("http", "https"):
        return UrlInfo(UrlKind.INVALID, raw, "", "", "unsupported_scheme")
    host = (parts.hostname or "").lower()
    if not host:
        return UrlInfo(UrlKind.INVALID, raw, "", "", "no_host")
    netloc = parts.netloc.lower()
    if host.endswith(".onion"):
        onion_host, is_v3 = onion_host_of(host)
        if is_v3:
            return UrlInfo(UrlKind.ONION, canonical, netloc, onion_host, "")
        if ONION_V2_LABEL_RE.match(onion_host[: -len(".onion")]):
            return UrlInfo(UrlKind.ONION_V2, canonical, netloc, onion_host, "legacy_v2")
        return UrlInfo(UrlKind.INVALID, raw, netloc, onion_host, "malformed_onion")
    return UrlInfo(UrlKind.CLEARNET, canonical, netloc, "", "clearnet")


def is_binary_url(url: str) -> bool:
    """Return True when the URL path ends with a non-crawlable file extension."""
    path = urlsplit(url).path.lower()
    slash = path.rfind("/")
    name = path[slash + 1 :]
    dot = name.rfind(".")
    return dot > 0 and name[dot:] in BINARY_EXTENSIONS


def evaluate_url(url: str, policy: CrawlPolicy) -> UrlDecision:
    """
    Decide whether a URL may be crawled under a policy.

    Args:
        url: Raw URL or bare hostname
        policy: Crawl policy to apply

    Returns:
        UrlDecision with the allowed flag and a machine-readable reason
    """
    info = classify_url(url)
    if info.kind == UrlKind.INVALID:
        return UrlDecision(False, info, "invalid")
    if info.kind == UrlKind.ONION_V2:
        return UrlDecision(False, info, "legacy_v2")
    if info.kind == UrlKind.CLEARNET and not policy.follow_clearnet:
        return UrlDecision(False, info, "clearnet")
    exclude = _compile(policy.exclude_regex) if policy.exclude_regex else None
    if exclude is not None and exclude.search(info.url):
        return UrlDecision(False, info, "excluded_by_rule")
    include = _compile(policy.include_regex) if policy.include_regex else None
    if include is not None and not include.search(info.url):
        return UrlDecision(False, info, "not_included")
    if is_binary_url(info.url):
        return UrlDecision(False, info, "binary")
    return UrlDecision(True, info, "")


def extract_onion_hosts(text: str) -> List[str]:
    """
    Find onion hosts mentioned anywhere in text.

    Args:
        text: Page text, source or a pasted list

    Returns:
        Lowercase onion hosts in order of first appearance, without duplicates
    """
    hosts: List[str] = []
    for match in ONION_MENTION_RE.finditer(text or ""):
        host = match.group(1).lower()
        if host not in hosts:
            hosts.append(host)
    return hosts


def split_seed_text(text: str) -> List[str]:
    """
    Split pasted or uploaded seed content into candidate URLs.

    Args:
        text: Raw seed content

    Returns:
        Candidate tokens in order of appearance, without duplicates
    """
    tokens: List[str] = []
    for token in re.split(r"[\s,;\"'<>|\[\]{}()]+", text or ""):
        token = token.strip(".,:!?")
        if not token or "." not in token:
            continue
        if token not in tokens:
            tokens.append(token)
    return tokens


def redirect_guard(policy: CrawlPolicy, source_url: str):
    """
    Build the redirect checker used while fetching a page.

    Args:
        policy: Crawl policy of the running batch
        source_url: URL of the page being fetched

    Returns:
        Callable taking a redirect target and returning (allowed, reason)
    """
    source_host = classify_url(source_url).onion_host

    def guard(target_url: str) -> Tuple[bool, str]:
        info = classify_url(target_url)
        if info.kind == UrlKind.INVALID:
            return False, "redirect_invalid_target"
        if info.kind == UrlKind.ONION_V2:
            return False, "redirect_legacy_target"
        if info.kind == UrlKind.CLEARNET and not policy.follow_clearnet:
            return False, "redirect_clearnet"
        if info.kind == UrlKind.ONION and not policy.follow_cross_onion and info.onion_host != source_host:
            return False, "redirect_cross_host"
        exclude = _compile(policy.exclude_regex) if policy.exclude_regex else None
        if exclude is not None and exclude.search(info.url):
            return False, "excluded_by_rule"
        return True, ""

    return guard
