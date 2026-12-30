"""Rank duplicate copies of one title by the quality of the file they point at.

current_score is not usable for this: it was stored when each copy was picked, against
the settings and rules of that day, so two copies' scores are not on one scale. Here
every copy in a group is scored now, by the scraper's own ranker, with one version's
settings.
"""

from typing import Any, Dict, List, Optional

# The parts of the ranker's score that describe the file. Title, year, episode and
# season pack scores are left out: they judge search results, and these files are
# already known to be the right title.
_QUALITY_PARTS = ('resolution_score', 'hdr_score', 'preferred_filter_score',
                  'foreign_language_penalty', 'extra_audio_bonus', 'audio_description_penalty')
_RESOLUTION_ORDER = {'2160p': 4, '1080p': 3, '720p': 2, 'sd': 1}


def _version_settings(item: Dict[str, Any], versions_config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    name = (item.get('version') or '').rstrip('*').strip()
    if name in versions_config:
        return versions_config[name]
    return next((config for key, config in versions_config.items() if key.lower() == name.lower()), None)


def _group_settings(items: List[Dict[str, Any]], versions_config: Dict[str, Any]) -> Dict[str, Any]:
    """Settings to score the whole group with: its version that allows the highest resolution."""
    from queues.config_manager import apply_version_defaults
    found = [settings for settings in (_version_settings(item, versions_config) for item in items) if settings]
    best = max(found, default={},
               key=lambda s: _RESOLUTION_ORDER.get(str(s.get('max_resolution') or '').lower(), 0))
    return apply_version_defaults(best)


def _parse_release(item: Dict[str, Any]):
    """(name, parsed info), from the first name that says what the resolution is.

    The file name goes first: original_scraped_torrent_title is not updated by upgrades.
    It still helps for files in packs, which can be named just "S01E01.mkv".
    """
    from scraper.functions.file_processing import get_resolution_rank, parse_torrent_info
    location = (item.get('location_on_disk') or '').replace('\\', '/').rsplit('/', 1)[-1]
    names = [name for name in (item.get('filled_by_file'), item.get('location_basename'), location,
                               item.get('original_scraped_torrent_title')) if name]
    parsed_names = []
    for name in names:
        parsed = dict(parse_torrent_info(name) or {})
        if parsed.get('resolution_rank'):
            return name, parsed
        parsed_names.append((name, parsed))
    name, parsed = parsed_names[0] if parsed_names else ('', {})
    if item.get('resolution'):
        parsed['resolution'] = item['resolution']
        parsed['resolution_rank'] = get_resolution_rank(item['resolution'])
    return name, parsed


def quality_score(item: Dict[str, Any], settings: Dict[str, Any], preferred_language: Optional[str] = None) -> float:
    from scraper.functions.rank_results import rank_result_key
    name, parsed = _parse_release(item)
    result = {
        'title': name,
        'source': '__current__',
        'parsed_info': parsed,
        'additional_metadata': {'filename': item.get('filled_by_file') or ''},
    }
    rank_result_key(result, [result], item.get('title') or '', None, item.get('season_number'),
                    item.get('episode_number'), False, 'episode' if item.get('type') == 'episode' else 'movie',
                    settings, preferred_language=preferred_language, upgrade_mode=True)
    return round(sum(float(result['score_breakdown'].get(part) or 0) for part in _QUALITY_PARTS), 2)


def rank_best_first(items: List[Dict[str, Any]], versions_config: Dict[str, Any],
                    preferred_language: Optional[str] = None) -> List[Dict[str, Any]]:
    """Set quality_score on every item and return them best first.

    Equal quality falls back to the stored score, which also counted size and bitrate,
    then to the newest row.
    """
    settings = _group_settings(items, versions_config)
    for item in items:
        item['quality_score'] = quality_score(item, settings, preferred_language)
    return sorted(items, key=lambda i: (i['quality_score'], i.get('current_score') or 0, i['id']), reverse=True)
