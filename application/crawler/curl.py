"""
HTTP request module using pycurl.

Fetches pages through the Tor SOCKS proxy. Redirects are followed one hop at a
time so every target is checked before it is requested: the crawler never
leaves the onion network by following a redirect.
"""

import datetime
import io
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import pycurl

from application.config.constants import (
    CONNECTION_TIMEOUT,
    DEFAULT_USER_AGENT,
    HTTP_SERVICE_UNAVAILABLE,
    MAX_CONTENT_BYTES,
    MAX_REDIRECT_HOPS,
    MAX_TRY_COUNT,
    REDIRECT_STATUSES,
    REQUEST_TIMEOUT,
)
from application.crawler.url_policy import UrlKind, classify_url

from .config_crawler import tor_pool_port, tor_pool_url

logger = logging.getLogger(__name__)

# Connecting through Tor rarely needs longer than this; the rest of the budget
# is left to the response itself.
CONNECT_TIMEOUT_CAP = 20
MAX_RECORDED_REDIRECT_CHAIN = 10

_REDIRECT_GUARD = Callable[[str], Tuple[bool, str]]

_CHARSET_HEADER_RE = re.compile(r"charset\s*=\s*\"?([\w\-]+)", re.IGNORECASE)
_CHARSET_META_RE = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?([\w\-]+)", re.IGNORECASE)


@dataclass
class FetchResult:
    """Outcome of fetching one URL, including any redirect chain."""

    url: str
    final_url: str
    status: int = 0
    seen_time: datetime.datetime = field(default_factory=datetime.datetime.utcnow)
    html: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict)
    redirect_chain: List[Dict[str, Any]] = field(default_factory=list)
    redirect_error: Optional[str] = None
    error: Optional[str] = None
    fetch_ms: int = 0
    size_bytes: int = 0
    attempts: int = 0
    truncated: bool = False

    @property
    def redirected(self) -> bool:
        """Whether the request was redirected at least once."""
        return bool(self.redirect_chain)

    @property
    def content_type(self) -> str:
        """Content-Type of the final response, lowercased and without parameters."""
        return self.headers.get("content-type", "").split(";")[0].strip().lower()


@dataclass
class _Response:
    status: int
    body: bytes
    headers: Dict[str, str]
    location: Optional[str]
    truncated: bool


def get_headers() -> List[str]:
    """
    Get HTTP headers for requests.

    Returns:
        List of HTTP header strings including User-Agent and Accept headers
    """
    return [
        "Connection: close",
        f"User-Agent: {DEFAULT_USER_AGENT}",
        "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language: en",
    ]


def onion_only_redirect_guard(target_url: str) -> Tuple[bool, str]:
    """
    Default redirect checker: allow valid onion targets only.

    Args:
        target_url: URL a redirect points to

    Returns:
        Tuple of (allowed, reason); the reason is empty when allowed
    """
    info = classify_url(target_url)
    if info.kind == UrlKind.ONION:
        return True, ""
    if info.kind == UrlKind.CLEARNET:
        return False, "redirect_clearnet"
    return False, "redirect_invalid_target"


def _error_text(exc: pycurl.error) -> str:
    code = exc.args[0] if exc.args else 0
    message = exc.args[1] if len(exc.args) > 1 else str(exc)
    return f"curl {code}: {message}"[:300]


def _request(url: str, timeout: int, max_bytes: int) -> _Response:
    """
    Perform one HTTP request through Tor without following redirects.

    Args:
        url: URL to request
        timeout: Total time budget in seconds
        max_bytes: Response body cap; larger bodies are cut off, not failed

    Returns:
        _Response with status, body and lowercased headers

    Raises:
        pycurl.error: On transport failure
    """
    body = io.BytesIO()
    truncated = [False]
    headers: Dict[str, str] = {}
    status_holder = [0]
    pending_name = [None]

    def on_body(chunk: bytes) -> int:
        if body.tell() + len(chunk) > max_bytes:
            truncated[0] = True
            return 0
        body.write(chunk)
        return len(chunk)

    def on_header(line: bytes) -> int:
        text = line.decode("latin-1").strip()
        if text.startswith("HTTP/"):
            pending_name[0] = None
            parts = text.split()
            if len(parts) > 1:
                try:
                    status_holder[0] = int(parts[1])
                except ValueError:
                    pass
            return len(line)
        name, sep, value = text.partition(":")
        if not sep:
            return len(line)
        name = name.strip().lower()
        value = value.strip()
        if not name:
            # Continuation of a folded header.
            if pending_name[0] in headers:
                headers[pending_name[0]] += f" {value}"
            return len(line)
        headers.setdefault(name, value)
        pending_name[0] = name
        return len(line)

    handle = pycurl.Curl()
    status = 0
    try:
        handle.setopt(pycurl.URL, url)
        handle.setopt(pycurl.CONNECTTIMEOUT, min(CONNECTION_TIMEOUT, CONNECT_TIMEOUT_CAP, timeout))
        handle.setopt(pycurl.TIMEOUT, timeout)
        handle.setopt(pycurl.FOLLOWLOCATION, 0)
        handle.setopt(pycurl.MAXREDIRS, 0)
        handle.setopt(pycurl.NOSIGNAL, 1)
        handle.setopt(pycurl.ACCEPT_ENCODING, "")
        handle.setopt(pycurl.HTTPHEADER, get_headers())
        handle.setopt(pycurl.PROXY, tor_pool_url)
        handle.setopt(pycurl.PROXYPORT, tor_pool_port)
        handle.setopt(pycurl.PROXYTYPE, pycurl.PROXYTYPE_SOCKS5_HOSTNAME)
        # A v3 onion address authenticates its service cryptographically (the
        # service proves the blinded key of its address), so a self-signed TLS
        # certificate on an onion host adds nothing and would only reject valid
        # onion sites that redirect to https.
        if classify_url(url).kind == UrlKind.ONION and url.lower().startswith("https://"):
            handle.setopt(pycurl.SSL_VERIFYPEER, 0)
            handle.setopt(pycurl.SSL_VERIFYHOST, 0)
        handle.setopt(pycurl.WRITEFUNCTION, on_body)
        handle.setopt(pycurl.HEADERFUNCTION, on_header)
        handle.perform()
        status = handle.getinfo(pycurl.RESPONSE_CODE)
    except pycurl.error as exc:
        cut_off = truncated[0] and exc.args and exc.args[0] == pycurl.E_WRITE_ERROR
        if not cut_off:
            raise
        status = handle.getinfo(pycurl.RESPONSE_CODE)
    finally:
        handle.close()

    return _Response(
        status=int(status_holder[0] or status),
        body=body.getvalue(),
        headers=headers,
        location=headers.get("location"),
        truncated=truncated[0],
    )


def _request_with_retries(
    url: str, timeout: int, max_bytes: int, attempts: int
) -> Tuple[Optional[_Response], Optional[str], int]:
    """
    Retry a request on transport errors.

    Args:
        url: URL to request
        timeout: Time budget per attempt in seconds
        max_bytes: Response body cap in bytes
        attempts: Maximum number of attempts

    Returns:
        Tuple of (response or None, error text or None, attempts made)
    """
    error = None
    made = 0
    limit = max(1, attempts)
    while made < limit:
        made += 1
        try:
            return _request(url, timeout, max_bytes), None, made
        except pycurl.error as exc:
            error = _error_text(exc)
            logger.debug("Fetch attempt %d/%d failed for %s: %s", made, limit, url, error)
            if made < limit:
                time.sleep(min(2 ** (made - 1), 5))
    return None, error, made


def _decode_body(body: bytes, content_type: str) -> str:
    """
    Decode a response body using the announced or sniffed character set.

    Args:
        body: Raw response bytes
        content_type: Content-Type header value

    Returns:
        Decoded text; undecodable bytes are replaced, never fatal
    """
    encoding = None
    header_match = _CHARSET_HEADER_RE.search(content_type or "")
    if header_match:
        encoding = header_match.group(1)
    elif body.startswith(b"\xef\xbb\xbf"):
        encoding = "utf-8-sig"
    elif body.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    else:
        meta_match = _CHARSET_META_RE.search(body[:4096])
        if meta_match:
            encoding = meta_match.group(1).decode("ascii", errors="replace")
    try:
        text = body.decode(encoding or "utf-8", errors="replace")
    except LookupError:
        text = body.decode("utf-8", errors="replace")
    return text.lstrip("\ufeff")


def fetch(
    url: str,
    *,
    redirect_hops: int = MAX_REDIRECT_HOPS,
    timeout: int = REQUEST_TIMEOUT,
    attempts: int = MAX_TRY_COUNT,
    max_bytes: int = MAX_CONTENT_BYTES,
    allow_redirect: Optional[_REDIRECT_GUARD] = None,
) -> FetchResult:
    """
    Fetch a URL through Tor, following redirects hop by hop.

    Args:
        url: URL to fetch
        redirect_hops: Maximum number of redirects to follow
        timeout: Time budget per request in seconds
        attempts: Attempts per request on transport errors
        max_bytes: Response body cap in bytes
        allow_redirect: Checker called with each redirect target; it returns
            (allowed, reason). Defaults to allowing onion targets only.

    Returns:
        FetchResult. A transport failure after all retries yields status 503
        with ``error`` set. A redirect that is blocked, loops or exceeds the
        hop budget keeps the redirecting status code with ``redirect_error``
        set and the offending hop recorded in ``redirect_chain``.
    """
    guard = allow_redirect or onion_only_redirect_guard
    result = FetchResult(url=url, final_url=url)
    started = time.monotonic()
    current = url
    visited = [url]
    response: Optional[_Response] = None

    for _hop in range(max(0, redirect_hops) + 1):
        response, error, made = _request_with_retries(current, timeout, max_bytes, attempts)
        result.attempts += made
        if response is None:
            result.status = HTTP_SERVICE_UNAVAILABLE
            result.error = error
            break

        result.headers = response.headers
        result.size_bytes += len(response.body)
        result.truncated = response.truncated

        if response.status not in REDIRECT_STATUSES or not response.location:
            break

        target = urljoin(current, response.location.strip())
        if len(result.redirect_chain) < MAX_RECORDED_REDIRECT_CHAIN:
            result.redirect_chain.append({"url": current, "status": response.status, "location": target})

        if len(visited) - 1 >= redirect_hops:
            result.redirect_error = "too_many_redirects"
            break
        if target in visited:
            result.redirect_error = "redirect_loop"
            break
        allowed, reason = guard(target)
        if not allowed:
            result.redirect_error = reason or "blocked_redirect"
            break
        visited.append(target)
        current = target

    result.fetch_ms = int((time.monotonic() - started) * 1000)
    if response is not None:
        result.final_url = current
        result.status = response.status
        if 200 <= response.status < 300 and response.body:
            result.html = _decode_body(response.body, response.headers.get("content-type", ""))
    return result


def query(url: str) -> Dict[str, Any]:
    """
    Fetch a URL and return the legacy response dictionary.

    Args:
        url: The URL to fetch

    Returns:
        Dictionary with ``url``, ``status``, ``seen_time`` and, for successful
        responses, ``html``
    """
    result = fetch(url)
    response: Dict[str, Any] = {"url": url, "status": result.status, "seen_time": result.seen_time}
    if result.html is not None:
        response["html"] = result.html
    return response
