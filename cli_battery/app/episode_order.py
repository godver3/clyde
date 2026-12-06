"""Per-show episode order.

A show normally uses its metadata source's default numbering: TVDB aired
order, or Trakt's (TMDB-based) order without a TVDB key. The show page can
switch it to another order (database/show_overrides.py, episode_order):

    'tvdb:<season type>'   a TVDB season type: dvd, absolute, alternate, ...
    'tmdb_group:<id>'      a TMDB episode group

seasons_in_show_order() is applied wherever cli_battery stores a show's
seasons, so every refresh keeps the chosen order.
"""
import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple
from urllib.parse import quote

from .logger_config import logger

DEFAULT = 'default'


def is_default_order(order: Optional[str]) -> bool:
    return not order or order in (DEFAULT, 'tvdb:default', 'tvdb:official')


def show_episode_order(imdb_id: Optional[str]) -> Optional[str]:
    """The show's chosen order, or None for the default."""
    if not imdb_id:
        return None
    try:
        from database.show_overrides import get_show_override
        order = get_show_override(imdb_id).get('episode_order')
    except Exception as e:
        logger.debug(f"Could not read episode order for {imdb_id}: {e}")
        return None
    return None if is_default_order(order) else order


def fetch_seasons_for_order(imdb_id: str, order: Optional[str]) -> Optional[dict]:
    """Seasons/episodes (specials included) in the given order; None if unavailable.

    The default order is whatever the active metadata client returns. A
    successful fetch is also stored (save_ordering) for seasons_for_order().
    """
    seasons = _fetch_seasons_for_order(imdb_id, order)
    if seasons:
        save_ordering(imdb_id, order, seasons)
    return seasons


def _fetch_seasons_for_order(imdb_id: str, order: Optional[str]) -> Optional[dict]:
    from . import tvdb_client, trakt_client
    if is_default_order(order):
        client = tvdb_client if tvdb_client.is_available() else trakt_client
        seasons, _ = client.get_show_seasons_and_episodes(imdb_id, include_specials=True)
        return seasons
    kind, _, value = order.partition(':')
    if kind == 'tvdb' and value:
        if not tvdb_client.is_available():
            logger.warning(f"Episode order {order} for {imdb_id} needs a TVDB API key")
            return None
        return tvdb_client.get_seasons_for_season_type(imdb_id, value)
    if kind == 'tmdb_group' and value:
        from .tmdb_episode_groups import get_seasons_for_episode_group
        return get_seasons_for_episode_group(value)
    logger.warning(f"Unknown episode order {order!r} for {imdb_id}")
    return None


# ─── Stored orders ───────────────────────────────────────────────────────────
#
# Every order fetched is kept in cli_battery's episode_orderings table, one row
# per episode with its IDs, so it survives restarts and orders can be joined by
# episode. Raw sqlite3 on purpose: fetches run inside battery's thread-scoped
# SQLAlchemy session, and a nested managed_session() would close it.

NO_TVDB_ID_KEY = 'tvdb_id_none_checked'   # same key as tmdb_episode_groups.NO_TVDB_ID_KEY
STORED_ORDER_MAX_AGE = timedelta(hours=1)   # as fresh as the in-memory caches before it
_WRITE_TIMEOUT = 5


def ordering_key(order: Optional[str]) -> str:
    """The stored name of an order. The default order depends on the client
    that fetched it, so it's stored per client."""
    if is_default_order(order):
        from . import tvdb_client
        return 'tvdb:default' if tvdb_client.is_available() else 'trakt:default'
    return order


def _battery_db_path() -> str:
    return os.path.join(os.environ.get('USER_DB_CONTENT', '/user/db_content'), 'cli_battery.db')


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _id_text(value) -> Optional[str]:
    return str(value) if value not in (None, '') else None


def save_ordering(imdb_id: str, order: Optional[str], seasons: dict) -> bool:
    """Replace the stored episodes of one order of a show; False if not stored.
    TVDB IDs already known for its TMDB episodes are kept, and also set on `seasons`."""
    if not imdb_id or not isinstance(seasons, dict):
        return False
    key = ordering_key(order)
    now = _utcnow().isoformat(sep=' ')
    known_tvdb, known_none = _stored_tvdb_ids(imdb_id, key)
    rows = []
    for s_num, s_data in seasons.items():
        try:
            s_num = int(s_num)
        except (TypeError, ValueError):
            continue
        if not isinstance(s_data, dict):
            continue
        for e_num, ep in (s_data.get('episodes') or {}).items():
            try:
                e_num = int(e_num)
            except (TypeError, ValueError):
                continue
            if not isinstance(ep, dict):
                continue
            if not ep.get('tvdb_id') and known_tvdb.get(_id_text(ep.get('tmdb_id'))):
                # Looked up once (fill_group_tvdb_ids); a refetched group doesn't carry it.
                # Set on the caller's copy too, so a fresh fetch comes back with it.
                ep['tvdb_id'] = known_tvdb[_id_text(ep.get('tmdb_id'))]
            elif not ep.get('tvdb_id') and known_none.get(_id_text(ep.get('tmdb_id'))):
                # TMDB had no TVDB ID for it when last asked: keep that note too
                ep.setdefault(NO_TVDB_ID_KEY, known_none[_id_text(ep.get('tmdb_id'))])
            rows.append((imdb_id, key, s_num, e_num, _id_text(ep.get('tvdb_id')), _id_text(ep.get('tmdb_id')),
                         json.dumps(ep, default=str), now))
    if not rows:
        return False
    path = _battery_db_path()
    if not os.path.exists(path):
        return False
    try:
        conn = sqlite3.connect(path, timeout=_WRITE_TIMEOUT)
    except sqlite3.Error as e:
        logger.debug(f"Could not open battery database to store order {key} for {imdb_id}: {e}")
        return False
    try:
        with conn:
            conn.execute('DELETE FROM episode_orderings WHERE imdb_id = ? AND ordering = ?', (imdb_id, key))
            conn.executemany(
                'INSERT INTO episode_orderings (imdb_id, ordering, season_number, episode_number, '
                'tvdb_id, tmdb_id, data, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)', rows)
        return True
    except sqlite3.Error as e:
        # Busy or not migrated yet: the order is simply fetched again next time
        logger.debug(f"Could not store order {key} for {imdb_id}: {e}")
        return False
    finally:
        conn.close()


def _stored_tvdb_ids(imdb_id: str, key: str) -> Tuple[dict, dict]:
    """For one stored order: (TMDB episode ID -> TVDB episode ID, TMDB episode ID ->
    date TMDB last said it has no TVDB ID for it)."""
    path = _battery_db_path()
    if not os.path.exists(path):
        return {}, {}
    try:
        conn = sqlite3.connect(f'file:{quote(path)}?mode=ro', uri=True, timeout=10)
    except sqlite3.Error:
        return {}, {}
    try:
        known, none = {}, {}
        for tmdb_id, tvdb_id, data in conn.execute(
                'SELECT tmdb_id, tvdb_id, data FROM episode_orderings WHERE imdb_id = ? AND ordering = ? '
                'AND tmdb_id IS NOT NULL', (imdb_id, key)):
            if tvdb_id:
                known[tmdb_id] = tvdb_id
            elif data and NO_TVDB_ID_KEY in data:
                try:
                    checked = json.loads(data).get(NO_TVDB_ID_KEY)
                except (TypeError, ValueError, AttributeError):
                    checked = None
                if checked:
                    none[tmdb_id] = checked
        return known, none
    except sqlite3.Error:
        return {}, {}
    finally:
        conn.close()


def fill_group_tvdb_ids(imdb_id: str, order: Optional[str], seasons: Optional[dict]) -> int:
    """Give a TMDB episode group's episodes their TVDB IDs, so the group joins
    TVDB's aired numbering on IDs. Group episodes carry only TMDB IDs, and
    titles can't stand in when they're one word (all of Death Note's are), so
    the scrape-time mapping joined nothing. One TMDB request per episode
    missing an ID; the result is stored, and save_ordering keeps it across
    refreshes. Returns how many IDs were added."""
    if not seasons or not order or not order.startswith('tmdb_group:'):
        return 0
    from . import tvdb_client
    if not tvdb_client.is_available():
        return 0   # aired numbering is TMDB's own then: no TVDB IDs to join on
    from .tmdb_episode_groups import recently_checked
    # Episodes TMDB said it has no TVDB ID for (save_ordering keeps that note) are
    # asked again only after a while, not on every hourly rebuild
    positions = [(s, e) for s, data in seasons.items() if isinstance(data, dict)
                 for e, ep in (data.get('episodes') or {}).items()
                 if isinstance(ep, dict) and not ep.get('tvdb_id') and not recently_checked(ep)]
    if not positions:
        return 0
    try:
        from .direct_api import DirectAPI
        from .tmdb_episode_groups import add_tvdb_ids
        metadata, _ = DirectAPI.get_show_metadata(imdb_id)
        tmdb_show_id = ((metadata or {}).get('ids') or {}).get('tmdb')
        if not tmdb_show_id:
            return 0
        added = add_tvdb_ids(tmdb_show_id, seasons, positions)
    except Exception as e:
        logger.warning(f"TVDB ID lookup for {imdb_id}'s episode group failed: {e}")
        return 0
    noted = sum(1 for s_num, e_num in positions
                if NO_TVDB_ID_KEY in (((seasons.get(s_num) or {}).get('episodes') or {}).get(e_num) or {}))
    if added or noted:
        # Also when only "TMDB has none" notes are new, so they stick
        save_ordering(imdb_id, order, seasons)
    if added:
        logger.info(f"Episode group {order} for {imdb_id}: added TVDB IDs to {added} of {len(positions)} episodes")
    return added


def stored_ordering(imdb_id: str, order: Optional[str]) -> Optional[Tuple[dict, datetime]]:
    """(seasons, fetched at UTC) of the stored order, shaped as a fetch returns
    it; None if not stored. Only reads the database."""
    path = _battery_db_path()
    if not imdb_id or not os.path.exists(path):
        return None
    key = ordering_key(order)
    try:
        conn = sqlite3.connect(f'file:{quote(path)}?mode=ro', uri=True, timeout=10)
    except sqlite3.Error:
        return None
    try:
        rows = conn.execute(
            'SELECT season_number, episode_number, data, fetched_at FROM episode_orderings '
            'WHERE imdb_id = ? AND ordering = ? ORDER BY season_number, episode_number', (imdb_id, key)).fetchall()
    except sqlite3.Error as e:
        logger.debug(f"Could not read stored order {key} for {imdb_id}: {e}")
        return None
    finally:
        conn.close()
    if not rows:
        return None
    seasons: dict = {}
    for s_num, e_num, data, _ in rows:
        try:
            ep = json.loads(data)
        except (TypeError, ValueError):
            continue
        seasons.setdefault(s_num, {'episodes': {}})['episodes'][e_num] = ep
    for season in seasons.values():
        season['episode_count'] = len(season['episodes'])
    fetched_at = min(datetime.fromisoformat(str(r[3])) for r in rows)
    return seasons, fetched_at


def seasons_for_order(imdb_id: str, order: Optional[str],
                      max_age: timedelta = STORED_ORDER_MAX_AGE) -> Optional[dict]:
    """An order's seasons: the stored copy if younger than max_age, else a
    fresh fetch, else the stored copy whatever its age (TVDB or TMDB down)."""
    stored = stored_ordering(imdb_id, order)
    if stored and _utcnow() - stored[1] < max_age:
        return stored[0]
    try:
        seasons = fetch_seasons_for_order(imdb_id, order)
    except Exception as e:
        logger.warning(f"Fetching episode order {order} for {imdb_id} failed: {e}")
        seasons = None
    if seasons:
        return seasons
    if stored:
        logger.info(f"Episode order {order} for {imdb_id} could not be fetched; "
                    f"using the copy stored {stored[1]:%Y-%m-%d %H:%M} UTC")
        return stored[0]
    return None


def seasons_in_show_order(imdb_id: str, seasons: Optional[dict]) -> Optional[dict]:
    """`seasons` (fetched in the default order) replaced by the show's chosen
    order, if it has one.

    None when the chosen order can't be fetched: callers then store nothing
    and keep the seasons they already have. Storing the default seasons would
    write aired numbering over a show kept in DVD/absolute/group numbering.
    """
    order = show_episode_order(imdb_id)
    if not order:
        return seasons
    try:
        ordered = fetch_seasons_for_order(imdb_id, order)
    except Exception as e:
        logger.error(f"Fetching episode order {order} for {imdb_id} failed: {e}", exc_info=True)
        ordered = None
    if not ordered:
        logger.warning(f"Episode order {order} unavailable for {imdb_id}; keeping the stored seasons this time")
        return None
    logger.info(f"Using episode order {order} for {imdb_id} ({len(ordered)} seasons)")
    return ordered


def list_episode_orders(imdb_id: str, tmdb_id=None) -> list:
    """Orders the show can use: [{'id', 'name', 'source'}], the default first."""
    from . import tvdb_client
    tvdb = tvdb_client.is_available()
    orders = [{'id': DEFAULT, 'name': 'Default (TVDB aired order)' if tvdb else 'Default (Trakt / TMDB order)',
               'source': 'tvdb' if tvdb else 'trakt'}]
    if tvdb:
        try:
            for season_type in tvdb_client.get_season_types(imdb_id):
                if season_type['type'] in ('official', 'default'):
                    continue
                orders.append({'id': f"tvdb:{season_type['type']}",
                               'name': f"{season_type['name']} (TVDB)", 'source': 'tvdb'})
        except Exception as e:
            logger.warning(f"Could not list TVDB orders for {imdb_id}: {e}")
    if tmdb_id:
        try:
            from .tmdb_episode_groups import list_episode_groups
            for group in list_episode_groups(tmdb_id):
                if not group.get('episode_count'):
                    continue
                orders.append({'id': f"tmdb_group:{group['id']}",
                               'name': f"{group['name']} — {group['type_name']}, {group['episode_count']} episodes (TMDB)",
                               'source': 'tmdb'})
        except Exception as e:
            logger.warning(f"Could not list TMDB episode groups for {imdb_id}: {e}")
    return orders


# Orders releases are commonly numbered in; the rest are listed as advanced
COMMON_ORDERS = (DEFAULT, 'tvdb:absolute')
MIN_AIRED_SHARE = 0.9
_COUNT_TTL = 3600
_counts: dict = {}   # (imdb_id, order) -> (read at, aired regular episodes or None)
_counts_lock = threading.Lock()


def _aired_episode_count(imdb_id: str, order: str) -> Optional[int]:
    """Regular episodes already aired in an order; None if it can't be fetched."""
    key = (imdb_id, order)
    with _counts_lock:
        hit = _counts.get(key)
    if hit and time.monotonic() - hit[0] < _COUNT_TTL:
        return hit[1]
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        seasons = seasons_for_order(imdb_id, order)
    except Exception as e:
        logger.warning(f"Could not count episodes of order {order} for {imdb_id}: {e}")
        return None
    if not seasons:
        return None
    count = sum(1 for number, season in seasons.items() if int(number) > 0
                for ep in (season.get('episodes') or {}).values()
                if not ep.get('first_aired') or str(ep['first_aired'])[:10] <= today)
    with _counts_lock:
        if len(_counts) > 500:
            _counts.clear()
        _counts[key] = (time.monotonic(), count)
    return count


def orders_to_offer(imdb_id: str, orders: list, current: Optional[str] = None) -> list:
    """`orders` as the request and show pickers list them: the common ones, then
    the others with 'advanced': True. An order missing many aired episodes (Naruto
    Shippuden's DVD order has 26 of 500) is left out, unless it is the show's
    current one or its episodes can't be counted. A few missing are fine: The
    Office's DVD order has 186 of 195 because it merges two-parters."""
    others = [o['id'] for o in orders if o['id'] != DEFAULT]
    if not others:
        return orders
    with ThreadPoolExecutor(max_workers=6) as pool:
        counts = dict(zip([DEFAULT, *others],
                          pool.map(lambda order: _aired_episode_count(imdb_id, order), [DEFAULT, *others])))
    aired = counts[DEFAULT]
    kept = [o for o in orders
            if o['id'] in (DEFAULT, current) or aired is None or counts[o['id']] is None or counts[o['id']] >= MIN_AIRED_SHARE * aired]
    kept = [{**o, 'advanced': o['id'] not in COMMON_ORDERS} for o in kept]
    return sorted(kept, key=lambda o: o['advanced'])
