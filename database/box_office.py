"""Box Office: read-only watch stats for the Curtain Call page (Tautulli-style).

Pure functions over viewer history rows and Clyde's collected titles. The plays
table keeps one row per viewer and title (last watched, total plays, distinct
episodes), not one row per play, so a title is "in the window" when its last
play is inside it, and its plays count is the all-time count for that viewer.
History covers the last 730 days; titles without tmdb/imdb ids aren't counted.
"""

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from database.library_cleanup import _parse_dt, _days_since

logger = logging.getLogger(__name__)

WINDOWS = ('30', '90', '365', 'all')
CACHE_SECONDS = 600
TOP_WATCHED = 20
TOP_NEVER = 50

_cache: Dict[tuple, tuple] = {}
_cache_lock = threading.Lock()


def _in_window(last: Optional[datetime], days: Optional[int], now: datetime) -> bool:
    if days is None:
        return True
    return last is not None and last >= now - timedelta(days=days)


def _norm(media_type) -> str:
    return 'movie' if media_type == 'movie' else 'show'


def _fmt(dt: Optional[datetime]) -> Optional[str]:
    return dt.strftime('%Y-%m-%d %H:%M:%S') if dt else None


def compute(viewers: List[dict], plays: Dict[str, list], candidates: List[dict],
            viewer: str = 'all', days: Optional[int] = None, now: datetime = None) -> dict:
    """plays: {viewer id: [(media_type, tmdb, imdb, title, last_watched, plays, items), ...]}."""
    now = now or datetime.now()
    known = {v['id'] for v in viewers}
    selected = [v['id'] for v in viewers] if viewer == 'all' or viewer not in known else [viewer]

    lookup = {}
    for c in candidates:
        for kind in ('imdb', 'tmdb'):
            if c.get(kind):
                lookup[(c['type'], kind, str(c[kind]))] = c['key']
    by_key = {c['key']: c for c in candidates}

    # per-title totals for the selected viewers: all-time (for "never watched") and in-window
    ever = set()
    win: Dict[str, dict] = {}
    viewer_rows = []
    for v in viewers:
        titles = plays_n = movies = shows = 0
        last_active = None
        for mt, tmdb, imdb, title, last_raw, count, items in plays.get(v['id'], []):
            last = _parse_dt(last_raw)
            mtype = _norm(mt)
            count = int(count or 1)
            items = int(items or 1)
            inwin = _in_window(last, days, now)
            if inwin:
                titles += 1
                plays_n += count
                movies += mtype == 'movie'
                shows += mtype == 'show'
                if last and (last_active is None or last > last_active):
                    last_active = last
            if v['id'] not in selected:
                continue
            key = None
            for kind, val in (('imdb', imdb), ('tmdb', tmdb)):
                if val and (mtype, kind, str(val)) in lookup:
                    key = lookup[(mtype, kind, str(val))]
                    break
            if not key:
                continue
            ever.add(key)
            if inwin:
                w = win.setdefault(key, {'plays': 0, 'items': 0, 'last': None})
                w['plays'] += count
                w['items'] = max(w['items'], items)
                if last and (w['last'] is None or last > w['last']):
                    w['last'] = last
        viewer_rows.append({'id': v['id'], 'name': v.get('name') or v['id'], 'source': v.get('source', ''),
                            'is_main': bool(v.get('is_main')), 'titles': titles, 'plays': plays_n,
                            'movies': movies, 'shows': shows, 'last_active': _fmt(last_active)})

    active = [r for r in viewer_rows if r['id'] in selected and r['titles'] > 0]
    total = len(candidates)
    watched_n = len(win)
    never = [c for c in candidates if c['key'] not in ever]

    top = sorted(win.items(), key=lambda kv: (-kv[1]['plays'], -(kv[1]['last'] or datetime.min).timestamp()))[:TOP_WATCHED]
    most = []
    for key, w in top:
        c = by_key[key]
        row = {'title': c['title'], 'year': c.get('year'), 'type': c['type'], 'plays': w['plays'],
               'last_watched': _fmt(w['last'])}
        if c['type'] == 'show':
            row['episodes_watched'] = min(w['items'], c['leaf_count'])
            row['episodes_total'] = c['leaf_count']
        most.append(row)

    never.sort(key=lambda c: (c['added'] is None, c['added'] or datetime.max))
    never_rows = [{'title': c['title'], 'year': c.get('year'), 'type': c['type'], 'imdb': c['imdb'],
                   'tmdb': c['tmdb'], 'added': _fmt(c['added']),
                   'days_in_library': _days_since(c['added'], now) if c['added'] else None}
                  for c in never[:TOP_NEVER]]

    usage = {}
    for t in ('movie', 'show'):
        mine = [c for c in candidates if c['type'] == t]
        w = sum(1 for c in mine if c['key'] in win)
        usage[t] = {'total': len(mine), 'watched': w, 'unwatched': len(mine) - w}

    return {
        'viewer': viewer if viewer in known else 'all',
        'days': 'all' if days is None else days,
        'headline': {'titles': total, 'watched': watched_n,
                     'percent_watched': round(100.0 * watched_n / total, 1) if total else 0.0,
                     'never_watched': len(never), 'active_viewers': len(active)},
        'viewers': [{'id': v['id'], 'name': v.get('name') or v['id'], 'source': v.get('source', '')}
                    for v in viewers],
        'most_watched': most,
        'viewer_activity': sorted(viewer_rows, key=lambda r: (-r['plays'], r['name'].lower())),
        'never_watched': never_rows,
        'usage': usage,
        'generated_at': _fmt(now),
    }


def _load_inputs():
    from utilities import viewer_history as vh
    from database.library_cleanup import _load_candidates
    viewers = vh.get_viewers()
    plays = {v['id']: vh.get_plays(v['id']) for v in viewers}
    return viewers, plays, _load_candidates()


def get_box_office(viewer: str = 'all', window: str = '90', force: bool = False) -> dict:
    """Cached (10 minutes) payload for the endpoint."""
    window = window if window in WINDOWS else '90'
    key = (viewer or 'all', window)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and not force and time.time() - hit[0] < CACHE_SECONDS:
            return hit[1]
    viewers, plays, candidates = _load_inputs()
    payload = compute(viewers, plays, candidates, viewer or 'all',
                      None if window == 'all' else int(window))
    payload['window'] = window
    with _cache_lock:
        _cache[key] = (time.time(), payload)
    return payload
