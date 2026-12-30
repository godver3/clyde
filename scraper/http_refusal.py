"""Shared handling for scrapers whose server refuses a request (HTTP 4xx).

api.get() calls raise_for_status(), so a 4xx response arrives as an HTTPError
rather than a response to branch on. A retry loop that catches every
RequestException would then send a refused request again a moment later. That
helps nobody: a 403 or 401 will not change, and retrying a 429 quickly is what
gets an IP banned from a public instance.

These helpers let a retry loop tell a refusal (4xx) apart from a network error
or a 5xx, and pause a host for a while after a 429.

A host that refuses (403) BLOCK_AFTER_REFUSALS requests in a row, with no
success between, has almost certainly banned our IP. It is marked blocked:
requests to it stop, one request an hour checks whether the ban was lifted, and
the Connections page says so (blocked_status). Asking a host that bans us once
per search for days only keeps the ban going.

Related: scraper_manager's circuit breaker skips an *instance* after repeated
timeouts, and newznab.py pauses an indexer that refuses a search. This covers
the Stremio-style scrapers (Torrentio, AIOStreams, Comet, MediaFusion) and
Zilean, whose fetch functions only see a URL, so pauses are keyed by host.
"""
import functools
import ipaddress
import logging
import threading
import time
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

# A 429 with no Retry-After pauses the host for this long. Scrapes during the
# pause skip that scraper; the others still run.
RATE_LIMIT_PAUSE_DEFAULT = 60
RATE_LIMIT_PAUSE_MAX = 10 * 60

# A host that refuses this many requests in a row is treated as having banned us.
BLOCK_AFTER_REFUSALS = 3
# While blocked, one request this often checks whether the ban was lifted.
BLOCK_RETRY_SECONDS = 60 * 60

_lock = threading.Lock()
_paused_until = {}  # host -> time.monotonic() deadline
_refusals: Dict[str, int] = {}  # host -> 403s in a row
_blocked: Dict[str, Dict] = {}  # host -> {'label', 'status', 'since', 'retry_at', 'retry_at_wall'}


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
    """Seconds until url's host may be asked again: a 429 pause or a block.
    0 when the request may go. Once a block's hour is up, the first caller
    gets 0 (the check request) and the next hour starts for everyone else."""
    host = _host(url)
    if not host:
        return 0
    now = time.monotonic()
    with _lock:
        deadline = _paused_until.get(host)
        if deadline is not None:
            left = deadline - now
            if left > 0:
                return left
            _paused_until.pop(host, None)
        block = _blocked.get(host)
        if block is None:
            return 0
        left = block['retry_at'] - now
        if left > 0:
            return left
        block['retry_at'] = now + BLOCK_RETRY_SECONDS
        block['retry_at_wall'] = time.time() + BLOCK_RETRY_SECONDS
    logging.info(f"{block['label']}: checking whether {host} still refuses us (blocked since "
                 f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(block['since']))}).")
    return 0


def record_refusal(url: str, status: int, label: str) -> None:
    """Count a 403. BLOCK_AFTER_REFUSALS in a row blocks the host."""
    if status != 403:
        return  # 401/404 are config problems, 429 has its own pause
    host = _host(url)
    if not host:
        return
    newly_blocked = False
    with _lock:
        count = _refusals.get(host, 0) + 1
        _refusals[host] = count
        block = _blocked.get(host)
        if block is None and count >= BLOCK_AFTER_REFUSALS:
            block = _blocked[host] = {
                'label': label, 'status': status, 'since': time.time(),
                'retry_at': time.monotonic() + BLOCK_RETRY_SECONDS,
                'retry_at_wall': time.time() + BLOCK_RETRY_SECONDS,
            }
            newly_blocked = True
    if newly_blocked:
        logging.warning(
            f"{label}: {host} refused {count} requests in a row (HTTP {status}); it has most likely "
            f"blocked this IP. Clyde stops asking it and checks once an hour. A public instance "
            f"usually lifts a ban after a while; a self-hosted or private instance avoids it.")
    elif block is not None:
        logging.info(f"{label}: {host} still refuses us (HTTP {status}); next check in "
                     f"{BLOCK_RETRY_SECONDS // 60} min.")


def record_success(url: str) -> None:
    """A request was answered: the refusal streak ends and any block lifts."""
    host = _host(url)
    if not host:
        return
    with _lock:
        _refusals.pop(host, None)
        block = _blocked.pop(host, None)
    if block is not None:
        logging.warning(f"{block['label']}: {host} answers again; no longer blocked.")


def blocked_status(url: str) -> Optional[Dict]:
    """For the Connections page: {'kind': 'blocked', 'host', 'status', 'since',
    'retry_at'} (epoch seconds) or {'kind': 'rate_limited', 'host', 'seconds'};
    None when url's host can be asked. Never sends a request."""
    host = _host(url)
    if not host:
        return None
    with _lock:
        block = _blocked.get(host)
        if block is not None:
            return {'kind': 'blocked', 'host': host, 'status': block['status'],
                    'since': block['since'], 'retry_at': block['retry_at_wall']}
        deadline = _paused_until.get(host)
        if deadline is not None and deadline > time.monotonic():
            return {'kind': 'rate_limited', 'host': host, 'seconds': int(deadline - time.monotonic())}
    return None


def describe_block(status: Dict) -> str:
    if status['kind'] == 'rate_limited':
        return f"{status['host']} is rate limiting us (429); paused for {status['seconds']}s"
    since = time.strftime('%Y-%m-%d %H:%M', time.localtime(status['since']))
    retry = time.strftime('%H:%M', time.localtime(status['retry_at']))
    return (f"{status['host']} refused every request since {since} (HTTP {status['status']}), "
            f"probably an IP ban. Clyde stopped asking and tries again at {retry}")


def scraper_url(scraper_type: str, config: Dict) -> str:
    """The URL a configured scraper sends its requests to (for blocked_status)."""
    if scraper_type == 'Torrentio':
        from scraper.torrentio import TORRENTIO_BASE_URL
        return TORRENTIO_BASE_URL
    if scraper_type == 'AIOStreams-API':
        return (config or {}).get('base_url', '') or ''
    return (config or {}).get('url', '') or ''


def clear_pauses() -> None:
    """Forget every pause and block (tests)."""
    with _lock:
        _paused_until.clear()
        _refusals.clear()
        _blocked.clear()


# --- "Did this call get a real answer?" -------------------------------------
# A scraper returns [] both for "no streams" and for an error it swallowed.
# scraper_manager keeps a real "no streams" from a public host for a while, so
# it needs to tell them apart: begin_call() before the scraper runs, the fetch
# functions (tracked_fetch) and note_failure() record what happened on this
# thread, call_outcome() reads it back.
_call = threading.local()


def begin_call() -> None:
    _call.ok = 0
    _call.failed = 0


def note_failure() -> None:
    if hasattr(_call, 'failed'):
        _call.failed += 1


def call_outcome() -> Tuple[int, int]:
    """(answered requests, failed requests) since begin_call() on this thread."""
    return getattr(_call, 'ok', 0), getattr(_call, 'failed', 0)


def tracked_fetch(fn: Callable) -> Callable:
    """For fetch functions whose first argument is the URL and that return a
    falsy value on any failure: a truthy answer is a success (it lifts the
    host's refusal streak or block), a falsy one a failure."""
    @functools.wraps(fn)
    def wrapper(url, *args, **kwargs):
        result = fn(url, *args, **kwargs)
        if result:
            record_success(url)
            if hasattr(_call, 'ok'):
                _call.ok += 1
        else:
            note_failure()
        return result
    return wrapper


def is_public_host(url: str) -> bool:
    """False for localhost, a bare Docker/LAN name, .local/.lan/.internal/
    .home.arpa/.ts.net names and private, loopback or link-local IPs: a
    self-hosted instance. Everything else is public. No DNS lookup."""
    try:
        host = (urlparse(url).hostname or '').lower().rstrip('.')
    except Exception:
        return False
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        pass
    if host == 'localhost' or '.' not in host:
        return False
    return not host.endswith(('.local', '.lan', '.internal', '.home.arpa', '.ts.net', '.localhost'))
