"""TVDB aired numbering vs. a show's chosen episode order.

Releases are named in TVDB's aired numbering. A show set to another order
(DVD, absolute, a TMDB episode group; cli_battery/app/episode_order.py)
numbers the same episodes differently: One Piece's DVD S15E01 is aired
S13E41, and a release named "S15E01" is aired S15E01, a different episode.
The scraper, filter and matcher translate through this mapping. Episodes are
joined by TVDB/TMDB episode ID, then by a unique absolute number, then by a
unique title (TMDB episode groups have neither).
"""
import logging
import re
import threading
import time
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

Position = Tuple[int, int]

_ORDER_TTL = 60          # how long a show's chosen order is trusted before it is read again
_MAPPING_TTL = 3600
_FAILED_TTL = 300
# imdb_id -> (order read at, order, mapping built at, mapping)
_cache: Dict[str, Tuple[float, Optional[str], float, Optional['OrderMapping']]] = {}
_cache_lock = threading.Lock()


def _regular_episodes(seasons: Optional[Dict[Any, Any]]) -> Dict[Position, Dict[str, Any]]:
    out: Dict[Position, Dict[str, Any]] = {}
    for s_num, s_data in (seasons or {}).items():
        try:
            s_num = int(s_num)
        except (TypeError, ValueError):
            continue
        if s_num <= 0 or not isinstance(s_data, dict):
            continue
        for e_num, ep in (s_data.get('episodes') or {}).items():
            try:
                out[(s_num, int(e_num))] = ep if isinstance(ep, dict) else {}
            except (TypeError, ValueError):
                continue
    return out


def _ids(ep: Dict[str, Any]) -> Set[str]:
    return {f"{k[:4]}:{ep[k]}" for k in ('tvdb_id', 'tmdb_id') if ep.get(k)}


def _absolute(ep: Dict[str, Any]) -> Optional[int]:
    try:
        value = int(ep.get('absolute') or ep.get('absolute_number') or 0)
    except (TypeError, ValueError):
        return None
    return value or None


def _words(text: Optional[str]) -> List[str]:
    """Lower-cased words as release names write them: accents dropped, apostrophes joined."""
    text = unicodedata.normalize('NFKD', text or '')
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return [w for w in re.split(r'[^a-z0-9]+', re.sub(r"['\u2019`]", '', text.lower())) if w]


def _title_usable(words: List[str]) -> bool:
    """One-word and short two-word titles ("Rebirth", "The End", "Episode 5")
    are too common to identify an episode."""
    if len(words) < 2 or words[0] in ('episode', 'part', 'chapter'):
        return False
    return not (len(words) == 2 and len(''.join(words)) < 10)


def _unique_titles(eps: Dict[Position, Dict[str, Any]]) -> Dict[Tuple[str, ...], Position]:
    """Usable titles only one of these episodes has -> that episode."""
    by_title: Dict[Tuple[str, ...], List[Position]] = {}
    for pos, ep in eps.items():
        words = _words(ep.get('title'))
        if _title_usable(words):
            by_title.setdefault(tuple(words), []).append(pos)
    return {t: ps[0] for t, ps in by_title.items() if len(ps) == 1}


def _contains(words: List[str], want: List[str]) -> bool:
    return any(words[i:i + len(want)] == want for i in range(len(words) - len(want) + 1))


_SE_TOKEN_RE = re.compile(r'(?i)(?:^|[^a-z0-9])(?:s\d{1,4}(?:[ .]?ep?\d{1,4})?|\d{1,2}x\d{1,4}'
                          r'|season[ ._]\d{1,2}[ ._-]+episode[ ._]\d{1,4})(?=[^a-z0-9]|$)')


def _title_part(name: str) -> List[str]:
    """Words after the season/episode, where release names put the episode title."""
    m = _SE_TOKEN_RE.search(name or '')
    return _words(name[m.end():]) if m else []


class OrderMapping:
    """Regular-season episodes joined between aired numbering and the show's order."""

    def __init__(self, order_seasons: Optional[Dict[Any, Any]], aired_seasons: Optional[Dict[Any, Any]]):
        order_eps = _regular_episodes(order_seasons)
        aired_eps = _regular_episodes(aired_seasons)
        self.order_counts: Dict[int, int] = {}
        for s, _ in order_eps:
            self.order_counts[s] = self.order_counts.get(s, 0) + 1
        self.aired_by_season: Dict[int, List[int]] = {}
        for s, e in sorted(aired_eps):
            self.aired_by_season.setdefault(s, []).append(e)

        by_id: Dict[str, Position] = {}
        by_abs: Dict[int, List[Position]] = {}
        for pos, ep in order_eps.items():
            for key in _ids(ep):
                by_id.setdefault(key, pos)
            n = _absolute(ep)
            if n:
                by_abs.setdefault(n, []).append(pos)

        self.aired_to_order: Dict[Position, Position] = {}
        for pos, ep in aired_eps.items():
            target = next((by_id[k] for k in _ids(ep) if k in by_id), None)
            if target is None:
                n = _absolute(ep)
                if n and len(by_abs.get(n, [])) == 1:
                    target = by_abs[n][0]
            if target is not None:
                self.aired_to_order[pos] = target
        taken = set(self.aired_to_order.values())
        order_titles = _unique_titles({p: e for p, e in order_eps.items() if p not in taken})
        for title, pos in _unique_titles({p: e for p, e in aired_eps.items() if p not in self.aired_to_order}).items():
            if title in order_titles:
                self.aired_to_order[pos] = order_titles[title]
        self.order_to_aired: Dict[Position, Position] = {}
        for aired, order in self.aired_to_order.items():
            self.order_to_aired.setdefault(order, aired)
        self.order_positions: Set[Position] = set(order_eps)
        # The show's episode -> its titles, as either list writes them
        self._titles: Dict[Position, List[List[str]]] = {}
        for pos, ep in [*order_eps.items(),
                        *((self.aired_to_order[a], ep) for a, ep in aired_eps.items() if a in self.aired_to_order)]:
            words = _words(ep.get('title'))
            if _title_usable(words) and words not in self._titles.setdefault(pos, []):
                self._titles[pos].append(words)

    def order_of(self, season: int, episode: int) -> Optional[Position]:
        """The show's (season, episode) for aired S/E; None if aired has no such episode."""
        return self.aired_to_order.get((season, episode))

    def aired_of(self, season: int, episode: int) -> Optional[Position]:
        """Aired (season, episode) for the show's S/E; None if unknown."""
        return self.order_to_aired.get((season, episode))

    def aired_positions(self, seasons: Iterable[int], episodes: Iterable[int] = ()) -> Set[Position]:
        """Aired episodes a name covers: its seasons' listed episodes, or whole seasons."""
        episodes = list(episodes or [])
        positions: Set[Position] = set()
        for s in seasons or []:
            for e in (episodes or self.aired_by_season.get(s, [])):
                if (s, e) in self.aired_to_order:
                    positions.add((s, e))
        return positions

    def episodes_titled(self, name: str) -> Set[Position]:
        """The show's episodes whose title a release names. A title inside a
        longer one also named doesn't count."""
        words = _title_part(name)
        found = {pos: max(hits, key=len) for pos, titles in self._titles.items()
                 if (hits := [t for t in titles if _contains(words, t)])}
        return {p for p, t in found.items()
                if not any(len(o) > len(t) and _contains(o, t) for o in found.values())}

    def conflict(self, name: str, seasons: Iterable[int], episodes: Iterable[int],
                 wanted: Position) -> Optional[str]:
        """Why a release that matches `wanted` (the show's S/E) by aired numbers
        may still be another episode; None if it's fine.

        Not every group uses aired numbers: Dragon Ball Kai "S02E01" is a
        Buu episode in aired numbering and a Namek one in DVD numbering. The
        episode title decides when the release has one. Without it, numbers
        that name different episodes in the two numberings are rejected."""
        episodes = [e for e in episodes or [] if isinstance(e, int)]
        titled = self.episodes_titled(name) if len(episodes) == 1 else set()
        if titled:
            if wanted in titled:
                return None
            return f"Episode title is another episode's (S{min(titled)[0]}E{min(titled)[1]} in the show's order)"
        seasons = [s for s in seasons or [] if isinstance(s, int)]
        if not episodes:
            # A pack holds the wanted season in both readings, or its season isn't the
            # show's order's own number. Which file is which is settled by the matcher.
            own = sorted({s for s in seasons if self.order_counts.get(s)})
            if own and wanted[0] not in own:
                return f"Season(s) {own} are different episodes in aired numbering and in the show's episode order"
            return None
        for s in seasons:
            for e in episodes:
                meant = self.aired_to_order.get((s, e))
                if meant and (s, e) in self.order_positions and meant != (s, e):
                    return (f"S{s}E{e} is a different episode in aired numbering and in the show's "
                            f"episode order, and no episode title says which")
        return None

    def split_conflicting(self, results: List[Dict[str, Any]],
                          wanted: Tuple[int, Optional[int]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """(results to keep, results rejected by conflict() with their filter_reason)."""
        from scraper.functions.anime_utils import explicit_absolute_numbers
        kept, rejected = [], []
        for result in results:
            info = result.get('parsed_info') or {}
            name = result.get('original_title') or result.get('title') or ''
            seasons, episodes = info.get('seasons') or [], info.get('episodes') or []
            reason = None
            # "S13E01 (0422)": the absolute number already says which episode
            if not explicit_absolute_numbers(name, seasons, episodes, self.order_counts):
                reason = self.conflict(name, seasons, episodes, wanted)
            if reason:
                result['filter_reason'] = reason
                logging.info(f"Rejected: {reason}, for '{name}'")
                rejected.append(result)
            else:
                kept.append(result)
        return kept, rejected

    def order_seasons_held(self, aired_positions: Iterable[Position]) -> List[int]:
        """The show's seasons all of whose episodes are among aired_positions."""
        held: Dict[int, int] = {}
        for pos in set(aired_positions):
            target = self.aired_to_order.get(pos)
            if target:
                held[target[0]] = held.get(target[0], 0) + 1
        return sorted(s for s, n in held.items() if n >= self.order_counts.get(s, 0) > 0)


def order_mapping(imdb_id: Optional[str]) -> Optional[OrderMapping]:
    """The mapping for a show set to a non-default episode order; None for the
    default order, or when either episode list can't be fetched."""
    if not imdb_id:
        return None
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(imdb_id)
    if hit and now - hit[0] < _ORDER_TTL:
        return hit[3]

    from cli_battery.app.episode_order import fetch_seasons_for_order, show_episode_order
    order = show_episode_order(imdb_id)
    mapping = None
    built_at = now
    if order:
        if hit and hit[1] == order and hit[3] is not None and now - hit[2] < _MAPPING_TTL:
            mapping, built_at = hit[3], hit[2]
        elif hit and hit[1] == order and hit[3] is None and now - hit[2] < _FAILED_TTL:
            built_at = hit[2]
        else:
            try:
                order_seasons = fetch_seasons_for_order(imdb_id, order)
                aired_seasons = fetch_seasons_for_order(imdb_id, 'default')
                if order_seasons and aired_seasons:
                    mapping = OrderMapping(order_seasons, aired_seasons)
                    logging.info(f"Episode order {order} for {imdb_id}: "
                                 f"{len(mapping.aired_to_order)} aired episodes mapped")
            except Exception as e:
                logging.error(f"Could not map aired numbering to episode order {order} for {imdb_id}: {e}",
                              exc_info=True)
    with _cache_lock:
        if len(_cache) > 500:
            _cache.clear()
        _cache[imdb_id] = (now, order, built_at, mapping)
    return mapping


def clear_order_mapping_cache(imdb_id: Optional[str] = None) -> None:
    with _cache_lock:
        if imdb_id is None:
            _cache.clear()
        else:
            _cache.pop(imdb_id, None)
