"""Clyde Recommends: a private "unwatched titles from your library" row per user.

Engine (pure, testable) plus the daily entry point. Titles come from TMDB
recommendations seeded by the user's own watch history, kept ONLY when they are
already in the library and the user hasn't watched them. Display lives in
database/plex_clyde_recommends.py (Plex collections) and
utilities/clyde_recommends_emby.py (Jellyfin/Emby playlists). Silo has no API.

Settings (section 'Clyde Recommends', Settings → Media Server): clyde_recommends_enabled
(off by default) and one boolean per viewer, rec_user_<viewer id>, e.g. rec_user_plex:3.
Daily task: task_clyde_recommends.
State: clyde_recommends_state.json (never mixed with the preset-collection state,
so home rotation can't see or demote these rows).
"""

import json
import logging
import os
import threading
from datetime import datetime
from typing import Dict, List, Optional

from utilities.settings import get_setting

logger = logging.getLogger(__name__)

SETTINGS_SECTION = 'Clyde Recommends'
ROW_SIZE = 20
FINISHED_RATIO = 0.9   # a show counts as watched once this share of its library episodes is
CONTINUE_BONUS = 1.0   # partly watched shows stay, scored by their own taste weight times this
_STATE_FILE = os.path.join(os.environ.get('USER_CONFIG', '/user/config'), 'clyde_recommends_state.json')
_state_lock = threading.Lock()


# ── Settings / state ─────────────────────────────────────────────────────────

def enabled() -> bool:
    return bool(get_setting(SETTINGS_SECTION, 'clyde_recommends_enabled', False))


def user_setting_key(viewer_id: str) -> str:
    return f'rec_user_{viewer_id}'


_PLEX_USERS_TTL = 600
_plex_users_cache = {'at': 0.0, 'users': []}


def _plex_users() -> List[dict]:
    """Everyone the Plex server is shared with (friends and Home users), from plex.tv; cached
    10 minutes. Their ids match the server account ids viewer_history uses (verified)."""
    import time
    if time.time() - _plex_users_cache['at'] < _PLEX_USERS_TTL:
        return _plex_users_cache['users']
    users = []
    try:
        from database.plex_collections import _get_plex_credentials
        from database.plex_clyde_recommends import fetch_friends
        _url, token = _get_plex_credentials()
        if token:
            users = [{'id': f"plex:{f['id']}", 'name': f['name'] or f['id'], 'source': 'plex', 'is_main': False}
                     for f in fetch_friends(token) if f.get('id')]
    except Exception as e:
        logger.debug(f"[ClydeRecommends] plex.tv user list unavailable: {e}")
    _plex_users_cache.update(at=time.time(), users=users)
    return users


def candidate_viewers() -> List[dict]:
    """Viewers with watch history, plus every Plex user without any yet ('history': False);
    their row is filled with recently added titles until they watch something."""
    from utilities.viewer_history import get_viewers
    out = [dict(v, history=True) for v in get_viewers()]
    known = {v['id'] for v in out}
    for u in _plex_users():
        if u['id'] not in known:
            out.append(dict(u, history=False))
            known.add(u['id'])
    return out


def selected_viewers() -> List[dict]:
    """Ticked viewers from viewer_history ({'id', 'name', 'source', 'is_main'}); empty when the feature is off."""
    if not enabled():
        return []
    return [v for v in candidate_viewers() if get_setting(SETTINGS_SECTION, user_setting_key(v['id']), False)]


def load_state() -> dict:
    with _state_lock:
        try:
            with open(_STATE_FILE, 'r') as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError):
            return {}


def save_state(state: dict) -> None:
    with _state_lock:
        tmp = _STATE_FILE + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(state, f)
            os.replace(tmp, _STATE_FILE)
        except Exception as e:
            logger.error(f"[ClydeRecommends] Failed to save state: {e}")


def get_status() -> dict:
    state = load_state()
    return {
        'enabled': enabled(),
        'users': state.get('users') or {},
        'messages': state.get('messages') or [],
        'last_run': state.get('last_run'),
    }


# ── Engine ───────────────────────────────────────────────────────────────────

def rank_for_viewer(library: List[dict], watched: Dict[tuple, dict], recs: List[tuple],
                    available: Optional[set] = None, popular: Optional[Dict[tuple, tuple]] = None) -> List[dict]:
    """Rank library titles the viewer hasn't finished.

    library:   [{'key': (media_type, tmdb_id), 'title', 'collected_at', 'episodes'}]
    watched:   {(media_type, tmdb_id): {'items': distinct watched, 'plays'}}
    recs:      [(seed, [tmdb rec dicts in rank order])], seed = {'weight', 'title', 'verb', 'key'}
    available: optional set of keys that exist on the media server (anything else is dropped)
    popular:   {(media_type, tmdb_id): (viewers who watched it, total plays)} across the server

    Movies: dropped once watched. Shows: dropped once FINISHED_RATIO of the library's
    episodes are watched; a partly watched show stays and also earns its own taste
    weight ("Continue ..."). TMDB recommendations of the seeds come first; when they
    fill less than the library holds, the rest follows by how many people on the server
    watched it ("Popular on this server"), not by date added: Plex already has a
    Recently Added row right above.
    """
    by_key = {t['key']: t for t in library if available is None or t['key'] in available}
    score: Dict[tuple, float] = {}
    why: Dict[tuple, str] = {}

    def done(key):
        w = watched.get(key)
        if not w:
            return False
        if key[0] == 'movie':
            return True
        eps = by_key[key].get('episodes') or 0
        return eps > 0 and (w.get('items') or 0) >= FINISHED_RATIO * eps

    for seed, items in recs:
        for rank, rec in enumerate(items or []):
            key = (seed['key'][0], str(rec.get('id')))
            if key not in by_key or done(key):
                continue
            score[key] = score.get(key, 0.0) + seed['weight'] * (1 - rank / 40)
            if key not in why:
                why[key] = f"Because you {seed.get('verb', 'watched')} {seed.get('title')}"

    seed_weight = {s['key']: s['weight'] for s, _ in recs}
    for key, w in watched.items():
        if key in by_key and key[0] == 'tv' and not done(key):
            score[key] = score.get(key, 0.0) + CONTINUE_BONUS * seed_weight.get(key, 0.5)
            why[key] = f"Continue {by_key[key]['title']}"

    ranked = sorted(score, key=lambda k: score[k], reverse=True)
    popular = popular or {}
    rest = sorted((k for k in by_key if k not in score and not done(k)),
                  key=lambda k: (popular.get(k, (0, 0)), str(by_key[k].get('collected_at') or '')), reverse=True)
    out = []
    for key in ranked + rest:
        reason = why.get(key) or ('Popular on this server' if popular.get(key) else 'In your library')
        out.append({'key': key, 'title': by_key[key]['title'], 'score': round(score.get(key, 0.0), 3),
                    'reason': reason})
    return out


def _server_popularity() -> Dict[tuple, tuple]:
    """{(media_type, tmdb_id): (distinct viewers, total plays)} from everyone's watch history."""
    from utilities import viewer_history as vh
    counts: Dict[tuple, list] = {}
    try:
        for v in vh.get_viewers():
            for mt, tmdb_id, _imdb, _title, _at, plays, _items in vh.get_plays(v['id']):
                if mt in ('movie', 'tv') and tmdb_id:
                    c = counts.setdefault((mt, str(tmdb_id)), [0, 0])
                    c[0] += 1
                    c[1] += plays or 1
    except Exception as e:
        logger.debug(f"[ClydeRecommends] Server popularity unavailable: {e}")
    return {k: tuple(v) for k, v in counts.items()}


def _library() -> List[dict]:
    """Collected movies and shows (tmdb id, newest collected_at, collected episode count)."""
    from database.core import get_db_connection
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT type, tmdb_id, MAX(title), MAX(collected_at), COUNT(*) FROM media_items "
            "WHERE state = 'Collected' AND tmdb_id IS NOT NULL AND tmdb_id != '' "
            "AND type IN ('movie', 'episode') GROUP BY type, tmdb_id").fetchall()
    finally:
        conn.close()
    return [{'key': ('movie' if t == 'movie' else 'tv', str(tmdb)), 'title': title or str(tmdb),
             'collected_at': at, 'episodes': n if t != 'movie' else 1} for t, tmdb, title, at, n in rows]


def _watched_map(viewer: str, api_key: str) -> Dict[tuple, dict]:
    from utilities import library_recommendations as lr
    watched, unresolved = {}, {}
    for mt, tmdb_id, imdb_id, _title, _at, plays, items in lr._history(viewer):
        if tmdb_id:
            watched[(mt, str(tmdb_id))] = {'plays': plays or 1, 'items': items or 1}
        elif imdb_id:
            unresolved.setdefault(imdb_id, []).append((mt, plays, items))
    if unresolved:
        resolved = lr._resolve_imdb(list(unresolved), api_key)
        for imdb_id, entries in unresolved.items():
            for mt, plays, items in entries:
                if imdb_id in resolved and resolved[imdb_id][0] == mt:
                    watched[(mt, resolved[imdb_id][1])] = {'plays': plays or 1, 'items': items or 1}
    return watched


def build_for_viewer(viewer_id: str, available: Optional[set] = None) -> List[dict]:
    """Full ranked list for one viewer ('plex:3', 'jellyfin:<id>'). The caller trims to ROW_SIZE."""
    from concurrent.futures import ThreadPoolExecutor
    from utilities import library_recommendations as lr
    api_key = str(get_setting('TMDB', 'api_key', '') or '').strip()
    viewer = lr._resolve_viewer(viewer_id)
    library = _library()
    popular = _server_popularity()
    if viewer is None:  # no watch history yet: what's popular with everyone else
        return rank_for_viewer(library, {}, [], available, popular)
    watched = _watched_map(viewer, api_key) if api_key else {}
    recs = []
    if api_key:
        seeds, _ = lr._collect_seeds(api_key, viewer)
        with ThreadPoolExecutor(max_workers=8) as ex:
            fetched = list(ex.map(lambda s: lr._seed_recommendations(s['key'], api_key), seeds))
        lr._save_file_cache()
        recs = list(zip(seeds, fetched))
    return rank_for_viewer(library, watched, recs, available, popular)


# ── Daily entry point ────────────────────────────────────────────────────────

_run_lock = threading.Lock()


def run(now: Optional[datetime] = None) -> dict:
    """Daily task / Run now / save: refresh every ticked user's row; tidy up what was switched off."""
    if not _run_lock.acquire(blocking=False):
        return {'success': False, 'message': 'Already running'}
    try:
        return _run(now)
    finally:
        _run_lock.release()


def _run(now: Optional[datetime] = None) -> dict:
    now = now or datetime.now()
    state = load_state()
    selected = selected_viewers()
    if not selected and not state.get('plex') and not state.get('emby'):
        return {'success': True, 'message': 'Clyde Recommends is off'}
    users = {}
    messages = []
    try:
        from database import plex_clyde_recommends
        plex_clyde_recommends.sync(state, [v for v in selected if v['source'] == 'plex'], now, users, messages)
    except Exception as e:
        logger.warning(f"[ClydeRecommends] Plex sync failed: {e}")
        messages.append(f'Plex: {e}')
    try:
        from utilities import clyde_recommends_emby
        clyde_recommends_emby.sync(state, [v for v in selected if v['source'] in ('jellyfin', 'emby')],
                                   now, users, messages)
    except Exception as e:
        logger.warning(f"[ClydeRecommends] Jellyfin/Emby sync failed: {e}")
        messages.append(f'Jellyfin/Emby: {e}')
    for v in selected:
        if v['source'] == 'silo':
            messages.append(f"{v['name']}: not supported on Silo")
    state['users'] = users
    state['messages'] = messages
    state['last_run'] = now.strftime('%Y-%m-%dT%H:%M:%S')
    save_state(state)
    return {'success': True, 'users': len(users), 'messages': messages}
