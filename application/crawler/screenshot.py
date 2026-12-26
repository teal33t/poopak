"""
Screenshot capture module.

This module provides functions for capturing screenshots of web pages
using the Splash rendering service.
"""

import logging
import os

import requests

from .config_crawler import get_save_path, get_splash_uri

logger = logging.getLogger(__name__)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def get_screenshot(url: str, filename: str, timeout: int = 45) -> bool:
    """
    Capture a screenshot of a web page.

    Uses the Splash rendering service to capture a PNG screenshot of the
    specified URL through Tor proxy.

    Args:
        url: The URL to capture
        filename: Base filename for the screenshot (without extension)
        timeout: Seconds Splash may spend loading the page

    Returns:
        True if screenshot was captured successfully, False otherwise
    """
    save_path = get_save_path(filename)
    try:
        splash_uri = get_splash_uri(url, timeout=timeout)
        response = requests.get(splash_uri, timeout=timeout + 20)
        content = response.content if response.status_code == 200 else b""
        if not content.startswith(PNG_MAGIC):
            logger.warning(f"Screenshot service returned no image for {url} (HTTP {response.status_code})")
            return False
        with open(save_path, "wb") as handle:
            handle.write(content)
        logger.info(f"Screenshot captured for {url} at {save_path}")
        return True
    except Exception as exc:
        logger.error(f"Failed to capture screenshot for {url}: {str(exc)}")
        try:
            if os.path.exists(save_path):
                os.remove(save_path)
        except OSError:
            pass
        return False
