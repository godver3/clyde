"""Results from the torrents already in the user's debrid account(s).

Public scrapers only return what they have indexed. A release the user put in
their account themselves -- uploaded from a private tracker, or added through
DMM -- never comes back from them, so Clyde scrapes something else and adds a
second copy while the one the user wanted sits unused in the account.

With Scraping > search_debrid_account on, every scrape also looks through the
account listing and returns the torrents whose name contains the search title
as ordinary results. They then go through the same deduplication, title
similarity, year/season, version and score filters as every scraper result:
this module only does a cheap name pre-filter, the pipeline decides. A winning
result is a magnet for a hash already in the account; the cache check and the
add paths already recognise a torrent that is in the account and reuse it.

The listing is fetched at most once every CACHE_SECONDS per provider (a scrape
run asks for it once per search title, and RD pages through 500 at a time).
"""

import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from utilities.settings import get_setting

SOURCE = 'Debrid account'
CACHE_SECONDS = 5 * 60
# Statuses that mean the torrent is complete in the account. Providers without a
# usable progress figure report one of these.
_DONE_STATUSES = {'downloaded', 'completed', 'complete', 'finished', 'seeding', 'uploading',
                  'ready', 'cached', 'ok', 'success'}
_LEADING_ARTICLE = re.compile(r'^(the|a|an) ')
_NON_ALNUM = re.compile(r'[^a-z0-9]+')

_lock = threading.Lock()
# provider name -> (fetched_at, [(normalized name, torrent dict)])
_cache: Dict[str, Tuple[float, List[Tuple[str, Dict[str, Any]]]]] = {}


def enabled() -> bool:
    return bool(get_setting('Scraping', 'search_debrid_account', False))


def _normalize(text: str) -> str:
    text = (text or '').lower().replace('&', ' and ').replace("'", '')
    return ' '.join(_NON_ALNUM.sub(' ', text).split())


def _title_key(title: str) -> str:
    """The phrase a matching torrent name must contain: the title without a
    leading article ("The Gilded Age" -> "gilded age"; scene names often drop it)."""
    key = _normalize(title)
    stripped = _LEADING_ARTICLE.sub('', key)
    return stripped or key


def _is_complete(t: Dict[str, Any]) -> bool:
    progress = t.get('progress')
    try:
        if progress is not None and float(progress) >= 99.9:
            return True
    except (TypeError, ValueError):
        pass
    return str(t.get('status') or '').strip().lower() in _DONE_STATUSES


def _provider_name(provider) -> str:
    return getattr(provider, 'PROVIDER_NAME', None) or type(provider).__name__


def _listing(provider) -> List[Tuple[str, Dict[str, Any]]]:
    name = _provider_name(provider)
    now = time.time()
    with _lock:
        cached = _cache.get(name)
        if cached and now - cached[0] < CACHE_SECONDS:
            return cached[1]
    try:
        torrents = provider.list_active_torrents() or []
    except Exception as e:
        logging.warning(f"[DebridAccount] Could not list the {name} account: {e}")
        torrents = None
    if torrents is None:
        # Keep serving the previous listing rather than none; retry after the window.
        with _lock:
            prev = _cache.get(name)
            _cache[name] = (now, prev[1] if prev else [])
            return _cache[name][1]
    entries = []
    for t in torrents:
        if not isinstance(t, dict):
            continue
        if not t.get('hash') or not _is_complete(t):
            continue
        label = t.get('filename') or t.get('original_filename') or ''
        if label:
            entries.append((f" {_normalize(label)} ", t))
    with _lock:
        _cache[name] = (now, entries)
    logging.debug(f"[DebridAccount] {name}: {len(entries)} complete torrents of {len(torrents)} listed")
    return entries


def _to_result(t: Dict[str, Any], provider_name: str) -> Optional[Dict[str, Any]]:
    info_hash = str(t.get('hash') or '').strip().lower()
    if not info_hash:
        return None
    title = t.get('filename') or t.get('original_filename') or ''
    try:
        size_gb = round(float(t.get('bytes') or 0) / (1024 ** 3), 2)
    except (TypeError, ValueError):
        size_gb = 0.0
    return {
        'title': title,
        'size': size_gb,
        'source': SOURCE,
        'magnet': f'magnet:?xt=urn:btih:{info_hash}',
        'info_hash': info_hash,
        'debrid_account_provider': provider_name,
    }


def search(titles: List[str]) -> List[Dict[str, Any]]:
    """Account torrents whose name contains any of the titles, as scrape results.

    Empty when the setting is off, no provider is set up, or nothing matches.
    """
    if not enabled():
        return []
    keys = {k for k in (_title_key(t) for t in titles if t) if k}
    if not keys:
        return []
    try:
        # Accounts marked streaming only never receive a grab, so a match there
        # could not be reused; the add would put a copy on another provider.
        from debrid import get_grab_providers
        providers = get_grab_providers() or []
    except Exception as e:
        logging.warning(f"[DebridAccount] No debrid provider available: {e}")
        return []
    results: List[Dict[str, Any]] = []
    seen = set()
    for provider in providers:
        pname = _provider_name(provider)
        for norm, t in _listing(provider):
            if not any(f" {k} " in norm for k in keys):
                continue
            result = _to_result(t, pname)
            if result and result['info_hash'] not in seen:
                seen.add(result['info_hash'])
                results.append(result)
    if results:
        logging.info(f"[DebridAccount] {len(results)} account torrent(s) match {sorted(keys)}")
    return results


def clear_cache() -> None:
    with _lock:
        _cache.clear()
