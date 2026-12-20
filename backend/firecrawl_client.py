"""Firecrawl v2 client used by Buyera's lead-enrichment crawler.

Reads `FIRECRAWL_API_KEY` from the environment only. Validates every URL with
`security.validate_public_url` before sending it to Firecrawl to prevent SSRF.
"""

from __future__ import annotations

import logging
import os

import requests

try:
    from .security import validate_public_url
except ImportError:
    from security import validate_public_url

logger = logging.getLogger(__name__)

FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v2/scrape"
MAX_CONTENT_CHARS = 50_000


def scrape_website(url: str, timeout: int | None = None) -> dict | None:
    """Scrape one public HTTP(S) URL with Firecrawl v2 and return normalized content.

    Returns None when Firecrawl is not configured, the URL is unsafe, or no usable
    content is returned so the caller can fall back to the secondary crawler.
    """
    api_key = os.getenv("FIRECRAWL_API_KEY", "").strip()
    if not api_key:
        return None

    target = (url or "").strip()
    ok, reason = validate_public_url(target)
    if not ok:
        logger.warning("Skipping Firecrawl for blocked/invalid URL %r: %s", url, reason)
        return None

    req_timeout = int(timeout or os.getenv("FIRECRAWL_TIMEOUT", "30"))

    try:
        response = requests.post(
            FIRECRAWL_SCRAPE_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "url": target,
                "formats": ["markdown", "html"],
                "onlyMainContent": False,
            },
            timeout=req_timeout,
        )
        response.raise_for_status()
        payload = response.json()

        if not isinstance(payload, dict) or payload.get("success") is False:
            logger.warning("Firecrawl reported an unsuccessful scrape for %s", target)
            return None

        data = payload.get("data") or {}
        if not isinstance(data, dict):
            return None

        content = str(data.get("markdown") or data.get("content") or "")
        html = str(data.get("html") or "")
        if not content and not html:
            return None

        metadata = data.get("metadata") or {}
        actual_url = str(
            (metadata.get("sourceURL") if isinstance(metadata, dict) else "")
            or (metadata.get("url") if isinstance(metadata, dict) else "")
            or target
        )

        return {
            "content": content[:MAX_CONTENT_CHARS],
            "html": html[:MAX_CONTENT_CHARS],
            "metadata": metadata if isinstance(metadata, dict) else {},
            "page_url": actual_url,
            "source": "firecrawl",
        }
    except requests.RequestException as exc:
        logger.warning("Firecrawl request failed for %s: %s", target, exc)
    except (ValueError, TypeError) as exc:
        logger.warning("Invalid Firecrawl response for %s: %s", target, exc)

    return None
