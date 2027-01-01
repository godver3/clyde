"""Items in Adding whose only usable releases are NZBs an indexer refuses to hand out.

They wait out the indexer's cooldown and try again. This module remembers, across
restarts, how long each one has been waiting, when it is due for a new search (another
indexer may have the release by now), and the refused releases, which are put back after
that search so it can never lose them.

Saved in <db_content>/indexer_refusal_waits.json.
"""
import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional

# Time spent waiting -> search again. Spread out because a whole season can be waiting
# at once and every search costs an API hit on each indexer.
SEARCH_AFTER_SECONDS = (60 * 60, 3 * 60 * 60, 7 * 60 * 60)
# After this long without a refusal being noted (the program was off, the item went
# elsewhere) the next one starts a new wait. Cooldowns are at most an hour.
_STALE_SECONDS = 6 * 60 * 60
# An item out for its new search may sit in a long or paused Scraping queue.
_SEARCH_STALE_SECONDS = 7 * 24 * 60 * 60

_lock = threading.RLock()
# str(item id) -> {'since', 'seen', 'searches', 'searching', 'kept'}; times are time.time().
_waits: Optional[Dict[str, Dict[str, Any]]] = None


def _path() -> str:
    return os.path.join(os.environ.get('USER_DB_CONTENT', '/user/db_content'),
                        'indexer_refusal_waits.json')


def _is_stale(wait: Dict[str, Any], now: float) -> bool:
    # A time in the future means the clock was set back.
    limit = _SEARCH_STALE_SECONDS if wait['searching'] else _STALE_SECONDS
    return not (wait['since'] <= now and 0 <= now - wait['seen'] <= limit)


def _load() -> Dict[str, Dict[str, Any]]:
    global _waits
    if _waits is None:
        _waits = {}
        try:
            with open(_path()) as f:
                raw = json.load(f)
            for key, w in raw.items():
                _waits[str(key)] = {'since': float(w['since']), 'seen': float(w['seen']),
                                    'searches': int(w['searches']), 'searching': bool(w['searching']),
                                    'kept': [r for r in w['kept'] if isinstance(r, dict)]}
        except FileNotFoundError:
            pass
        except Exception as e:
            logging.warning(f'Could not read {_path()}: {e}; waits for refusing indexers start over')
    return _waits


def _save() -> None:
    now = time.time()
    for key in [k for k, w in _waits.items() if _is_stale(w, now)]:
        del _waits[key]
    try:
        tmp = _path() + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(_waits, f)
        os.replace(tmp, _path())
    except Exception as e:
        logging.debug(f'Could not save {_path()}: {e}')


def note_refused(item_id) -> float:
    """The item has nothing to do but wait. Returns how long it has been waiting, in seconds."""
    now = time.time()
    with _lock:
        waits = _load()
        wait = waits.get(str(item_id))
        if wait is None or _is_stale(wait, now):
            wait = {'since': now, 'searches': 0, 'searching': False, 'kept': []}
            waits[str(item_id)] = wait
        wait['seen'] = now
        _save()
        return now - wait['since']


def search_due(item_id) -> bool:
    """True when the item has waited long enough for its next search."""
    with _lock:
        wait = _load().get(str(item_id))
        if wait is None or wait['searches'] >= len(SEARCH_AFTER_SECONDS):
            return False
        return time.time() - wait['since'] >= SEARCH_AFTER_SECONDS[wait['searches']]


def start_search(item_id, results: List[Dict]) -> None:
    """The item leaves Adding for a new search; keep its releases for when it is back."""
    with _lock:
        wait = _load().get(str(item_id))
        if wait is None:
            return
        # Searches whose time has also passed (a long queue, a restart) are not caught up on.
        waited = time.time() - wait['since']
        wait['searches'] = sum(1 for after in SEARCH_AFTER_SECONDS if waited >= after)
        wait['searching'] = True
        wait['kept'] = [dict(r) for r in results]
        _save()


def is_searching(item_id) -> bool:
    with _lock:
        wait = _load().get(str(item_id))
        return bool(wait and wait['searching'] and not _is_stale(wait, time.time()))


def finish_search(item_id) -> List[Dict]:
    """The search is over: returns the releases kept from before it."""
    with _lock:
        if not is_searching(item_id):
            return []
        wait = _load()[str(item_id)]
        kept, wait['kept'], wait['searching'] = wait['kept'], [], False
        _save()
        return kept


def kept_results(item_id) -> List[Dict]:
    """The releases to go back to if the running search finds nothing."""
    with _lock:
        return list(_load()[str(item_id)]['kept']) if is_searching(item_id) else []


def clear(item_id) -> None:
    """The item is no longer waiting. Does nothing while its new search runs."""
    with _lock:
        if str(item_id) in _load() and not is_searching(item_id):
            del _waits[str(item_id)]
            _save()


def _release_key(result: Dict):
    return (result.get('nzb_url') or result.get('magnet') or result.get('link') or '', result.get('title', ''))


def with_kept(results: List[Dict], kept: List[Dict]) -> List[Dict]:
    """The new search's results, then the kept releases it did not find again."""
    found = {_release_key(r) for r in results}
    return list(results) + [r for r in kept if _release_key(r) not in found]


def reset() -> None:
    """Test helper: forget everything, including what was read from disk."""
    global _waits
    with _lock:
        _waits = None
