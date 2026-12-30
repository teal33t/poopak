"""
HTML content extraction module.

Parses crawled pages with lxml and extracts links resolved against the final
page URL, anchor text, body text, title, images, e-mail addresses,
cryptocurrency addresses and the onion hosts mentioned anywhere on the page.

lxml is used directly (rather than through BeautifulSoup) because the crawler
parses thousands of pages in worker threads with a small memory budget.
"""

import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlsplit

from lxml import html as lxml_html

from application.crawler.url_policy import extract_onion_hosts

logger = logging.getLogger(__name__)

# Schemes that never lead to a crawlable page.
SKIPPED_SCHEMES = (
    "javascript:",
    "mailto:",
    "tel:",
    "sms:",
    "magnet:",
    "ftp:",
    "data:",
    "irc:",
    "ircs:",
    "bitcoin:",
    "monero:",
    "nano:",
    "file:",
    "about:",
    "blob:",
)

# Elements whose text is not page content.
TEXT_SKIP_TAGS = {"script", "style", "noscript", "template", "head", "title", "svg"}
# Block-level elements are separated by a space so words never run together.
BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "fieldset", "figcaption",
    "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav",
    "ol", "p", "pre", "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
}

MAX_ANCHOR_TEXT = 200
MAX_TITLE_LENGTH = 500
MAX_LIST_ITEMS = 500
MAX_BODY_CHARS = 1000000

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
PGP_RE = re.compile(r"-----BEGIN PGP PUBLIC KEY BLOCK-----.*?-----END PGP PUBLIC KEY BLOCK-----", re.DOTALL)
BTC_RE = re.compile(r"(?<![A-Za-z0-9])(?:[13][a-km-zA-HJ-NP-Z1-9]{25,34}|bc1[a-zA-HJ-NP-Z0-9]{20,62})(?![A-Za-z0-9])")
ETH_RE = re.compile(r"(?<![A-Za-z0-9])0x[a-fA-F0-9]{40}(?![A-Za-z0-9])")
XMR_RE = re.compile(r"(?<![A-Za-z0-9])4[0-9AB][1-9A-HJ-NP-Za-km-z]{93}(?![A-Za-z0-9])")
# Nano (XNO): "nano_" (or the older "xrb_") and 60 characters of Nano's base32 alphabet (no 0, 2, l, v).
NANO_RE = re.compile(r"(?<![A-Za-z0-9_])(?:nano|xrb)_[13][13-9a-km-uw-z]{59}(?![A-Za-z0-9_])")
XML_DECLARATION_RE = re.compile(r"^\s*<\?xml[^>]*\?>", re.IGNORECASE)
META_REFRESH_URL_RE = re.compile(r"url\s*=\s*[\"']?([^\"';\s]+)", re.IGNORECASE)


def _unique(items: List[str], limit: int = MAX_LIST_ITEMS) -> List[str]:
    """Keep first occurrences, in order, up to the limit."""
    seen = set()
    result = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
            if len(result) >= limit:
                break
    return result


class Extractor:
    """
    HTML content extractor for web crawling.

    Extracts structured data from a page: links with anchor text, visible body
    text, title, images, e-mail and cryptocurrency addresses, and onion hosts
    mentioned in text.
    """

    def __init__(self, base_url: str, html: str) -> None:
        """
        Initialize the HTML extractor.

        Args:
            base_url: Final URL of the page; relative links are resolved
                against it (or against a <base href> when the page has one)
            html: Decoded HTML source
        """
        self.base_url = base_url
        self.raw_html = html or ""
        self.tree = self._parse(self.raw_html)
        self._body: Optional[str] = None
        self.link_base_url = self._find_link_base()

    @staticmethod
    def _parse(html: str) -> Optional[Any]:
        # Parsers are not thread-safe, so every extractor owns its own. It must
        # be lxml.html's parser class: a plain etree.HTMLParser yields bare
        # elements without text_content().
        parser = lxml_html.HTMLParser(recover=True, no_network=True)
        source = XML_DECLARATION_RE.sub("", html, count=1) if html.lstrip().startswith("<?xml") else html
        try:
            return lxml_html.fromstring(source, parser=parser)
        except Exception as exc:  # lxml raises several parser exception types
            logger.debug("HTML parse failed, falling back to text: %s", exc)
            return None

    def _find_link_base(self) -> str:
        """Return the URL relative links resolve against."""
        if self.tree is None:
            return self.base_url
        try:
            base_tags = self.tree.xpath("//base[@href]/@href")
        except Exception:  # pragma: no cover - defensive
            return self.base_url
        for href in base_tags:
            resolved = self.resolve(href, base_url=self.base_url)
            if resolved:
                return resolved
        return self.base_url

    def resolve(self, href: str, base_url: Optional[str] = None) -> Optional[str]:
        """
        Resolve one href to an absolute web URL.

        Args:
            href: Raw href value
            base_url: Base to resolve against; defaults to the page's link base

        Returns:
            Absolute http(s) URL, or None for schemes that are never crawled
        """
        href = (href or "").strip()
        if not href or href.startswith("#"):
            return None
        lowered = href.lower()
        if lowered.startswith(SKIPPED_SCHEMES):
            return None
        try:
            absolute = urljoin(base_url or self.link_base_url, href)
            if urlsplit(absolute).scheme not in ("http", "https"):
                return None
            return absolute
        except ValueError:
            return None

    @staticmethod
    def _is_same_site(url: str, base_url: str) -> bool:
        try:
            return urlsplit(url).netloc.lower() == urlsplit(base_url).netloc.lower()
        except ValueError:
            return False

    def get_links(self) -> List[Dict[str, Any]]:
        """
        Extract all crawlable links from the HTML.

        Returns:
            List of dictionaries with keys:
                - url: Absolute link URL
                - is_onion: Whether the link points to an onion address
                - in_scope: Whether the link is on the same host as the page
                - anchor: Link text
        """
        links: List[Dict[str, Any]] = []
        seen = set()
        if self.tree is None:
            return links

        anchors = []
        for tag in ("a", "area"):
            try:
                anchors.extend(self.tree.iter(tag))
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug(f"Error iterating <{tag}> tags: {str(exc)}")
        for element in anchors:
            href = element.get("href")
            if not href:
                continue
            absolute = self.resolve(href)
            if absolute is None or absolute in seen:
                continue
            seen.add(absolute)
            links.append(self._describe_link(absolute, self._element_text(element)))

        for content in self.get_meta_refresh_targets():
            if content not in seen:
                seen.add(content)
                links.append(self._describe_link(content, "[meta refresh]"))

        return links

    def _describe_link(self, url: str, anchor: str) -> Dict[str, Any]:
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
        return {
            "url": url,
            "is_onion": host.endswith(".onion"),
            "in_scope": self._is_same_site(url, self.base_url),
            "anchor": anchor,
        }

    @staticmethod
    def _element_text(element: Any) -> str:
        try:
            return " ".join(element.text_content().split())[:MAX_ANCHOR_TEXT]
        except Exception:  # pragma: no cover - defensive
            return ""

    def get_meta_refresh_targets(self) -> List[str]:
        """
        Extract targets of <meta http-equiv="refresh"> redirects.

        Returns:
            List of absolute URLs
        """
        targets: List[str] = []
        if self.tree is None:
            return targets
        try:
            contents = self.tree.xpath(
                "//meta[contains(translate(@http-equiv, 'REFRESH', 'refresh'), 'refresh')]/@content"
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(f"Error reading meta refresh tags: {str(exc)}")
            return targets
        for content in contents:
            match = META_REFRESH_URL_RE.search(content or "")
            if match:
                resolved = self.resolve(match.group(1))
                if resolved:
                    targets.append(resolved)
        return targets

    def _iter_text(self, element: Any):
        tag = element.tag if isinstance(element.tag, str) else ""
        if tag in TEXT_SKIP_TAGS:
            return
        block = tag in BLOCK_TAGS
        if block:
            yield " "
        if element.text:
            yield element.text
        for child in element:
            yield from self._iter_text(child)
            if child.tail:
                yield child.tail
        if block:
            yield " "

    def get_body(self) -> Optional[str]:
        """
        Extract visible body text from the HTML.

        Scripts, styles and other non-content elements are skipped. The result
        is cached because several extractors scan the same text.

        Returns:
            Body text with whitespace normalized, or None if nothing is parsed
        """
        if self._body is not None:
            return self._body
        if self.tree is None:
            if self.raw_html.strip():
                self._body = " ".join(self.raw_html.split())[:MAX_BODY_CHARS]
                return self._body
            return None
        container = None
        try:
            container = self.tree.find(".//body")
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(f"Error locating body: {str(exc)}")
        source = container if container is not None else self.tree
        text = " ".join("".join(self._iter_text(source)).split())
        self._body = text[:MAX_BODY_CHARS] if text else ""
        return self._body

    def get_title(self) -> Optional[str]:
        """
        Extract the page title.

        Returns:
            Page title text, or None if the page has no title
        """
        if self.tree is None:
            return None
        try:
            title = self.tree.find(".//title")
            return " ".join(title.text_content().split())[:MAX_TITLE_LENGTH] if title is not None else None
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(f"Error extracting title: {str(exc)}")
            return None

    def get_img_links(self) -> List[str]:
        """
        Extract image URLs from the HTML, resolved to absolute URLs.

        Returns:
            List of image URLs (absolute)
        """
        images: List[str] = []
        if self.tree is None:
            return images
        try:
            sources = self.tree.xpath("//img/@src")
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(f"Error extracting images: {str(exc)}")
            return images
        for src in sources:
            if not src:
                continue
            absolute = self.resolve(src)
            if absolute:
                images.append(absolute)
        return _unique(images)

    def get_emails(self) -> List[str]:
        """
        Extract e-mail addresses from the page text and mailto links.

        Returns:
            List of e-mail addresses
        """
        emails = EMAIL_RE.findall(self.get_body() or "")
        if self.tree is not None:
            try:
                for href in self.tree.xpath("//a[starts-with(@href, 'mailto:')]/@href"):
                    address = href.split("mailto:", 1)[1].split("?", 1)[0].strip()
                    if EMAIL_RE.fullmatch(address):
                        emails.append(address)
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug(f"Error extracting mailto links: {str(exc)}")
        return _unique([email.lower() for email in emails])

    def get_pgps(self) -> List[str]:
        """
        Extract PGP public key blocks from the HTML.

        Returns:
            List of complete ASCII-armored public key blocks
        """
        return _unique(PGP_RE.findall(self.raw_html), limit=20)

    def get_bitcoin_addrs(self) -> List[str]:
        """
        Extract Bitcoin addresses from body text (legacy and bech32).

        Returns:
            List of Bitcoin addresses
        """
        return _unique(BTC_RE.findall(self.get_body() or ""))

    def get_eth_addrs(self) -> List[str]:
        """
        Extract Ethereum addresses from body text.

        Returns:
            List of Ethereum addresses
        """
        return _unique(ETH_RE.findall(self.get_body() or ""))

    def get_monero_addrs(self) -> List[str]:
        """
        Extract Monero addresses from body text.

        Returns:
            List of Monero addresses
        """
        return _unique(XMR_RE.findall(self.get_body() or ""))

    def get_nano_addrs(self) -> List[str]:
        """
        Extract Nano (XNO) addresses from body text.

        The older ``xrb_`` prefix names the same account, so it is stored as ``nano_``.

        Returns:
            List of Nano addresses
        """
        found = ("nano_" + address.split("_", 1)[1] for address in NANO_RE.findall(self.get_body() or ""))
        return _unique(found)

    def get_onion_hosts(self) -> List[str]:
        """
        Extract onion hosts mentioned anywhere on the page, in links or text.

        Returns:
            List of lowercase onion hosts in order of first appearance
        """
        return extract_onion_hosts(f"{self.get_body() or ''} {self.raw_html}")

    def get_addresses(self) -> Dict[str, List[str]]:
        """
        Extract all supported cryptocurrency addresses.

        Returns:
            Dictionary with ``btc``, ``eth``, ``monero`` and ``nano`` lists
        """
        return {
            "btc": self.get_bitcoin_addrs(),
            "eth": self.get_eth_addrs(),
            "monero": self.get_monero_addrs(),
            "nano": self.get_nano_addrs(),
        }
