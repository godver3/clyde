"""
Library cleanup: Maintainerr-style "Leaving Soon" flow for the media Clyde collected.

Rules (each with its own switch and day count) flag movies and shows nobody is
watching. Flagged titles show in a "Leaving Soon" collection (Plex, Jellyfin/Emby;
Silo has no collection, the Settings card lists them) and are deleted once they
have been flagged for ``grace_days`` and still match on that run. A title that stops
matching (watched again, excluded) leaves the list and its timer resets.

Candidates come from Clyde's own database (Collected movies and episodes grouped
into movies and shows), so the flow is the same whichever media server is used.
Watch data comes from utilities/viewer_history (Plex, Jellyfin/Emby and Silo).
Content sources don't protect a title by default (Seerr keeps fulfilled requests
"approved" forever, lists rarely drop titles); a deleted title goes on the manual
blacklist instead, so no source adds it back, and a Seerr request made after the
deletion lifts that entry. The opt-in ``protect_plex_watchlist`` setting keeps any
title still on an enabled Plex watchlist source (yours or a friend's). Whenever
Clyde cannot tell (no watch data), it does not delete.

Settings: config.json "Library Cleanup". State (flag timestamps, exclusions,
collection ids, last run): library_cleanup_state.json.
"""

import json
import logging
import math
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from utilities.settings import get_setting

logger = logging.getLogger(__name__)

SETTINGS_SECTION = 'Library Cleanup'
COLLECTION_NAME = 'Leaving Soon'
DEFAULT_GRACE_DAYS = 14
DEFAULT_MAX_DELETES = 25
HISTORY_FRESH_DAYS = 2          # viewer_history syncs every 6h; older means the sync stopped
# Source caches re-stamp a listed title every 6-18h, so an entry older than this
# means the title left the list (or, for the newest entry, the source stopped polling).
SOURCE_FRESH_DAYS = 3
PLEX_WATCHLIST_SOURCE_TYPES = ('My Plex Watchlist', 'Other Plex Watchlist', 'Plex Friends Watchlist',
                               'My Plex RSS Watchlist', 'My Friends Plex RSS Watchlist')
VIEWER_MODES = ('owner', 'any', 'all')

RULES = {
    'movie_watched_long_ago': {'type': 'movie', 'default_days': 365},
    'movie_never_watched': {'type': 'movie', 'default_days': 180},
    'show_watched_long_ago': {'type': 'show', 'default_days': 365},
    'show_never_watched': {'type': 'show', 'default_days': 180},
    'show_fully_watched': {'type': 'show', 'default_days': 0},
}

_STATE_FILE = os.path.join(os.environ.get('USER_CONFIG', '/user/config'), 'library_cleanup_state.json')
_state_lock = threading.RLock()  # re-entrant: _mutate holds it around load + save
_run_lock = threading.Lock()


# ── Settings ──────────────────────────────────────────────────────────────────

def _int(value, default, minimum=0):
    try:
        return max(minimum, int(float(value)))
    except (TypeError, ValueError):
        return default


def load_config(overrides: Optional[dict] = None) -> dict:
    """Saved settings; `overrides` (same keys as the settings page) wins, for Preview of unsaved edits."""
    def _get(key, default):
        if overrides and key in overrides:
            return overrides[key]
        return get_setting(SETTINGS_SECTION, key, default)

    mode = str(_get('viewer_mode', 'all') or 'all').lower()
    rules = {}
    for name, meta in RULES.items():
        rules[name] = {
            'enabled': bool(_get(f'{name}_enabled', False)),
            'days': _int(_get(f'{name}_days', meta['default_days']),
                         meta['default_days']),
        }
    return {
        'enabled': bool(_get('enabled', False)),
        'viewer_mode': mode if mode in VIEWER_MODES else 'all',
        'grace_days': _int(_get('grace_days', DEFAULT_GRACE_DAYS),
                           DEFAULT_GRACE_DAYS, minimum=1),
        'max_deletes_per_run': _int(_get('max_deletes_per_run', DEFAULT_MAX_DELETES),
                                    DEFAULT_MAX_DELETES, minimum=0),
        'rules': rules,
        'protect_plex_watchlist': bool(_get('protect_plex_watchlist', False)),
    }


# ── State ─────────────────────────────────────────────────────────────────────

def _load_state() -> dict:
    with _state_lock:
        try:
            with open(_STATE_FILE, 'r') as f:
                state = json.load(f)
                return state if isinstance(state, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError):
            return {}


def _save_state(state: dict) -> None:
    with _state_lock:
        tmp = _STATE_FILE + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(state, f)
            os.replace(tmp, _STATE_FILE)
        except Exception as e:
            logger.error(f"[LibraryCleanup] Failed to save state: {e}")


def _mutate(fn):
    """Read-modify-write of the state file under one lock, so the page (exclusions,
    Allow again) and a run in progress never overwrite each other's changes."""
    with _state_lock:
        state = _load_state()
        result = fn(state)
        _save_state(state)
        return result


# Keys a run owns; everything else (exclusions, earlier deleted entries) is the page's.
_RUN_KEYS = ('flagged', 'managed', 'jellyfin_collection_id', 'last_run', 'last_summary')


def _commit(run_state: dict, new_deleted: Optional[List[dict]] = None) -> None:
    """Write a run's own keys onto the CURRENT file; titles it deleted go on the front of the list."""
    def apply(disk):
        for k in _RUN_KEYS:
            if k in run_state:
                disk[k] = run_state[k]
            else:
                disk.pop(k, None)
        if new_deleted:
            disk['deleted'] = (list(new_deleted) + list(disk.get('deleted') or []))[:DELETED_HISTORY]
    _mutate(apply)


def get_status() -> dict:
    state = _load_state()
    cfg = load_config()
    flagged = []
    now = datetime.now()
    for key, e in (state.get('flagged') or {}).items():
        first = _parse_dt(e.get('first_flagged')) or now
        flagged.append({
            'key': key, 'title': e.get('title'), 'type': e.get('type'), 'year': e.get('year'),
            'imdb': e.get('imdb'), 'tmdb': e.get('tmdb'),
            'reasons': e.get('reasons') or [], 'first_flagged': e.get('first_flagged'),
            'days_left': _days_left(first, now, cfg['grace_days']),
        })
    flagged.sort(key=lambda x: (x['days_left'], x['title'] or ''))
    return {
        'enabled': cfg['enabled'], 'server': detect_server(),
        'last_run': state.get('last_run'), 'last_summary': state.get('last_summary') or {},
        'flagged': flagged, 'exclusions': list(state.get('exclusions') or []),
        'deleted': _deleted_with_block_state(state),
    }


# ── Exclusions ────────────────────────────────────────────────────────────────

def _norm_type(t) -> str:
    t = str(t or '').lower()
    return 'show' if t in ('show', 'tv', 'series', 'episode') else 'movie'


def add_exclusion(media_type, imdb=None, tmdb=None, title='') -> dict:
    imdb = str(imdb or '').strip()
    tmdb = str(tmdb or '').strip()
    if not imdb and not tmdb:
        raise ValueError('An IMDb or TMDB id is required')
    entry = {'type': _norm_type(media_type), 'imdb': imdb, 'tmdb': tmdb, 'title': title or ''}

    def apply(state):
        excl = state.setdefault('exclusions', [])
        if not any(is_excluded({'type': entry['type'], 'imdb': imdb, 'tmdb': tmdb}, [e]) for e in excl):
            excl.append(entry)
    _mutate(apply)
    return entry


def remove_exclusion(media_type, imdb=None, tmdb=None) -> bool:
    probe = {'type': _norm_type(media_type), 'imdb': str(imdb or ''), 'tmdb': str(tmdb or '')}

    def apply(state):
        excl = state.get('exclusions') or []
        keep = [e for e in excl if not is_excluded(probe, [e])]
        if len(keep) == len(excl):
            return False
        state['exclusions'] = keep
        return True
    return _mutate(apply)


def is_excluded(item: dict, exclusions) -> bool:
    for e in exclusions or []:
        if _norm_type(e.get('type')) != item.get('type'):
            continue
        if (e.get('imdb') and e.get('imdb') == item.get('imdb')) or \
                (e.get('tmdb') and e.get('tmdb') == item.get('tmdb')):
            return True
    return False


# ── Time helpers ──────────────────────────────────────────────────────────────

def _parse_dt(value) -> Optional[datetime]:
    """Naive local datetime from a datetime, epoch number or ISO-ish string."""
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is None else \
            value.astimezone().replace(tzinfo=None)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip().replace('T', ' ').replace('Z', '')
    for fmt in ('%Y-%m-%d %H:%M:%S.%f', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(s[:26] if '.' in s else s[:19], fmt)
        except ValueError:
            continue
    return None


def _days_since(then: datetime, now: datetime) -> int:
    return int((now - then).total_seconds() // 86400)


def _days_left(first_flagged: datetime, now: datetime, grace_days: int) -> int:
    remaining = grace_days * 86400 - (now - first_flagged).total_seconds()
    return max(0, int(math.ceil(remaining / 86400)))


def item_key(media_type: str, imdb: str, tmdb: str) -> str:
    return f"{media_type}:{imdb}" if imdb else f"{media_type}:tmdb{tmdb}"


# ── Candidates from Clyde's database ──────────────────────────────────────────

def build_candidates(rows) -> List[dict]:
    """Group media_items rows into movies and shows.

    rows: dicts with id, type, imdb_id, tmdb_id, title, year, season_number,
    episode_number, added (collected timestamp). Shows count distinct collected
    episodes (several versions of an episode count once).
    """
    out: Dict[str, dict] = {}
    for r in rows:
        mtype = 'movie' if r.get('type') == 'movie' else 'show' if r.get('type') == 'episode' else None
        imdb = str(r.get('imdb_id') or '').strip()
        tmdb = str(r.get('tmdb_id') or '').strip()
        if not mtype or not (imdb or tmdb):
            continue
        key = item_key(mtype, imdb, tmdb)
        c = out.setdefault(key, {'key': key, 'type': mtype, 'imdb': imdb, 'tmdb': tmdb,
                                 'title': r.get('title') or '', 'year': r.get('year'),
                                 'added': None, 'db_ids': [], '_eps': set()})
        if not c['imdb'] and imdb:
            c['imdb'] = imdb
        if not c['tmdb'] and tmdb:
            c['tmdb'] = tmdb
        c['db_ids'].append(r.get('id'))
        added = _parse_dt(r.get('added'))
        if added and (c['added'] is None or added < c['added']):
            c['added'] = added
        if mtype == 'show':
            c['_eps'].add((r.get('season_number'), r.get('episode_number')))
    for c in out.values():
        c['leaf_count'] = len(c.pop('_eps')) if c['type'] == 'show' else 1
    return list(out.values())


def _load_candidates() -> List[dict]:
    from database.core import get_db_connection
    conn = get_db_connection()
    try:
        cur = conn.execute(
            "SELECT id, type, imdb_id, tmdb_id, title, year, season_number, episode_number, "
            "COALESCE(original_collected_at, collected_at) AS added FROM media_items "
            "WHERE type IN ('movie', 'episode') AND state IN ('Collected', 'Upgrading') "
            "AND COALESCE(ghostlisted, 0) = 0 AND (imdb_id IS NOT NULL OR tmdb_id IS NOT NULL)")
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    return build_candidates(rows)


def _rows_for_item(item: dict) -> List[int]:
    """Every media_items row of a title (any state), for deletion."""
    from database.core import get_db_connection
    mtype = 'movie' if item['type'] == 'movie' else 'episode'
    clauses, args = [], [mtype]
    if item.get('imdb'):
        clauses.append('imdb_id = ?')
        args.append(item['imdb'])
    if item.get('tmdb'):
        clauses.append('tmdb_id = ?')
        args.append(item['tmdb'])
    if not clauses:
        return []
    conn = get_db_connection()
    try:
        cur = conn.execute(f"SELECT id FROM media_items WHERE type = ? AND ({' OR '.join(clauses)})", args)
        return [int(r[0]) for r in cur.fetchall()]
    finally:
        conn.close()


# ── Watch data ────────────────────────────────────────────────────────────────

class PlayIndex:
    """Per-viewer watch records keyed by (media type, id kind, id)."""

    def __init__(self, viewers: List[str], owner: Optional[str]):
        self.viewers = list(viewers)
        self.owner = owner
        self.recs: Dict[str, dict] = {v: {} for v in viewers}

    def add(self, viewer, media_type, tmdb, imdb, last, items):
        mt = 'movie' if media_type == 'movie' else 'show'
        rec = {'last': _parse_dt(last), 'items': int(items or 1)}
        for kind, val in (('imdb', imdb), ('tmdb', tmdb)):
            if not val:
                continue
            slot = self.recs.setdefault(viewer, {})
            key = (mt, kind, str(val))
            old = slot.get(key)
            if old:
                if rec['last'] is None or old['last'] is None:
                    rec = dict(rec, last=None)
                else:
                    rec = dict(rec, last=max(rec['last'], old['last']))
                rec['items'] = max(rec['items'], old['items'])
            slot[key] = rec

    def lookup(self, viewer, item) -> Optional[dict]:
        slot = self.recs.get(viewer) or {}
        found = None
        for kind in ('imdb', 'tmdb'):
            val = item.get(kind)
            if val and (item['type'], kind, str(val)) in slot:
                rec = slot[(item['type'], kind, str(val))]
                if found is None:
                    found = dict(rec)
                else:  # same title via both ids: merge
                    found['items'] = max(found['items'], rec['items'])
                    found['last'] = None if (found['last'] is None or rec['last'] is None) \
                        else max(found['last'], rec['last'])
        return found


def _load_play_index() -> Optional[PlayIndex]:
    from utilities import viewer_history as vh
    viewers = vh.get_viewers()
    if not viewers:
        return None
    ids = [v['id'] for v in viewers]
    idx = PlayIndex(ids, vh.main_viewer_id())
    for vid in ids:
        for mt, tmdb, imdb, _title, last, _plays, items in vh.get_plays(vid):
            idx.add(vid, mt, tmdb, imdb, last, items)
    return idx


def _history_stale(now: datetime) -> Optional[str]:
    """A message when viewer history hasn't synced lately: old plays would make
    titles look unwatched, so the run changes nothing."""
    from utilities import viewer_history as vh
    path = vh._db_path()
    if not os.path.exists(path):
        return None  # handled as "no watch history yet"
    synced = datetime.fromtimestamp(os.path.getmtime(path))
    if now - synced > timedelta(days=HISTORY_FRESH_DAYS):
        return (f"Watch history last synced {synced:%Y-%m-%d %H:%M}; turn on the 'Viewer history for "
                f"recommendations' task (needs a TMDB key). Nothing was changed")
    return None


# ── Rule evaluation (pure) ────────────────────────────────────────────────────

def _selected(index: PlayIndex, mode: str) -> List[str]:
    return [index.owner] if mode == 'owner' and index.owner else \
        [] if mode == 'owner' else list(index.viewers)


def _latest(recs) -> tuple:
    """(latest play datetime, date_known) over records."""
    known = [r['last'] for r in recs if r['last'] is not None]
    return (max(known) if known else None), len(known) == len(recs)


def evaluate_item(item: dict, cfg: dict, index: PlayIndex, now: datetime) -> List[dict]:
    """Rules this title matches: [{'rule', 'text'}]. Empty list = keep."""
    mode = cfg['viewer_mode']
    sel = _selected(index, mode)
    if not sel:
        return []
    out = []
    recs = {v: index.lookup(v, item) for v in index.viewers}
    sel_recs = [recs[v] for v in sel if recs.get(v)]
    all_recs = [r for r in recs.values() if r]

    for rule, meta in RULES.items():
        if meta['type'] != item['type']:
            continue
        rcfg = cfg['rules'][rule]
        if not rcfg['enabled']:
            continue
        days = rcfg['days']

        if rule.endswith('watched_long_ago') and not rule.endswith('never_watched'):
            if mode == 'owner':
                pool = sel_recs
                ok = bool(pool)
            elif mode == 'any':
                pool, ok = all_recs, bool(all_recs)
            else:
                pool, ok = all_recs, len(all_recs) == len(index.viewers) and bool(all_recs)
            if not ok:
                continue
            last, known = _latest(pool)
            if not known or last is None:
                continue  # a play with no date: can't call it old
            ago = _days_since(last, now)
            if ago > days:
                who = {'owner': 'the account owner', 'any': 'anyone', 'all': 'everyone'}[mode]
                out.append({'rule': rule, 'text': f"Last watched {ago} days ago by {who} (limit {days})"})

        elif rule.endswith('never_watched'):
            added = item.get('added')
            if not added:
                continue
            in_lib = _days_since(added, now)
            played = bool(sel_recs) if mode == 'owner' else bool(all_recs)
            if not played and in_lib > days:
                out.append({'rule': rule, 'text': f"Never watched, in the library {in_lib} days (limit {days})"})

        elif rule == 'show_fully_watched':
            total = int(item.get('leaf_count') or 0)
            if total <= 0:
                continue
            if mode == 'owner':
                done = [r for r in sel_recs if r['items'] >= total]
                ok = bool(done)
            elif mode == 'any':
                done = [r for r in all_recs if r['items'] >= total]
                ok = bool(done)
            else:
                done = [r for r in all_recs if r['items'] >= total]
                ok = len(done) == len(index.viewers) and bool(done)
            if not ok:
                continue
            text = f"Every episode watched ({total}/{total})"
            if days > 0:
                last, known = _latest(done)
                if not known or last is None:
                    continue
                ago = _days_since(last, now)
                if ago <= days:
                    continue
                text += f", last play {ago} days ago (limit {days})"
            out.append({'rule': rule, 'text': text})
    return out


# ── Plex watchlist protection (opt-in) ──────────────────────────────────────

class WatchlistIndex:
    """Titles on an enabled Plex watchlist source, from the per-source caches."""

    def __init__(self):
        self.ids: Dict[tuple, set] = {}   # (media type or None, 'imdb'/'tmdb', id) -> source names
        self.warnings: List[str] = []

    def add(self, media_type, imdb, tmdb, source: str):
        if imdb:
            self.ids.setdefault((media_type, 'imdb', str(imdb)), set()).add(source)
        if tmdb:
            self.ids.setdefault((media_type, 'tmdb', str(tmdb)), set()).add(source)

    def sources_for(self, item: dict) -> List[str]:
        found = set()
        for kind in ('imdb', 'tmdb'):
            val = item.get(kind)
            if val:
                for mt in (item['type'], None):
                    found |= self.ids.get((mt, kind, str(val)), set())
        return sorted(found)


_CACHE_KEY_RE = re.compile(r'^(imdb|tmdb)_(.+?)_(movie|tv)_')


def _entry_ids(key, entry):
    """(media type 'movie'/'show'/None, imdb, tmdb) of a content-source cache entry."""
    data = entry.get('data') if isinstance(entry, dict) else None
    data = data if isinstance(data, dict) else {}
    imdb, tmdb = data.get('imdb_id'), data.get('tmdb_id')
    mt = data.get('media_type') or data.get('type')
    m = _CACHE_KEY_RE.match(str(key))
    if m:
        if m.group(1) == 'imdb' and not imdb:
            imdb = m.group(2)
        if m.group(1) == 'tmdb' and not tmdb:
            tmdb = m.group(2)
        mt = mt or m.group(3)
    if mt == 'movie':
        mt = 'movie'
    elif mt in ('tv', 'show', 'episode', 'series'):
        mt = 'show'
    else:
        mt = None
    return mt, imdb, tmdb


def _is_plex_watchlist_source(source_id: str) -> bool:
    return str(source_id).rsplit('_', 1)[0] in PLEX_WATCHLIST_SOURCE_TYPES


def build_watchlist_index(sources: dict, caches: dict, now: datetime,
                          fresh_days: int = SOURCE_FRESH_DAYS) -> WatchlistIndex:
    """sources: {source_id: config}; caches: {source_id: cache dict, or None when there is no cache file}.

    A title whose cache entry was stamped within fresh_days is still on the watchlist.
    A source whose newest entry is older than that has stopped polling (token expired,
    offline), so every title it ever listed is kept: that protects only those titles and
    never holds back any other deletion. A source with no cache yet protects nothing.
    """
    idx = WatchlistIndex()
    cutoff = now - timedelta(days=fresh_days)
    for sid, conf in (sources or {}).items():
        if not isinstance(conf, dict) or not _is_plex_watchlist_source(sid):
            continue
        enabled = conf.get('enabled', False)
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() == 'true'
        if not enabled:
            continue
        name = str(conf.get('display_name') or sid)
        cache = caches.get(sid)
        if not cache:
            if cache is None:
                idx.warnings.append(f"Plex watchlist source '{name}' hasn't been checked yet, so it protects nothing")
            continue
        stamps = {k: _parse_dt(e.get('timestamp')) if isinstance(e, dict) else None for k, e in cache.items()}
        newest = max((t for t in stamps.values() if t), default=None)
        stale = newest is None or newest < cutoff
        if stale:
            idx.warnings.append(f"Plex watchlist source '{name}' hasn't refreshed since "
                                f"{newest.strftime('%Y-%m-%d') if newest else 'ever'}; "
                                f"keeping every title it has listed")
        for key, entry in cache.items():
            if stale or (stamps.get(key) and stamps[key] >= cutoff):
                idx.add(*_entry_ids(key, entry), source=name)
    return idx


def _load_watchlist_index(now: datetime) -> WatchlistIndex:
    from content_checkers.content_cache_management import load_source_cache, get_cache_file_path
    from utilities.settings import get_all_settings
    sources = (get_all_settings() or {}).get('Content Sources', {}) or {}
    sources = {k: v for k, v in sources.items() if isinstance(v, dict) and _is_plex_watchlist_source(k)}
    caches = {sid: load_source_cache(sid) if os.path.exists(get_cache_file_path(sid)) else None
              for sid in sources}
    return build_watchlist_index(sources, caches, now)


# ── Grace timer (pure) ────────────────────────────────────────────────────────

def plan_grace(matches: Dict[str, dict], flagged: dict, now: datetime, grace_days: int,
               max_deletes: int) -> dict:
    """Decide what stays flagged and what is due.

    matches: {key: {'item': candidate, 'reasons': [...]}} for titles matching this run.
    flagged: previous state {key: {'first_flagged': iso, ...}}.
    Returns {'flagged': new state, 'due': [keys to delete now (capped)], 'deferred': [due but over cap]}.
    A title missing from `matches` drops out of the flagged state (timer reset).
    """
    new = {}
    due = []
    for key, m in matches.items():
        item = m['item']
        prev = flagged.get(key) or {}
        first = _parse_dt(prev.get('first_flagged')) or now
        new[key] = {
            'first_flagged': first.strftime('%Y-%m-%dT%H:%M:%S'),
            'title': item.get('title'), 'type': item['type'], 'year': item.get('year'),
            'imdb': item.get('imdb'), 'tmdb': item.get('tmdb'),
            'reasons': [r['text'] for r in m['reasons']],
        }
        if (now - first) >= timedelta(days=grace_days):
            due.append((first, key))
    due.sort()
    keys = [k for _, k in due]
    return {'flagged': new, 'due': keys[:max_deletes], 'deferred': keys[max_deletes:]}


# ── Media server detection and display backends ───────────────────────────────

def detect_server() -> str:
    """'plex', 'jellyfin' (Jellyfin or Emby) or 'silo', from the same settings the
    deletion manager and Direct Mount use."""
    from utilities.silo_functions import is_silo_selected
    from utilities.direct_mount import is_direct_mount_jellyfin
    if is_silo_selected():
        return 'silo'
    if is_direct_mount_jellyfin():
        return 'jellyfin'
    if get_setting('File Management', 'file_collection_management', 'Plex') == 'Symlinked/Local' and \
            (get_setting('File Management', 'media_server_type', 'plex') or '').lower() == 'jellyfin':
        return 'jellyfin'
    return 'plex'


class _NoBackend:
    """Silo (no collections API): the Settings card list is the only display."""
    name = 'silo'

    def sync(self, flagged_items, state):
        return {'collections': 0}

    def drop(self, state):
        return None


class _PlexBackend:
    name = 'plex'

    def _ctx(self):
        from database.plex_collections import _get_plex_credentials, _get_library_sections, _get_machine_id
        plex_url, token = _get_plex_credentials()
        return {
            'plex_url': plex_url, 'token': token,
            'machine_id': _get_machine_id(plex_url, token),
            'sections': _get_library_sections(plex_url, token),
            'collections': {},
            'summary': {'created': 0, 'added': 0, 'removed': 0, 'deleted': 0, 'errors': []},
        }

    def sync(self, flagged_items, state):
        from database.plex_collections import _get_section_id_map
        from database.plex_preset_collections import _reconcile, _drop_collection, _section_collections
        ctx = self._ctx()
        managed = state.setdefault('managed', {})
        keep = set()
        for section_key, info in ctx['sections'].items():
            lib_type = 'movie' if info['type'] == 'movie' else 'show'
            wanted = [i for i in flagged_items if i['type'] == lib_type]
            if not wanted:
                continue
            id_map = _get_section_id_map(ctx['plex_url'], ctx['token'], section_key, info['type'])
            rks = []
            for i in wanted:
                rk = (i.get('imdb') and id_map.get(i['imdb'])) or (i.get('tmdb') and id_map.get('tmdb:' + i['tmdb']))
                if rk and rk not in rks:
                    rks.append(rk)
            if not rks:
                continue
            skey = f'{section_key}|{COLLECTION_NAME}'
            existing = ctx['collections'].get(section_key)
            if existing is None:
                existing = ctx['collections'][section_key] = _section_collections(
                    ctx['plex_url'], ctx['token'], section_key)
            if skey not in managed and COLLECTION_NAME in existing:
                # Someone else's "Leaving Soon" (made by hand or by Maintainerr): never touch it
                msg = (f"Library '{info.get('title') or section_key}' already has a '{COLLECTION_NAME}' "
                       f"collection Clyde didn't create; rename or delete it so Curtain Call can use the name")
                ctx['summary']['errors'].append(msg)
                logger.warning(f"[LibraryCleanup] {msg}")
                continue
            keep.add(_reconcile(ctx, section_key, info['type'], COLLECTION_NAME, rks, False,
                                'library_cleanup', state))
        for skey in list(managed):
            if skey not in keep:
                _drop_collection(ctx, skey, state)
        if ctx['summary']['errors']:
            raise RuntimeError('; '.join(ctx['summary']['errors']))
        return ctx['summary']

    def drop(self, state):
        from database.plex_preset_collections import _drop_collection
        managed = state.get('managed') or {}
        if not managed:
            return None
        ctx = self._ctx()
        for skey in list(managed):
            _drop_collection(ctx, skey, state)
        return ctx['summary']


class _JellyfinBackend:
    """Jellyfin/Emby BoxSet named "Leaving Soon" through the Collections API."""
    name = 'jellyfin'

    @staticmethod
    def _req(method, path, **kw):
        from utilities import jellyfin_direct as jf
        r = jf._request(method, path, **kw)
        r.raise_for_status()
        return r

    def _provider_map(self) -> dict:
        """{(type, kind, id): item id} for every movie and series on the server."""
        out = {}
        for inc, mt in (('Movie', 'movie'), ('Series', 'show')):
            start = 0
            while True:
                data = self._req('GET', '/Items', params={
                    'Recursive': 'true', 'IncludeItemTypes': inc, 'Fields': 'ProviderIds',
                    'StartIndex': start, 'Limit': 500}).json() or {}
                items = data.get('Items') or []
                for it in items:
                    for k, v in (it.get('ProviderIds') or {}).items():
                        if k.lower() in ('imdb', 'tmdb') and v:
                            out[(mt, k.lower(), str(v))] = it['Id']
                start += len(items)
                if not items or start >= int(data.get('TotalRecordCount') or 0):
                    break
        return out

    def _find_collection(self, state) -> Optional[str]:
        """Only the BoxSet Clyde created (its id is in state). A same-name BoxSet Clyde
        didn't create is someone else's: never adopt, change or delete it."""
        cid = state.get('jellyfin_collection_id')
        if not cid:
            return None
        items = self._req('GET', '/Items', params={'Ids': cid}).json().get('Items') or []
        return cid if items else None

    def _foreign_collection_exists(self) -> bool:
        data = self._req('GET', '/Items', params={
            'Recursive': 'true', 'IncludeItemTypes': 'BoxSet', 'SearchTerm': COLLECTION_NAME}).json() or {}
        return any((it.get('Name') or '') == COLLECTION_NAME for it in data.get('Items') or [])

    def sync(self, flagged_items, state):
        pmap = self._provider_map()
        wanted = []
        for i in flagged_items:
            jid = (i.get('imdb') and pmap.get((i['type'], 'imdb', i['imdb']))) or \
                  (i.get('tmdb') and pmap.get((i['type'], 'tmdb', i['tmdb'])))
            if jid and jid not in wanted:
                wanted.append(jid)
        cid = self._find_collection(state)
        if not wanted:
            self.drop(state)
            return {'collections': 0}
        if not cid:
            if self._foreign_collection_exists():
                raise RuntimeError(f"A '{COLLECTION_NAME}' collection Clyde didn't create already exists; "
                                   f"rename or delete it so Curtain Call can use the name")
            r = self._req('POST', '/Collections', params={'Name': COLLECTION_NAME, 'Ids': ','.join(wanted)})
            state['jellyfin_collection_id'] = (r.json() or {}).get('Id')
            return {'collections': 1, 'created': 1, 'added': len(wanted)}
        state['jellyfin_collection_id'] = cid
        current = {it['Id'] for it in (self._req('GET', '/Items', params={'ParentId': cid}).json().get('Items') or [])}
        add = [w for w in wanted if w not in current]
        remove = [c for c in current if c not in set(wanted)]
        if add:
            self._req('POST', f'/Collections/{cid}/Items', params={'Ids': ','.join(add)})
        if remove:
            self._req('DELETE', f'/Collections/{cid}/Items', params={'Ids': ','.join(remove)})
        return {'collections': 1, 'added': len(add), 'removed': len(remove)}

    def drop(self, state):
        cid = self._find_collection(state)
        if cid:
            self._req('DELETE', f'/Items/{cid}')
            logger.info("[LibraryCleanup] Removed the Leaving Soon collection")
        state.pop('jellyfin_collection_id', None)


def get_backend(server: str = None):
    server = server or detect_server()
    return {'plex': _PlexBackend, 'jellyfin': _JellyfinBackend}.get(server, _NoBackend)()


def _has_display_state(state) -> bool:
    return bool(state.get('managed') or state.get('jellyfin_collection_id'))


# ── Deletion ──────────────────────────────────────────────────────────────────

@contextmanager
def _queue_paused(reason: str):
    runner = None
    paused = False
    try:
        from routes.program_operation_routes import get_program_runner
        runner = get_program_runner()
        if runner and runner.is_running() and callable(getattr(runner, 'pause_queue', None)):
            runner.pause_info = {"reason_string": reason, "error_type": "SYSTEM_MAINTENANCE",
                                 "service_name": "Library Cleanup", "status_code": None, "retry_count": 0}
            runner.pause_queue()
            paused = True
    except Exception as e:
        logger.warning(f"[LibraryCleanup] Could not pause the queue: {e}")
    try:
        yield
    finally:
        if paused and callable(getattr(runner, 'resume_queue', None)):
            runner.resume_queue()


def _delete_title(manager, item: dict, db_ids: List[int], server: str) -> dict:
    """A full delete like the library delete routes with every box ticked: media server,
    files, symlinks, and the release itself (torrent off debrid and cli_mount, NZB off the
    usenet provider / mount; one shared with a title outside this delete is kept). No
    content-source removal: the title is blacklisted after instead. Plex also gets the
    title-level removal the delete-show/delete-movie routes use."""
    kwargs = dict(
        item_ids=db_ids, blacklist=False, delete_from_media_server=True, delete_files=True,
        delete_from_debrid=True, delete_symlinks=True, clear_cache=False,
        remove_from_content_source=False, remove_original_files=True, remove_climount_entries=True,
        force_delete_parent_folder=True,
    )
    if server == 'plex':
        kwargs.update(plex_deletion_type=item['type'], plex_content_title=item.get('title'),
                      plex_imdb_id=item.get('imdb') or None,
                      plex_tmdb_id=item.get('tmdb') or None)
    return manager.delete_multiple_items(**kwargs)


DELETED_HISTORY = 200  # how many deleted titles the page remembers
BLACKLIST_LABEL = 'Curtain Call'  # shown on the Blacklist page next to entries Curtain Call added


def _block_readd(item: dict) -> Optional[str]:
    """Put a deleted title on Clyde's manual blacklist so no content source adds it back.

    Shows go on as every season (same as the library delete routes), so a new season
    can't bring them back either. Returns 'curtain:<id>' when Curtain Call added the entry,
    'you:<id>' when you had already blacklisted it yourself, or None when it couldn't be blocked.
    """
    from database.manual_blacklist import add_to_manual_blacklist, get_manual_blacklist, find_by_tmdb
    blocked_id = item.get('imdb') or item.get('tmdb')
    if not blocked_id:
        return None
    try:
        existing = get_manual_blacklist().get(str(blocked_id))
        if not existing and item.get('tmdb'):
            mine_key, existing = find_by_tmdb(item['tmdb'], item['type'])
            blocked_id = mine_key or blocked_id
        if existing and existing.get('added_by') != BLACKLIST_LABEL:
            return f'you:{blocked_id}'  # covered already; Allow again must not remove your entry
        add_to_manual_blacklist(imdb_id=str(blocked_id), media_type='movie' if item['type'] == 'movie' else 'episode',
                                title=item.get('title') or '', year=str(item.get('year') or ''),
                                added_by=BLACKLIST_LABEL, tmdb_id=item.get('tmdb') or None)
        return f'curtain:{blocked_id}'
    except Exception as e:
        logger.warning(f"[LibraryCleanup] Could not blacklist '{item.get('title')}': {e}")
        return None


def _deleted_with_block_state(state: dict) -> List[dict]:
    """The deleted list for the page, noting entries whose blacklist entry is gone
    (re-requested in Seerr, or removed on the Blacklist page)."""
    from database.manual_blacklist import get_manual_blacklist
    bl = get_manual_blacklist()
    out = []
    for d in state.get('deleted') or []:
        d = dict(d)
        if d.get('blocked_id') and d['blocked_id'] not in bl:
            d['blocked_id'] = None
            d['lifted'] = True
        out.append(d)
    return out


def allow_again(key: str) -> dict:
    """Undo the re-add block for a title Curtain Call deleted (removes it from the manual blacklist)."""
    from database.manual_blacklist import remove_from_manual_blacklist, get_manual_blacklist

    def apply(state):
        entry = next((d for d in state.get('deleted') or [] if d.get('key') == key), None)
        if not entry:
            return {'success': False, 'message': 'Not in the deleted list'}
        bl = get_manual_blacklist().get(str(entry.get('blocked_id') or ''))
        if bl and bl.get('added_by') == BLACKLIST_LABEL:  # never remove an entry you added yourself
            remove_from_manual_blacklist(entry['blocked_id'])
        entry['blocked_id'] = None
        entry['allowed_at'] = datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
        return {'success': True, 'message': f"{entry.get('title') or key} can be added again by content sources"}
    return _mutate(apply)


def _make_manager():
    from utilities.deletion_manager import DeletionManager
    from debrid import get_debrid_provider
    return DeletionManager(debrid_provider=get_debrid_provider())


# ── Run ───────────────────────────────────────────────────────────────────────

def run_library_cleanup(dry_run: bool = False, overrides: Optional[dict] = None) -> dict:
    """Daily task / Run now (dry_run=True is Preview: nothing is written or deleted).

    overrides (Preview only) are unsaved settings from the page, used instead of the saved ones.
    """
    if not _run_lock.acquire(blocking=False):
        return {'success': False, 'message': 'Already running'}
    try:
        return _run(dry_run, overrides=overrides if dry_run else None)
    except Exception as e:
        logger.error(f"[LibraryCleanup] Run failed: {e}", exc_info=True)
        return {'success': False, 'message': str(e)}
    finally:
        _run_lock.release()


def _teardown(state: dict, server: str) -> None:
    if _has_display_state(state):
        try:
            get_backend(server).drop(state)
        except Exception as e:
            logger.warning(f"[LibraryCleanup] Could not remove the Leaving Soon collection: {e}")
    state['flagged'] = {}


def _run(dry_run: bool, now: datetime = None, overrides: Optional[dict] = None) -> dict:
    now = now or datetime.now()
    cfg = load_config(overrides)
    state = _load_state()
    server = detect_server()

    if not cfg['enabled'] and not dry_run:
        if state.get('flagged') or _has_display_state(state):
            _teardown(state, server)
            _commit(state)
            logger.info("[LibraryCleanup] Turned off: Leaving Soon collection removed, flags cleared")
        return {'success': True, 'message': 'Library cleanup is off'}

    active = [r for r, c in cfg['rules'].items() if c['enabled']]
    if not active:
        return {'success': True, 'message': 'No cleanup rule is switched on', 'dry_run': dry_run,
                'flagged': [], 'deleted': []}

    stale_history = _history_stale(now)
    if stale_history:
        logger.warning(f"[LibraryCleanup] {stale_history}")
        return {'success': False, 'message': stale_history, 'dry_run': dry_run}

    index = _load_play_index()
    if index is None or not _selected(index, cfg['viewer_mode']):
        msg = ('No watch history yet (Discover syncs it from your media server); nothing was changed'
               if index is None else 'The main viewer is unknown; nothing was changed')
        logger.warning(f"[LibraryCleanup] {msg}")
        return {'success': False, 'message': msg, 'dry_run': dry_run}

    # Content sources don't protect a title by default (Seerr keeps fulfilled requests
    # "approved" forever, lists rarely drop titles): the grace period, watching it or an
    # exclusion do. A deleted title is blacklisted so no source can add it back. Plex
    # watchlists can be opted in, since a watchlisted title is one someone still wants.
    exclusions = state.get('exclusions') or []
    candidates = _load_candidates()
    watchlist = _load_watchlist_index(now) if cfg.get('protect_plex_watchlist') else None
    for w in (watchlist.warnings if watchlist else []):
        logger.warning(f"[LibraryCleanup] {w}")

    matches: Dict[str, dict] = {}
    skipped = {'excluded': 0, 'watchlist': 0}
    on_watchlist = []   # matched a rule but kept because a Plex watchlist still lists it
    for c in candidates:
        reasons = evaluate_item(c, cfg, index, now)
        if not reasons:
            continue
        if is_excluded(c, exclusions):
            skipped['excluded'] += 1
            continue
        kept_by = watchlist.sources_for(c) if watchlist else []
        if kept_by:
            skipped['watchlist'] += 1
            on_watchlist.append({'title': c['title'], 'year': c.get('year'), 'type': c['type'],
                                 'sources': kept_by})
            continue
        matches[c['key']] = {'item': c, 'reasons': reasons}

    plan = plan_grace(matches, state.get('flagged') or {}, now, cfg['grace_days'], cfg['max_deletes_per_run'])
    due = list(plan['due'])

    def describe(key, action):
        m = matches[key]
        e = plan['flagged'][key]
        first = _parse_dt(e['first_flagged'])
        return {'key': key, 'title': m['item']['title'], 'year': m['item'].get('year'),
                'type': m['item']['type'], 'imdb': m['item'].get('imdb'), 'tmdb': m['item'].get('tmdb'),
                'reasons': e['reasons'], 'action': action,
                'first_flagged': e['first_flagged'],
                'days_left': _days_left(first, now, cfg['grace_days'])}

    due_set = set(due)
    listing = [describe(k, 'delete' if k in due_set else
                        'delete_next_run' if k in plan['deferred'] or (k in plan['due'] and k not in due_set)
                        else 'leaving')
               for k in matches]
    # titles that left the list this run
    released = [k for k in (state.get('flagged') or {}) if k not in matches]

    summary = {
        'success': True, 'dry_run': dry_run, 'server': server, 'run_at': now.strftime('%Y-%m-%dT%H:%M:%S'),
        'flagged': listing, 'released': len(released), 'skipped': skipped,
        'on_watchlist': sorted(on_watchlist, key=lambda i: str(i['title']).lower()),
        'watchlist_protection': watchlist is not None,
        'warnings': list(watchlist.warnings) if watchlist else [],
        'deleted': [], 'errors': [],
    }
    if dry_run:
        return summary

    # 1. Flags first, so a failing display backend or deletion never loses a timer.
    state['flagged'] = plan['flagged']
    _commit(state)

    # 2. Deletions: only titles past grace that matched on this very run.
    deleted_keys, excluded_now, new_deleted = [], [], []
    if due:
        try:
            manager = _make_manager()
            with _queue_paused('Library cleanup deleting expired Leaving Soon items'):
                for key in due:
                    item = matches[key]['item']
                    # excluded on the page while this run was going: keep it
                    if is_excluded(item, _load_state().get('exclusions') or []):
                        excluded_now.append(key)
                        logger.info(f"[LibraryCleanup] '{item['title']}' was excluded during the run; not deleting")
                        continue
                    ids = _rows_for_item(item)
                    if not ids:
                        logger.info(f"[LibraryCleanup] '{item['title']}' has no Clyde database rows; not deleting")
                        summary['errors'].append(f"{item['title']}: no Clyde database rows, skipped")
                        continue
                    try:
                        res = _delete_title(manager, item, ids, server)
                    except Exception as e:
                        summary['errors'].append(f"{item['title']}: {e}")
                        logger.error(f"[LibraryCleanup] Deleting '{item['title']}' failed: {e}", exc_info=True)
                        continue
                    if res.get('success'):
                        deleted_keys.append(key)
                        blocked = _block_readd(item)
                        by, _, bid = (blocked or '').partition(':')
                        record = {'key': key, 'title': item['title'], 'year': item.get('year'),
                                  'type': item['type'], 'imdb': item.get('imdb'), 'tmdb': item.get('tmdb'),
                                  'reasons': matches[key]['reasons'], 'deleted_at': summary['run_at'],
                                  'blocked_id': bid if by == 'curtain' else None,
                                  'blocked_by_you': by == 'you'}
                        new_deleted.insert(0, record)
                        summary['deleted'].append({'title': item['title'], 'type': item['type'],
                                                   'rows': len(ids), 'blocked': bool(blocked)})
                        if not blocked:
                            summary['errors'].append(f"{item['title']}: deleted, but could not be blacklisted "
                                                     f"(no IMDb/TMDB id), so a content source could add it again")
                        logger.info(f"[LibraryCleanup] Deleted '{item['title']}' ({len(ids)} rows), "
                                    f"re-add blocked: {bool(blocked)}")
                    else:
                        summary['errors'].append(f"{item['title']}: {(res.get('errors') or ['failed'])[0]}")
        except Exception as e:
            summary['errors'].append(f"Deletion failed: {e}")
            logger.error(f"[LibraryCleanup] Deletion step failed: {e}", exc_info=True)
    for key in deleted_keys + excluded_now:
        state['flagged'].pop(key, None)
    for entry in listing:
        if entry['key'] in deleted_keys:
            entry['action'] = 'deleted'
        elif entry['key'] in excluded_now:
            entry['action'] = 'excluded'
    skipped['excluded'] += len(excluded_now)

    # 3. Display. Failure here is logged and reported, flags already saved.
    remaining = [matches[k]['item'] for k in matches if k not in deleted_keys and k not in excluded_now]
    try:
        get_backend(server).sync(remaining, state) if (remaining or _has_display_state(state)) else None
    except Exception as e:
        summary['errors'].append(f"Leaving Soon collection: {e}")
        logger.warning(f"[LibraryCleanup] Could not update the Leaving Soon collection: {e}")

    state['last_run'] = summary['run_at']
    state['last_summary'] = {k: summary[k] for k in
                             ('run_at', 'server', 'released', 'skipped', 'warnings', 'errors')}
    state['last_summary'].update({'flagged': len(remaining), 'deleted': len(summary['deleted'])})
    _commit(state, new_deleted)
    logger.info(f"[LibraryCleanup] Done: {len(remaining)} leaving soon, {len(summary['deleted'])} deleted, "
                f"{len(summary['errors'])} errors")
    return summary
