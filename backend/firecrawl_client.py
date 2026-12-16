"""Small Firecrawl v2 client used by Buyera's lead-enrichment crawler.

The API key is read only from the FIRECRAWL_API_KEY environment variable.
No key is required for the existing Node/requests crawler fallback.
"""
import logging
import os
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v2/scrape"
MAX_CONTENT_CHARS = 50_000


def scrape_website(url: str, timeout: int = 40) -> dict | None:
    """Scrape one company URL with Firecrawl and return normalized content.

    Returns None when Firecrawl is not configured or returns no usable page,
    allowing the caller to fall back to the existing crawlers.
    """
    api_key = os.getenv("FIRECRAWL_API_KEY", "").strip()
    if not api_key:
        return None

    parsed = urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        logger.warning("Skipping Firecrawl for invalid URL: %r", url)
        return None

    try:
        response = requests.post(
            FIRECRAWL_SCRAPE_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "url": url,
                "formats": ["markdown", "html"],
                "onlyMainContent": False,
            },
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()

        if payload.get("success") is False:
            logger.warning("Firecrawl reported an unsuccessful scrape for %s", url)
            return None

        data = payload.get("data") or {}
        if not isinstance(data, dict):
            return None

        content = str(data.get("markdown") or data.get("content") or "")
        html = str(data.get("html") or "")
        if not content and not html:
            return None

        return {
            "content": content[:MAX_CONTENT_CHARS],
            "html": html[:MAX_CONTENT_CHARS],
            "metadata": data.get("metadata") or {},
            "source": "firecrawl",
        }
    except requests.RequestException as exc:
        logger.warning("Firecrawl request failed for %s: %s", url, exc)
    except (ValueError, TypeError) as exc:
        logger.warning("Invalid Firecrawl response for %s: %s", url, exc)

    return None
