"""
security.py — SSRF protection, URL validation, safe HTTP fetching & rate limiting.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import threading
import time
from collections import defaultdict, deque
from typing import Iterable
from urllib.parse import urljoin, urlparse

import requests

logger = logging.getLogger(__name__)

# Cloud metadata hostnames / IPs explicitly blocked
_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata",
    "169.254.169.254",
    "100.100.100.200",
    "fd00:ec2::254",
}

DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MB
DEFAULT_MAX_REDIRECTS = 5
DEFAULT_TIMEOUT = 10


def _is_ip_blocked(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    return False


def validate_public_url(url: str, resolve_dns: bool = True) -> tuple[bool, str]:
    """Validate that a URL is HTTP(S) and does not target internal/private infrastructure.

    Returns (is_valid, reason).
    """
    if not url or not isinstance(url, str):
        return False, "Empty URL"

    candidate = url.strip()
    if any(ch in candidate for ch in ("\r", "\n", "\x00")):
        return False, "Control characters in URL"

    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ("http", "https"):
        return False, f"Unsupported scheme: {parsed.scheme or 'none'}"

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return False, "Missing hostname"

    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(".localhost") or hostname.endswith(".internal"):
        return False, f"Blocked hostname: {hostname}"

    # Reject raw numeric/private IP literals immediately
    try:
        ip_literal = ipaddress.ip_address(hostname)
        if _is_ip_blocked(str(ip_literal)):
            return False, f"Blocked IP address: {hostname}"
        return True, ""
    except ValueError:
        pass

    # Reject suspicious single-label internal hostnames (e.g. "redis", "mongo")
    if "." not in hostname:
        return False, f"Non-public hostname: {hostname}"

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
        except socket.gaierror:
            return False, f"DNS resolution failed for {hostname}"
        if not infos:
            return False, f"No DNS records for {hostname}"
        for info in infos:
            addr = info[4][0]
            if _is_ip_blocked(addr):
                return False, f"Hostname {hostname} resolves to blocked IP {addr}"

    return True, ""


def safe_http_get(
    url: str,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    headers: dict | None = None,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    resolve_dns: bool = True,
) -> requests.Response:
    """Perform an HTTP GET with SSRF validation on every redirect hop and size limit."""
    current_url = url.strip()
    req_headers = dict(headers or {})
    req_headers.setdefault("User-Agent", "Mozilla/5.0 (compatible; BuyeraBot/3.0)")

    for _ in range(max_redirects + 1):
        ok, reason = validate_public_url(current_url, resolve_dns=resolve_dns)
        if not ok:
            raise ValueError(f"Blocked unsafe URL ({current_url}): {reason}")

        resp = requests.get(
            current_url,
            headers=req_headers,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
        )

        if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location")
            resp.close()
            if not location:
                raise ValueError("Redirect without Location header")
            current_url = urljoin(current_url, location)
            continue

        # Enforce response size cap while reading body
        chunks: list[bytes] = []
        total = 0
        try:
            for chunk in resp.iter_content(chunk_size=16384):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Response exceeded maximum allowed size ({max_bytes} bytes)")
                chunks.append(chunk)
            resp._content = b"".join(chunks)
        finally:
            resp.close()

        return resp

    raise ValueError(f"Exceeded maximum redirects ({max_redirects})")


# ---------------------------------------------------------------------------
# Lightweight sliding-window rate limiter (per process / worker)
# ---------------------------------------------------------------------------

class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(self, max_requests: int, window_seconds: int):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (now - q[0])))
                return False, retry_after
            q.append(now)
            return True, 0

    def reset(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)


def parse_cors_origins(raw: str | None) -> list[str]:
    """Parse comma-separated CORS_ORIGINS env var into a safe list."""
    if raw and raw.strip():
        origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
        # Never allow wildcard with credentials
        return [o for o in origins if o != "*"]
    return [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8501",
    ]


def sanitize_error(exc: Exception) -> str:
    """Return a short, non-secret error message safe for client responses."""
    msg = str(exc)
    if len(msg) > 240:
        msg = msg[:240] + "…"
    return msg


def is_safe_csv_cell(value: str) -> str:
    """Neutralize spreadsheet formula injection characters."""
    if value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def unique_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out

