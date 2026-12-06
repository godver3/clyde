"""Shared handling for scrapers whose server refuses a request (HTTP 4xx).

api.get() calls raise_for_status(), so a 4xx response arrives as an HTTPError
rather than a response to branch on. A retry loop that catches every
RequestException would then send a refused request again a moment later. That
helps nobody: a 403 or 401 will not change, and retrying a 429 quickly is what
gets an IP banned from a public instance.

These helpers let a retry loop tell a refusal (4xx) apart from a network error
or a 5xx, and pause a host for a while after a 429.

Related: scraper_manager's circuit breaker skips an *instance* after repeated
timeouts, and newznab.py pauses an indexer that refuses a search. This covers
the Stremio-style scrapers (Torrentio, AIOStreams), whose fetch functions only
see a URL, so the pause is keyed by host.
"""
import logging
import threading
import time
from typing import Optional
from urllib.parse import urlparse

# A 429 with no Retry-After pauses the host for this long. Scrapes during the
# pause skip that scraper; the others still run.
RATE_LIMIT_PAUSE_DEFAULT = 60
RATE_LIMIT_PAUSE_MAX = 10 * 60

_lock = threading.Lock()
_paused_until = {}  # host -> time.monotonic() deadline


def _host(url: str) -> str:
    try:
        return urlparse(url).netloc.lower()
    except Exception:
        return ''


def refusal_status(exc: BaseException) -> Optional[int]:
    """The status code when exc is an HTTP 4xx, else None (network error, 5xx)."""
    response = getattr(exc, 'response', None)
    status = getattr(response, 'status_code', None)
    if isinstance(status, int) and 400 <= status < 500:
        return status
    return None


def pause_after_rate_limit(url: str, response, label: str) -> int:
    """Pause url's host after a 429, honouring Retry-After. Returns the seconds."""
    seconds = None
    try:
        from usenet.nzb_fetch_cooldown import _retry_after_seconds
        seconds = _retry_after_seconds(getattr(response, 'headers', None))
    except Exception:
        seconds = None
    seconds = min(seconds or RATE_LIMIT_PAUSE_DEFAULT, RATE_LIMIT_PAUSE_MAX)
    host = _host(url)
    if host:
        with _lock:
            _paused_until[host] = time.monotonic() + seconds
    logging.warning(
        f"{label} is rate limiting us (429); skipping {host or 'it'} for {seconds}s"
    )
    return seconds


def paused_seconds(url: str) -> float:
    """Seconds left on url's host pause, 0 when it is not paused."""
    host = _host(url)
    if not host:
        return 0
    with _lock:
        deadline = _paused_until.get(host)
        if deadline is None:
            return 0
        left = deadline - time.monotonic()
        if left <= 0:
            _paused_until.pop(host, None)
            return 0
        return left


def clear_pauses() -> None:
    """Forget every pause (tests)."""
    with _lock:
        _paused_until.clear()
