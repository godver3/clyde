"""When an indexer scraper should spend an extra search (issue #632).

Season packs are often named "Season 1" rather than "S01", and anime
episodes "[Grp] Show - 07" with no season at all. Neither comes back from the
usual "Show S01" / "Show S01E07" searches. The extra searches that find them
cost API calls, so a scraper only runs one when its normal searches found
nothing of the kind: no pack for the season, or nothing for the episode.
"""
from typing import Any, Dict, Iterable, List, Optional


def _season_episode(result: Dict[str, Any]):
    """(seasons, episodes) of a result: the scraper's own parse when it has one,
    else a parse of its title."""
    pi = result.get('parsed_info') or {}
    if 'seasons' in pi or 'episodes' in pi:
        return list(pi.get('seasons') or []), list(pi.get('episodes') or [])
    title = result.get('title') or result.get('original_title') or ''
    if not title:
        return [], []
    try:
        from scraper.functions.ptt_parser import parse_with_ptt
        parsed = parse_with_ptt(title)
    except Exception:
        return [], []
    return list(parsed.get('seasons') or []), list(parsed.get('episodes') or [])


def has_season_pack(results: Iterable[Dict[str, Any]], season: Optional[int]) -> bool:
    """Whether any result is a pack of this season (the season, no episode)."""
    if season is None:
        return True
    for r in results or ():
        if not isinstance(r, dict):
            continue
        seasons, episodes = _season_episode(r)
        if int(season) in seasons and not episodes:
            return True
    return False


def has_episode(results: Iterable[Dict[str, Any]], season: Optional[int], episode: Optional[int],
                absolute: Optional[int] = None) -> bool:
    """Whether any result names this episode, by SxxEyy or by its absolute number."""
    if episode is None:
        return True
    for r in results or ():
        if not isinstance(r, dict):
            continue
        seasons, episodes = _season_episode(r)
        if episode in episodes and (not seasons or season is None or int(season) in seasons):
            return True
        if absolute is not None and absolute in episodes and not seasons:
            return True
    return False


def absolute_number(episode_formats: Optional[Dict[str, str]]) -> Optional[int]:
    """The absolute episode number from scraper.convert_anime_episode_format's output."""
    if not isinstance(episode_formats, dict):
        return None
    try:
        n = int(str(episode_formats.get('absolute') or '').strip())
    except ValueError:
        return None
    return n if n > 0 else None


def season_pack_query(title: str, season: int) -> str:
    return f'{title} Season {season}'


def absolute_query(title: str, absolute: int) -> str:
    return f'{title} {absolute:02d}'


__all__: List[str] = ['has_season_pack', 'has_episode', 'absolute_number',
                      'season_pack_query', 'absolute_query']
