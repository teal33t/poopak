"""
JavaScript rendering fallback for onion pages and full-page archives.

Primary engine: headless Chromium through Playwright, using the Tor SOCKS
proxy (``socks5://torpool:5566``). Requests to non-onion hosts are blocked in
the browser context so a JS redirect can never pull a clearnet resource.

Playwright runs in a single dedicated thread with one browser instance, so
concurrent crawl threads serialize renders and the container's memory stays
bounded. The thread and browser are shut down at the end of each crawl slice
(or archive job).

Fallback engine: Splash's ``render.html`` / ``render.png`` through the same
Tor proxy, used when Playwright is disabled, not installed or fails to launch.
Splash cannot produce PDFs, so a Splash-only archive has no PDF file.

When Playwright is unavailable entirely, callers degrade to static HTML (crawl)
or Splash (archive) and report the engine actually used.
"""

import base64
import logging
import queue
import re
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlencode, urlsplit

import requests

from application.config.constants import DEFAULT_USER_AGENT, HTTP_OK, SPLASH_HOST, SPLASH_PORT
from application.crawler.url_policy import UrlKind, classify_url

logger = logging.getLogger(__name__)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JS_RENDER_MODES = ("auto", "always", "off")
RENDER_WAIT_MS = 750
NAVIGATION_TIMEOUT_CAP = 45
MAX_ARCHIVE_HTML_BYTES = 8 * 1024 * 1024

_JS_HINT_PHRASES = (
    "enable javascript",
    "javascript is required",
    "please enable js",
    "requires javascript",
    "you need to enable javascript",
    "turn on javascript",
)
_SPA_ROOT_RE = re.compile(
    r"""id\s*=\s*["'](?:root|app|__next|__nuxt|main-app|app-root)["']""",
    re.IGNORECASE,
)


class RenderUnavailable(Exception):
    """Raised when no rendering engine could produce a page."""


@dataclass
class RenderResult:
    """Rendered page from Playwright or Splash."""

    url: str
    final_url: str
    engine: str
    html: str
    png: Optional[bytes] = None
    pdf: Optional[bytes] = None


def needs_js_render(html: str, body: str) -> bool:
    """
    Heuristic: does this page look like it needs JavaScript to show content?

    True for pages with almost no visible text, SPA mount roots with script
    bundles, ``<noscript>`` fallbacks, or an explicit "enable JavaScript"
    message. Pure function, so the crawl policy is easy to test.
    """
    html = html or ""
    stripped = (body or "").strip()
    if not html:
        return False
    lowered_html = html.lower()
    lowered_body = stripped.lower()
    if any(phrase in lowered_body[:4000] for phrase in _JS_HINT_PHRASES):
        return True
    html_len = len(html)
    body_len = len(stripped)
    if "<noscript" in lowered_html and body_len < 800:
        return True
    if _SPA_ROOT_RE.search(lowered_html) and "<script" in lowered_html and body_len < 800:
        return True
    if body_len < 350 and html_len > 600 and "<script" in lowered_html:
        return True
    return False


def should_render_page(mode: str, html: str, body: str) -> bool:
    """
    Decide from the crawl policy whether a page should be rendered.

    Args:
        mode: ``auto``, ``always`` or ``off``
        html: Static HTML that was fetched
        body: Extracted visible text

    Returns:
        True when the browser renderer should be tried for this page
    """
    mode = (mode or "auto").strip().lower()
    if mode == "off":
        return False
    if mode == "always":
        return bool(html)
    if mode == "auto":
        return needs_js_render(html, body)
    return False


# ---- Splash fallback -----------------------------------------------------

def build_splash_url(endpoint: str, url: str, settings=None, timeout: int = 45, extra: Optional[dict] = None) -> str:
    """
    Build a Splash render endpoint URL with the Tor proxy set.

    Args:
        endpoint: ``render.html`` or ``render.png``
        url: Target onion URL
        settings: Settings object (offline tests may pass a stub)
        timeout: Seconds Splash may spend on the page
        extra: Optional additional query parameters

    Returns:
        Full Splash URL
    """
    tor_host = getattr(settings, "TOR_POOL_URL", "torpool") if settings is not None else "torpool"
    tor_port = getattr(settings, "TOR_POOL_PORT", 5566) if settings is not None else 5566
    params = {
        "url": url,
        "proxy": f"socks5://{tor_host}:{int(tor_port)}",
        "timeout": max(5, int(timeout)),
        "wait": 1.0,
        # Splash's AllowedDomainsMiddleware treats this as a regex fragment
        # with subdomains allowed: "onion" matches every host ending in .onion
        # and drops clearnet subresources.
        "allowed_domains": "onion",
    }
    if extra:
        params.update(extra)
    return f"http://{SPLASH_HOST}:{SPLASH_PORT}/{endpoint.lstrip('/')}?{urlencode(params)}"


def parse_splash_result(data, url: str, screenshot: bool = False) -> RenderResult:
    """
    Validate a Splash ``render.json`` payload and build a RenderResult.

    Rejects renders whose final page left the onion network so a JS redirect to
    clearnet can never be stored as an onion page.
    """
    if not isinstance(data, dict):
        raise RenderUnavailable("Splash returned an unexpected JSON payload")
    final_url = str(data.get("url") or url)
    if classify_url(final_url).kind != UrlKind.ONION:
        raise RenderUnavailable(f"Splash ended on a non-onion URL: {final_url[:160]}")
    html = str(data.get("html") or "")
    if not html.strip():
        raise RenderUnavailable("Splash returned no HTML")
    png = None
    if screenshot and data.get("png"):
        raw = str(data["png"])
        if raw.startswith("data:"):
            raw = raw.split(",", 1)[-1]
        try:
            candidate = base64.b64decode(raw)
        except Exception:
            candidate = b""
        if candidate.startswith(PNG_MAGIC):
            png = candidate
        else:
            logger.warning(f"Splash returned no valid PNG for {url}")
    return RenderResult(
        url=url,
        final_url=final_url,
        engine="splash",
        html=html[:MAX_ARCHIVE_HTML_BYTES],
        png=png,
        pdf=None,
    )


def render_with_splash(url: str, settings=None, timeout: int = 45, screenshot: bool = False, pdf: bool = False) -> RenderResult:
    """Fetch rendered DOM (and optionally a full-page PNG) from Splash."""
    if classify_url(url).kind != UrlKind.ONION:
        raise RenderUnavailable("Only v3 onion URLs can be rendered")
    extra = {"html": 1}
    if screenshot:
        extra["png"] = 1
    render_url = build_splash_url("render.json", url, settings, timeout, extra=extra)
    try:
        response = requests.get(render_url, timeout=int(timeout) + 20)
    except Exception as exc:
        raise RenderUnavailable(f"Splash render.json failed: {exc}") from exc
    if response.status_code != HTTP_OK:
        detail = ""
        try:
            payload = response.json()
            detail = str((payload or {}).get("description") or "")[:160]
        except Exception:
            detail = response.text[:160]
        raise RenderUnavailable(f"Splash render.json returned HTTP {response.status_code}: {detail}")
    try:
        data = response.json()
    except ValueError as exc:
        raise RenderUnavailable("Splash render.json returned invalid JSON") from exc
    result = parse_splash_result(data, url, screenshot=screenshot)
    if pdf:
        logger.info(f"PDF archive unavailable from Splash for {url}; Playwright was not usable")
    return result


# ---- Playwright renderer --------------------------------------------------

_BROWSER_LOCK = threading.Lock()
_BROWSER_STATE = {
    "queue": None,
    "thread": None,
    "disabled": None,
}
_CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--metrics-recording-only",
    "--mute-audio",
]


def _is_allowed_request(request_url: str) -> bool:
    """Allow onion HTTP(S) requests and inline/blob resources; block clearnet."""
    try:
        parts = urlsplit(request_url)
    except ValueError:
        return False
    scheme = (parts.scheme or "").lower()
    if scheme in ("data", "blob", "about"):
        return True
    host = (parts.hostname or "").lower()
    return scheme in ("http", "https") and host.endswith(".onion")


def _route_request(route, request) -> None:
    if _is_allowed_request(request.url):
        route.continue_()
    else:
        route.abort()


def _playwright_loop(settings, requests_queue: "queue.Queue") -> None:
    """Owns the Playwright browser for the life of this thread."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        _BROWSER_STATE["disabled"] = f"playwright is not installed ({exc})"
        while True:
            item = requests_queue.get()
            if item is None:
                return
            _, _, _, _, future = item
            if not future.done():
                future.set_exception(RenderUnavailable(_BROWSER_STATE["disabled"]))

    tor_host = getattr(settings, "TOR_POOL_URL", "torpool") if settings is not None else "torpool"
    tor_port = int(getattr(settings, "TOR_POOL_PORT", 5566) if settings is not None else 5566)
    proxy = {"server": f"socks5://{tor_host}:{tor_port}"}
    pw = None
    browser = None
    try:
        while True:
            item = requests_queue.get()
            if item is None:
                break
            url, timeout, screenshot, pdf, future = item
            try:
                if browser is None or not browser.is_connected():
                    pw = sync_playwright().start()
                    browser = pw.chromium.launch(headless=True, args=_CHROMIUM_ARGS, proxy=proxy)
                context = browser.new_context(
                    ignore_https_errors=True,
                    user_agent=DEFAULT_USER_AGENT,
                    viewport={"width": 1366, "height": 900},
                )
                try:
                    context.route("**/*", _route_request)
                    page = context.new_page()
                    page.goto(url, wait_until="domcontentloaded", timeout=int(timeout) * 1000)
                    try:
                        page.wait_for_load_state("networkidle", timeout=min(6000, int(timeout) * 500))
                    except Exception:
                        pass
                    page.wait_for_timeout(RENDER_WAIT_MS)
                    final_url = page.url or url
                    html = page.content()[:MAX_ARCHIVE_HTML_BYTES]
                    png = page.screenshot(full_page=True, type="png") if screenshot else None
                    pdf_bytes = page.pdf(format="A4", print_background=True) if pdf else None
                    if not future.done():
                        future.set_result(
                            RenderResult(
                                url=url,
                                final_url=final_url,
                                engine="playwright",
                                html=html,
                                png=png,
                                pdf=pdf_bytes,
                            )
                        )
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
            except Exception as exc:
                logger.warning(f"Playwright render failed for {url}: {exc}")
                # A crashed browser is replaced on the next request.
                if browser is not None:
                    try:
                        if not browser.is_connected():
                            browser = None
                    except Exception:
                        browser = None
                if not future.done():
                    future.set_exception(RenderUnavailable(f"Playwright render failed: {exc}"))
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass


def _ensure_worker(settings) -> "queue.Queue":
    with _BROWSER_LOCK:
        existing = _BROWSER_STATE["queue"]
        thread = _BROWSER_STATE["thread"]
        if existing is not None and thread is not None and thread.is_alive():
            return existing
        q: "queue.Queue" = queue.Queue()
        worker = threading.Thread(
            target=_playwright_loop,
            args=(settings, q),
            name="playwright-render",
            daemon=True,
        )
        worker.start()
        _BROWSER_STATE["queue"] = q
        _BROWSER_STATE["thread"] = worker
        return q


def render_with_playwright(url: str, settings, timeout: int = 30, screenshot: bool = False, pdf: bool = False) -> RenderResult:
    """Render a page with headless Chromium through Tor."""
    if settings is not None and not getattr(settings, "PLAYWRIGHT_ENABLED", True):
        raise RenderUnavailable("Playwright rendering is disabled in settings")
    if _BROWSER_STATE["disabled"]:
        raise RenderUnavailable(_BROWSER_STATE["disabled"])
    q = _ensure_worker(settings)
    future: Future = Future()
    q.put((url, min(max(int(timeout), 5), NAVIGATION_TIMEOUT_CAP), bool(screenshot), bool(pdf), future))
    try:
        return future.result(timeout=min(max(int(timeout), 5), NAVIGATION_TIMEOUT_CAP) + 30)
    except FutureTimeoutError as exc:
        logger.warning(f"Playwright timed out for {url}; resetting browser")
        shutdown_browser(timeout=2)
        raise RenderUnavailable("Playwright render timed out") from exc


def shutdown_browser(timeout: float = 8.0) -> None:
    """Stop the Playwright thread and close the browser (idempotent)."""
    with _BROWSER_LOCK:
        q = _BROWSER_STATE["queue"]
        thread = _BROWSER_STATE["thread"]
        _BROWSER_STATE["queue"] = None
        _BROWSER_STATE["thread"] = None
    if q is None:
        return
    try:
        q.put(None)
    except Exception:
        pass
    if thread is not None and thread.is_alive():
        thread.join(timeout)


def render_page(
    url: str,
    settings=None,
    timeout: int = 30,
    screenshot: bool = False,
    pdf: bool = False,
) -> RenderResult:
    """
    Render a URL with Playwright, falling back to Splash.

    Args:
        url: Onion URL to render
        settings: Settings object
        timeout: Page timeout in seconds
        screenshot: Capture a full-page PNG
        pdf: Capture a PDF (Playwright only)

    Returns:
        RenderResult from whichever engine succeeded

    Raises:
        RenderUnavailable: When neither engine produced HTML
    """
    info = classify_url(url)
    if info.kind != UrlKind.ONION or not info.url:
        raise RenderUnavailable("Only v3 onion URLs can be rendered")
    url = info.url
    playwright_error: Optional[str] = None
    if settings is None or getattr(settings, "PLAYWRIGHT_ENABLED", True):
        try:
            return render_with_playwright(url, settings, timeout=min(int(timeout), NAVIGATION_TIMEOUT_CAP), screenshot=screenshot, pdf=pdf)
        except RenderUnavailable as exc:
            playwright_error = str(exc)
            logger.info(f"Falling back to Splash for {url}: {playwright_error}")
    try:
        result = render_with_splash(url, settings, timeout=min(max(int(timeout), 15), 60), screenshot=screenshot, pdf=False)
    except RenderUnavailable as exc:
        if playwright_error:
            raise RenderUnavailable(f"Playwright: {playwright_error}; Splash: {exc}") from exc
        raise
    if pdf and result.pdf is None:
        logger.info(f"Archive for {url} has no PDF (Splash fallback)")
    return result
