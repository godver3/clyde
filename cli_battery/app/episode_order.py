"""Per-show episode order.

A show normally uses its metadata source's default numbering: TVDB aired
order, or Trakt's (TMDB-based) order without a TVDB key. The show page can
switch it to another order (database/show_overrides.py, episode_order):

    'tvdb:<season type>'   a TVDB season type: dvd, absolute, alternate, ...
    'tmdb_group:<id>'      a TMDB episode group

seasons_in_show_order() is applied wherever cli_battery stores a show's
seasons, so every refresh keeps the chosen order.
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Optional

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

    The default order is whatever the active metadata client returns.
    """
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
        seasons = fetch_seasons_for_order(imdb_id, order)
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
