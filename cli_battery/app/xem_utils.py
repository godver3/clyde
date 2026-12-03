"""TheXEM scene numbering client.

XEM is a free community service, so Clyde keeps its traffic small:
- one /map/havemap request a day lists every TVDB show XEM has a map for;
  shows not on it are answered "no map" without asking XEM;
- /map/all only for shows on that list, at most one request every 2s;
- a failed request is not stored as "no map" (the caller stores nothing and
  asks again after a day); a 403/429 pauses every XEM request for 6h.

fetch_xem_mapping returns a list of mappings, [] when XEM has none, or None
when it couldn't be asked (blocked, down, rate limited): store nothing then.
"""
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Set

import requests

from .logger_config import logger

XEM_BASE_URL = "https://thexem.info"
XEM_API_URL = f"{XEM_BASE_URL}/map/all"
XEM_HAVEMAP_URL = f"{XEM_BASE_URL}/map/havemap"

BLOCK_COOLDOWN_SECONDS = 6 * 3600   # after a 403/429
RETRY_FAILED_SECONDS = 24 * 3600    # a show whose request failed
HAVEMAP_TTL_SECONDS = 24 * 3600
MIN_REQUEST_INTERVAL = 2.0

_lock = threading.Lock()
_blocked_until = 0.0
_last_request_at = 0.0
_havemap: Optional[Set[int]] = None
_havemap_at = 0.0
_failed_at: Dict[int, float] = {}


def _app_version() -> str:
    for path in (os.path.join(os.path.dirname(__file__), '..', '..', 'version.txt'), 'version.txt'):
        try:
            with open(path) as f:
                value = f.read().strip()
            if value:
                return value
        except OSError:
            continue
    return 'unknown'


USER_AGENT = f"Clyde/{_app_version()} (+https://github.com/godver3/clyde)"


def _reset_state() -> None:
    """For tests."""
    global _blocked_until, _last_request_at, _havemap, _havemap_at
    with _lock:
        _blocked_until = 0.0
        _last_request_at = 0.0
        _havemap = None
        _havemap_at = 0.0
        _failed_at.clear()


def _get(url: str, params: dict) -> Optional[dict]:
    """One polite request; None on any failure."""
    global _blocked_until, _last_request_at
    with _lock:
        now = time.time()
        if now < _blocked_until:
            return None
        wait = _last_request_at + MIN_REQUEST_INTERVAL - now
        _last_request_at = max(now, _last_request_at + MIN_REQUEST_INTERVAL)
    if wait > 0:
        time.sleep(wait)
    try:
        response = requests.get(url, params=params, headers={'User-Agent': USER_AGENT}, timeout=15)
    except requests.exceptions.RequestException as e:
        logger.warning(f"TheXEM request failed: {e}")
        return None
    if response.status_code in (403, 429):
        with _lock:
            _blocked_until = time.time() + BLOCK_COOLDOWN_SECONDS
        logger.warning(f"TheXEM returned {response.status_code}; pausing XEM requests for "
                       f"{BLOCK_COOLDOWN_SECONDS // 3600}h.")
        return None
    if response.status_code != 200:
        logger.warning(f"TheXEM returned HTTP {response.status_code}")
        return None
    try:
        data = response.json()
    except (json.JSONDecodeError, ValueError):
        logger.warning("TheXEM returned a non-JSON answer")
        return None
    return data if isinstance(data, dict) else None


def _mark_failed(tvdb_id: int) -> None:
    """Ask for this show again in a day. Not during a block: the pause covers every
    show, and they can all be asked once it ends."""
    with _lock:
        if time.time() >= _blocked_until:
            _failed_at[tvdb_id] = time.time()


def _shows_with_maps() -> Optional[Set[int]]:
    """TVDB ids XEM has a map for, refreshed daily; None if unknown."""
    global _havemap, _havemap_at
    with _lock:
        if _havemap is not None and time.time() - _havemap_at < HAVEMAP_TTL_SECONDS:
            return _havemap
    data = _get(XEM_HAVEMAP_URL, {'origin': 'tvdb'})
    if not data or data.get('result') != 'success' or not isinstance(data.get('data'), list):
        with _lock:
            return _havemap  # a stale list beats none
    ids: Set[int] = set()
    for value in data['data']:
        try:
            ids.add(int(value))
        except (TypeError, ValueError):
            continue
    with _lock:
        _havemap, _havemap_at = ids, time.time()
    logger.info(f"TheXEM has maps for {len(ids)} TVDB shows")
    return ids


def fetch_xem_mapping(tvdb_id) -> Optional[List[Dict[str, Any]]]:
    """The show's XEM mappings ([{'scene': {...}, 'tvdb': {...}, ...}]), []
    when XEM has none, or None when XEM couldn't be asked."""
    try:
        tvdb_id = int(tvdb_id)
    except (TypeError, ValueError):
        return None
    if tvdb_id <= 0:
        return None
    with _lock:
        failed = _failed_at.get(tvdb_id)
    if failed and time.time() - failed < RETRY_FAILED_SECONDS:
        return None

    have = _shows_with_maps()
    if have is None:
        _mark_failed(tvdb_id)
        return None
    if tvdb_id not in have:
        return []

    data = _get(XEM_API_URL, {'id': tvdb_id, 'origin': 'tvdb'})
    if data is None:
        _mark_failed(tvdb_id)
        return None
    if data.get('result') == 'success' and isinstance(data.get('data'), list):
        logger.info(f"TheXEM mapping for TVDB {tvdb_id}: {len(data['data'])} entries")
        return data['data']
    message = str(data.get('message') or '')
    if 'no show' in message.lower():
        return []
    logger.warning(f"TheXEM gave no mapping for TVDB {tvdb_id}: {message or data.get('result')}")
    _mark_failed(tvdb_id)
    return None
