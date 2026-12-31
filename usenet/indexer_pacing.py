"""Request pacing for indexers that block fast bursts (NZBgeek).

NZBgeek sits behind a Cloudflare rate limit. Measured 2026-12-30: ten searches
in 3.5 seconds were answered, the eleventh got HTTP 429 with "error code: 1015"
and Retry-After: 1800. The limit is per address, so searches and NZB downloads
share it, and one busy moment loses the indexer for half an hour.

APITracker.get asks wait_turn() before each request and reports each answer to
note_response(). Both ignore every other host.

  - A few requests may go back to back, then one every few seconds.
  - NZB downloads go before waiting searches.
  - After a 429 nothing is sent until Retry-After has passed. Callers get a
    local 429 with the time left, so their own refusal handling applies.
"""
import contextlib
import contextvars
import logging
import threading
import time
from typing import Optional
from urllib.parse import urlparse

from requests import Response
from requests.exceptions import HTTPError, RequestException

_PACED_DOMAIN = 'nzbgeek.info'
BURST = 3
SECONDS_PER_REQUEST = 3.0
# How long a search waits for its turn, unless search_wait() says otherwise.
SEARCH_MAX_WAIT = 20.0
# For background work with no time limit, where a skipped page loses results.
PATIENT_WAIT = 180.0
GRAB_MAX_WAIT = 60.0
BLOCK_SECONDS = 30 * 60      # a 429 without Retry-After

_cond = threading.Condition()
_tokens = float(BURST)
_refilled = 0.0
_blocked_until = 0.0
_grabs_waiting = 0


_search_wait = contextvars.ContextVar('indexer_search_wait', default=None)


@contextlib.contextmanager
def search_wait(seconds: float):
    """Let searches made inside this block wait up to `seconds` for a turn."""
    token = _search_wait.set(max(0.0, seconds))
    try:
        yield
    finally:
        _search_wait.reset(token)


class IndexerBusy(RequestException):
    """Too many searches are waiting for this indexer; nothing was sent."""


def is_paced(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or '').lower()
    except (ValueError, TypeError, AttributeError):
        return False
    return host == _PACED_DOMAIN or host.endswith('.' + _PACED_DOMAIN)


def _refill_locked(now: float) -> None:
    global _tokens, _refilled
    _tokens = min(float(BURST), _tokens + (now - _refilled) / SECONDS_PER_REQUEST)
    _refilled = now


def _local_429(url: str, seconds: float, why: str) -> HTTPError:
    r = Response()
    r.status_code = 429
    r.url = url
    r.headers['Retry-After'] = str(int(seconds) + 1)
    r._content = why.encode()
    # The message must not hold the URL: it carries the API key.
    return HTTPError(f'429 (request not sent): {why}', response=r)


def wait_turn(url: str, params=None) -> None:
    """Wait until a request to `url` may be sent. Raises when it may not."""
    global _tokens, _grabs_waiting
    if not is_paced(url):
        return
    from usenet.indexer_quota import request_kind
    grab = request_kind(url, params) == 'grab'
    with _cond:
        limit = _search_wait.get()
        if grab:
            limit = GRAB_MAX_WAIT
        elif limit is None:
            limit = SEARCH_MAX_WAIT
        deadline = time.monotonic() + limit
        if grab:
            _grabs_waiting += 1
        try:
            while True:
                now = time.monotonic()
                if now < _blocked_until:
                    raise _local_429(url, _blocked_until - now, 'NZBgeek is rate limiting this address')
                _refill_locked(now)
                if _tokens >= 1 and (grab or not _grabs_waiting):
                    _tokens -= 1
                    return
                if now >= deadline:
                    if grab:
                        raise _local_429(url, 60, 'too many NZBgeek downloads are waiting')
                    raise IndexerBusy('NZBgeek search skipped: too many requests are waiting')
                # At least a moment, so a search yielding to a download doesn't spin.
                until_token = max(0.05, (1 - _tokens) * SECONDS_PER_REQUEST)
                _cond.wait(min(until_token, deadline - now))
        finally:
            if grab:
                _grabs_waiting -= 1
            _cond.notify_all()


def note_response(url: str, response) -> None:
    """Stop sending to a paced indexer that answered 429."""
    global _blocked_until
    if getattr(response, 'status_code', None) != 429 or not is_paced(url):
        return
    from usenet.nzb_fetch_cooldown import _retry_after_seconds
    seconds = _retry_after_seconds(getattr(response, 'headers', None)) or BLOCK_SECONDS
    with _cond:
        _blocked_until = max(_blocked_until, time.monotonic() + seconds)
        _cond.notify_all()
    logging.warning(f'NZBgeek rate limited this address (HTTP 429); '
                    f'no requests to it for {seconds // 60} min {seconds % 60} s')


def note_sent(url: str) -> None:
    """Count a request that could not wait its turn (a connection check)."""
    global _tokens
    if is_paced(url):
        with _cond:
            _refill_locked(time.monotonic())
            _tokens = max(-float(BURST), _tokens - 1)


def blocked_for(url: str) -> Optional[int]:
    """Seconds until requests to `url` are sent again, None when not blocked."""
    if not is_paced(url):
        return None
    with _cond:
        left = _blocked_until - time.monotonic()
    return int(left) + 1 if left > 0 else None


def reset_for_tests() -> None:
    global _tokens, _refilled, _blocked_until, _grabs_waiting
    with _cond:
        _tokens, _refilled, _blocked_until, _grabs_waiting = float(BURST), 0.0, 0.0, 0
