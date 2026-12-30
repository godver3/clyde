"""Clyde Recommends on Plex: one private collection per ticked user and library type.

Collection "Clyde Recommends" (owner) / "Clyde Recommends for <name>" (friends),
labelled clyde-rec-<server account id>. Privacy: every friend's plex.tv sharing
restriction gets `label!=clyde-rec-<every other id>` merged into their existing
filterMovies / filterTelevision; only the labels Clyde added are ever removed again.
The owner can't be filtered and sees every row (accepted).

Verified on a live server 2026-11-30 (a managed and a full Plex Home account):
  - `label!=<label>` in a user's filterMovies hides a collection carrying that label
    (the Collections tab), while every item stays visible; other users still see it.
    Plex capitalises collection labels; matching is case-insensitive.
  - The write is PUT https://plex.tv/api/users/{id} with filterMovies / filterTelevision as
    query params. plex.tv stores the value verbatim, so it's sent encoded (requests params)
    to keep strings like `label!=Music%20Archive` byte-identical. /api/v2/sharings 404s for
    Home users. Library access is unchanged by the write.
  - PMS reads `&` between conditions as AND and `|` as OR. A `label!=` joined with `|`
    hides nothing and voids the other condition, so Clyde only ever joins with `&` and
    refuses to touch a filter that already contains `|`.
  - Managed users with a parental preset (restrictionProfile little_kid/older_kid/teen)
    can't take label filters (Plex: the profile must be None); they're skipped.
Still assumed: a friend's server account id (viewer 'plex:<id>') equals their plex.tv id
(true for the Home accounts tested).
"""

import logging
import re
from datetime import datetime
from typing import Dict, List, Optional
from urllib.parse import unquote
import xml.etree.ElementTree as ET

import requests

from utilities import clyde_recommends as cr

logger = logging.getLogger(__name__)

PLEX_TV = 'https://plex.tv'
OWNER_NAME = 'Clyde Recommends'
LABEL_PREFIX = 'clyde-rec-'
_TYPE = {'movie': 'movie', 'show': 'tv'}   # Plex section type -> engine media type


def label_for(uid: str) -> str:
    return f'{LABEL_PREFIX}{uid}'


def collection_name(viewer: dict) -> str:
    return OWNER_NAME if viewer.get('is_main') else f"{OWNER_NAME} for {viewer['name']}"


# ── plex.tv sharing filters ──────────────────────────────────────────────────

class UnsafeFilter(ValueError):
    """A restriction Clyde can't extend without weakening it (it uses `|`, which Plex reads as OR)."""


_CONDITION_SPLIT = re.compile(r'[&|]')


def parse_filter(raw: Optional[str]) -> Dict[str, List[str]]:
    """Read-only view: 'label!=a%2Cb&contentRating=G' -> {'label!': ['a', 'b'], 'contentRating': ['G']}.
    Values are decoded; `&` and `|` are both understood (Plex Web writes `&`, plexapi `|`)."""
    out: Dict[str, List[str]] = {}
    for part in _CONDITION_SPLIT.split(raw or ''):
        key, sep, vals = part.partition('=')
        if key and sep:
            out.setdefault(key, []).extend(v for v in unquote(vals).split(',') if v)
    return out


def _same(a: str, b: str) -> bool:
    return unquote(a).casefold() == unquote(b).casefold()


def _split_values(vals: str) -> tuple:
    """(values kept raw, the separator this condition already uses)."""
    sep = '%2C' if '%' in vals else ','   # encoded values (Plex Web, plexapi) get an encoded comma
    parts = re.split(r'%2[cC]|,', vals) if vals else []
    return [v for v in parts if v], sep


def merge_filter(raw: Optional[str], previously_added: List[str], wanted: List[str]) -> tuple:
    """(new filter string, labels Clyde added that weren't already the user's own).

    Every condition and value Clyde didn't add stays byte-identical. Clyde's labels go into
    the first `label!` condition, or a new one ANDed on with `&`. Labels in previously_added
    are removed first. Raises UnsafeFilter when the filter contains `|` (OR) and would change.
    """
    raw = raw or ''
    conds = [c for c in raw.split('&')] if raw else []
    out, label_idx, present = [], None, []
    for c in conds:
        key, eq, vals = c.partition('=')
        if key == 'label!' and eq:
            values, vsep = _split_values(vals)
            kept = [v for v in values if not any(_same(v, p) for p in previously_added)]
            if not kept:
                continue
            present.extend(kept)
            c = 'label!=' + vsep.join(kept) if kept != values else c
            if label_idx is None:
                label_idx = len(out)
        out.append(c)
    added = [w for w in wanted if not any(_same(w, p) for p in present)]
    if added:
        if label_idx is None:
            out.append('label!=' + ','.join(added))
        else:
            key, _, vals = out[label_idx].partition('=')
            vsep = _split_values(vals)[1]
            out[label_idx] = f'{key}={vals}{vsep}' + vsep.join(added)
    new = '&'.join(out)
    if new != raw and '|' in raw:
        raise UnsafeFilter("this user's restrictions use OR (|); Clyde won't change them")
    return new, added


def _tv_headers(token: str) -> dict:
    return {'X-Plex-Token': token, 'Accept': 'application/xml'}


def _restriction_profiles(token: str) -> Dict[str, str]:
    """{home user id: restrictionProfile or ''}; {} when plex.tv can't say."""
    try:
        resp = requests.get(f'{PLEX_TV}/api/v2/home/users', timeout=30,
                            headers={'X-Plex-Token': token, 'Accept': 'application/json',
                                     'X-Plex-Client-Identifier': 'clyde-recommends'})  # 400 without it
        resp.raise_for_status()
        data = resp.json()
        users = data.get('users', []) if isinstance(data, dict) else data
        return {str(u.get('id')): u.get('restrictionProfile') or '' for u in users or []}
    except Exception as e:
        logger.debug(f"[ClydeRecommends] Home restriction profiles unavailable: {e}")
        return {}


def fetch_friends(token: str) -> List[dict]:
    resp = requests.get(f'{PLEX_TV}/api/users', headers=_tv_headers(token), timeout=30)
    resp.raise_for_status()
    profiles = _restriction_profiles(token)
    out = []
    for u in ET.fromstring(resp.content).iter('User'):
        out.append({'id': u.get('id'), 'name': u.get('title') or u.get('username'),
                    'username': u.get('username') or '',
                    'restricted': u.get('restricted') == '1',
                    'profile': profiles.get(str(u.get('id')), ''),
                    'filterMovies': u.get('filterMovies') or '', 'filterTelevision': u.get('filterTelevision') or ''})
    return out


def write_filters(token: str, uid: str, movies: str, television: str) -> None:
    """plex.tv stores the values verbatim; params= encodes them so they round-trip exactly."""
    requests.put(f'{PLEX_TV}/api/users/{uid}', headers=_tv_headers(token), timeout=30,
                 params={'filterMovies': movies, 'filterTelevision': television}).raise_for_status()


def apply_filters(state: dict, token: str, friends: List[dict], wanted_ids: List[str], messages: List[str]) -> bool:
    """Merge/restore label restrictions for every friend. Returns False when any friend could not be protected."""
    tracked = state.setdefault('filters', {})
    ok = True
    for f in friends:
        uid = f['id']
        if f.get('profile'):
            if [i for i in wanted_ids if i != uid]:
                # can't be filtered, so it would see everyone's rows: nobody gets one
                messages.append(f"{f['name']}: managed user with the '{f['profile']}' parental preset; "
                                f"Plex won't take label restrictions for it, so no rows are shown "
                                f"(remove the preset or stop sharing with it)")
                ok = False
            continue
        wanted = [label_for(i) for i in wanted_ids if i != uid]
        prev = tracked.get(uid) or {}
        try:
            new_m, add_m = merge_filter(f['filterMovies'], prev.get('movies', []), wanted)
            new_t, add_t = merge_filter(f['filterTelevision'], prev.get('television', []), wanted)
        except UnsafeFilter as e:
            messages.append(f"{f['name']}: {e}")
            if wanted:
                ok = False
            continue
        changed = new_m != f['filterMovies'] or new_t != f['filterTelevision']
        if changed:
            try:
                write_filters(token, uid, new_m, new_t)
            except Exception as e:
                messages.append(f"{f['name']}: could not update sharing restrictions ({e})")
                logger.warning(f"[ClydeRecommends] Filter update failed for {f['name']}: {e}")
                if wanted:
                    ok = False
                continue
        if add_m or add_t:
            tracked[uid] = {'movies': add_m, 'television': add_t}
        else:
            tracked.pop(uid, None)
    # friends we tracked who are no longer shared with: forget them
    known = {f['id'] for f in friends}
    for uid in [u for u in tracked if u not in known]:
        tracked.pop(uid)
    return ok


def protect_private_ids(extra_ids: List[str], timeout: float = 600) -> tuple:
    """(ok, messages): give every friend a restriction hiding everyone else's private
    label, for Recommends' ticked users plus extra_ids (per-friend watchlist collections).

    Runs under Recommends' lock and on its state, so neither feature takes the other's
    labels off. Raises when plex.tv or the ticked users can't be read: guessing a
    smaller set would remove labels that still hide someone's collection.
    """
    if not cr._run_lock.acquire(timeout=timeout):
        return False, ['Clyde Recommends is running; privacy filters will be checked next run']
    try:
        from database.plex_collections import _get_plex_credentials
        _, token = _get_plex_credentials()
        state = cr.load_state()
        ids = [_uid(v) for v in cr.selected_viewers() if v.get('source') == 'plex']
        ids += [str(i) for i in extra_ids if str(i) not in ids]
        messages: List[str] = []
        ok = apply_filters(state, token, fetch_friends(token), ids, messages)
        cr.save_state(state)
        return ok, messages
    finally:
        cr._run_lock.release()


# ── Plex collections ─────────────────────────────────────────────────────────

def _label_names(plex_url: str, token: str, rk: str) -> List[str]:
    from database.plex_preset_collections import _plex_get
    md = (_plex_get(plex_url, token, f'/library/metadata/{rk}').get('Metadata') or [{}])[0]
    return [l.get('tag') for l in md.get('Label') or []]


def ensure_label(plex_url: str, token: str, section: str, rk: str, label: str) -> None:
    if label in _label_names(plex_url, token, rk):
        return
    from database.plex_collections import _headers
    resp = requests.put(f'{plex_url}/library/sections/{section}/all', headers=_headers(token),
                        params={'type': 18, 'id': rk, 'label[0].tag.tag': label, 'label.locked': 1}, timeout=30)
    resp.raise_for_status()


RECENTLY_ADDED_HUBS = ('movie.recentlyadded', 'tv.recentlyadded')


def _promote(ctx: dict, section: str, rk: str, viewer: dict) -> None:
    """Show the row on the library's Recommended tab, right below "Recently Added in <library>" (not on Home)."""
    from database.plex_preset_collections import _hub_read, _hub_write
    flags = {'own_home': False, 'shared_home': False, 'recommended': True}
    hub = _hub_read(ctx, section, rk)
    if hub and all(hub[k] == flags[k] for k in flags):
        identifier = hub['identifier']
    else:
        identifier = _hub_write(ctx, section, rk, hub, flags)
    try:
        _place_after_recently_added(ctx, section, identifier)
    except Exception as e:
        logger.debug(f"[ClydeRecommends] Could not reorder hubs in section {section}: {e}")


def _place_after_recently_added(ctx: dict, section: str, identifier: str) -> None:
    from database.plex_collections import _headers
    from database.plex_preset_collections import _plex_get
    order = [h.get('identifier') for h in
             _plex_get(ctx['plex_url'], ctx['token'], f'/hubs/sections/{section}/manage', {}).get('Hub') or []]
    anchor = next((i for i in order if i in RECENTLY_ADDED_HUBS), None)
    if not anchor or identifier not in order or order.index(identifier) == order.index(anchor) + 1:
        return
    requests.put(f"{ctx['plex_url']}/hubs/sections/{section}/manage/{identifier}/move",
                 headers=_headers(ctx['token']), params={'after': anchor}, timeout=30).raise_for_status()


def _sync_collection(ctx, state, viewer, section, lib_type, ranked, existing) -> int:
    from database.plex_collections import (_create_collection, _get_collection_items, _add_items_to_collection,
                                           _remove_item_from_collection, _arrange_items_in_order, _get_section_id_map)
    url, token = ctx['plex_url'], ctx['token']
    id_map = _get_section_id_map(url, token, section, lib_type)
    mt = _TYPE[lib_type]
    desired, seen = [], set()
    for item in ranked:
        key = item['key']
        rk = id_map.get('tmdb:' + key[1]) if key[0] == mt else None
        if rk and rk not in seen:
            seen.add(rk)
            desired.append(rk)
        if len(desired) >= cr.ROW_SIZE:
            break
    name = collection_name(viewer)
    skey = f"{viewer['id']}|{section}"
    entry = state.setdefault('plex', {}).get(skey) or {}
    rk = entry.get('rk')
    if not rk:
        if name in existing:
            raise RuntimeError(f"a collection named '{name}' already exists and isn't Clyde's; left alone")
        rk = _create_collection(url, token, section, name, lib_type, sort_prefix='')
        existing[name] = rk
        # Track and label it before anything goes in: an unlabelled row is visible to every
        # friend, and an untracked one would look like someone else's on the next run.
        state['plex'][skey] = {'rk': rk, 'section': section, 'name': name, 'user': viewer['id']}
        ensure_label(url, token, section, rk, label_for(_uid(viewer)))
    current = _get_collection_items(url, token, rk)
    if set(desired) - set(current):
        _add_items_to_collection(url, token, ctx['machine_id'], rk, [x for x in desired if x not in current])
    for item_rk in [x for x in current if x not in desired]:
        _remove_item_from_collection(url, token, rk, item_rk)
    if current != desired:
        _arrange_items_in_order(url, token, rk, desired)
    state['plex'][skey] = {'rk': rk, 'section': section, 'name': name, 'user': viewer['id']}
    ensure_label(url, token, section, rk, label_for(_uid(viewer)))
    _promote(ctx, section, rk, viewer)
    return len(desired)


def _uid(viewer: dict) -> str:
    return viewer['id'].partition(':')[2]


def _delete_tracked(ctx, state, skey) -> None:
    from database.plex_preset_collections import _delete_collection
    entry = state['plex'][skey]
    _delete_collection(ctx['plex_url'], ctx['token'], entry['rk'])
    state['plex'].pop(skey)


def sync(state: dict, viewers: List[dict], now: datetime, users: dict, messages: List[str]) -> None:
    """Refresh the rows of ticked Plex viewers and remove everything for the rest."""
    tracked = state.setdefault('plex', {})
    if not viewers and not tracked and not state.get('filters'):
        return
    from database.plex_collections import _get_plex_credentials, _get_library_sections, _get_machine_id
    from database.plex_preset_collections import _section_collections
    plex_url, token = _get_plex_credentials()
    ctx = {'plex_url': plex_url, 'token': token, 'machine_id': None, 'sections': _get_library_sections(plex_url, token)}
    wanted_ids = [_uid(v) for v in viewers]
    # Per-friend watchlist collections use the same private labels: keep theirs too,
    # or this run would take them off every other friend's restriction.
    from database.plex_collections import private_friend_uids
    wanted_ids += [i for i in private_friend_uids() if i not in wanted_ids]

    # Every row (the owner's too) is visible to anyone without the label filters, so rows are
    # only made or refreshed once every friend is known to be filtered.
    try:
        friends = fetch_friends(token)
        friends_ok = apply_filters(state, token, friends, wanted_ids, messages)
    except Exception as e:
        # plex.tv unreachable: the filters written on earlier runs still stand, so existing
        # rows stay as they are; nothing new is made until it answers again
        messages.append(f'Could not read or update sharing restrictions, rows left as they were: {e}')
        logger.warning(f"[ClydeRecommends] plex.tv step failed: {e}")
        for v in viewers:
            users[v['id']] = {'name': v['name'], 'count': 0, 'last_refresh': None, 'error': True}
        return
    friend_ids = {f['id'] for f in friends}
    if not friends_ok and viewers:
        messages.append('Rows removed: a user above can\'t be given the privacy filter, '
                        'so they would see everyone\'s rows')

    keep = set()
    if viewers and friends_ok:
        ctx['machine_id'] = _get_machine_id(plex_url, token)
    existing_by_section = {}
    for v in viewers:
        uid = _uid(v)
        if not friends_ok or (not v.get('is_main') and uid not in friend_ids):
            reason = 'a user can\'t be filtered' if not friends_ok else 'not a plex.tv friend of this server'
            messages.append(f"{v['name']}: skipped ({reason})")
            continue
        try:
            ranked = cr.build_for_viewer(v['id'])
        except Exception as e:
            messages.append(f"{v['name']}: {e}")
            continue
        total, errored = 0, False
        for section, info in ctx['sections'].items():
            skey = f"{v['id']}|{section}"
            keep.add(skey)
            try:
                if section not in existing_by_section:
                    existing_by_section[section] = _section_collections(plex_url, token, section)
                total += _sync_collection(ctx, state, v, section, info['type'], ranked, existing_by_section[section])
            except Exception as e:
                errored = True
                messages.append(f"{v['name']} ({info['title']}): {e}")
                logger.warning(f"[ClydeRecommends] {v['name']} section {section} failed: {e}")
        users[v['id']] = {'name': v['name'], 'count': total, 'last_refresh': now.strftime('%Y-%m-%dT%H:%M:%S'),
                          'error': errored}

    for skey in [k for k in tracked if k not in keep]:
        try:
            _delete_tracked(ctx, state, skey)
        except Exception as e:
            messages.append(f"Could not remove {state['plex'][skey].get('name')}: {e}")
