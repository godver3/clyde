"""Season-less anime releases numbered within a sub-series.

"Inuyasha Kanketsu-hen - 01" is The Final Act (season 7), not S04E01. With a
TheXEM map, S04E01 is searched as scene S01E83, and the fallback to the original
episode number then accepted any release numbered 01.
"""
import importlib
import sys
from unittest.mock import Mock

import pytest

import database  # noqa: F401  -- importing queues.media_matcher first is circular
from scraper.functions.filter_results import filter_results

COUNTS = {1: 27, 2: 27, 3: 28, 4: 28, 5: 28, 6: 29, 7: 26}
VERSION = {'max_resolution': '1080p', 'resolution_wanted': '<=', 'similarity_threshold_anime': 0.35,
           'similarity_threshold': 0.8, 'min_size_gb': 0.0, 'max_size_gb': 100.0}


@pytest.fixture(autouse=True)
def _real_ptt(monkeypatch):
    # Other tests may leave a stub PTT in sys.modules; this one needs the real parser.
    monkeypatch.delitem(sys.modules, 'PTT', raising=False)
    importlib.import_module('PTT')


def _kept(name, season, episode, aliases=('Inuyasha', 'Inuyasha Kanketsu-hen', 'Inuyasha The Final Act')):
    from scraper.functions.ptt_parser import parse_with_ptt
    from scraper.functions.common import detect_season_episode_info
    parsed = dict(parse_with_ptt(name))
    parsed['season_episode_info'] = detect_season_episode_info(parsed)
    absolute = sum(c for s, c in COUNTS.items() if s < season) + episode
    result = {'title': name, 'original_title': name, 'size': 1.0, 'parsed_info': parsed,
              'scraper_type': 'Nyaa', 'target_abs_episode': absolute}
    seasons = {s: {'title': 'The Final Act' if s == 7 else None, 'episodes': {}} for s in COUNTS}
    api = Mock()
    api.get_show_aliases.return_value = ({}, 'battery')
    api.get_show_metadata.return_value = ({'seasons': seasons, 'title': 'Inuyasha'}, 'battery')
    kept, _ = filter_results(
        results=[result], tmdb_id='1', title='Inuyasha', year=2000, content_type='episode', season=1,
        episode=absolute, multi=False, version_settings=dict(VERSION), runtime=24, episode_count=COUNTS[season],
        season_episode_counts=dict(COUNTS), genres=['anime'],
        matching_aliases=list(aliases), imdb_id='tt0290223', direct_api=api,
        original_season=season, original_episode=episode)
    return bool(kept), result.get('filter_reason')


@pytest.mark.parametrize('name, season, episode, expected', [
    ('[Zero-Raws] Inuyasha Kanketsu-hen - 01 (1280x720).mkv', 4, 1, False),
    ('[Fullmetal] Inuyasha The Final Act - 01 [1080p].mkv', 4, 1, False),
    ('[Fullmetal] Inuyasha The Final Act - 01 [1080p].mkv', 7, 1, True),    # names the season
    ('[Zero-Raws] Inuyasha Kanketsu-hen - 01 (1280x720).mkv', 7, 1, True),  # a sub-series, last season
    ('[Grp] Inuyasha - 83 [1080p].mkv', 4, 1, True),                       # the absolute number
    ('[Grp] Inuyasha - 01 [1080p].mkv', 4, 1, False),
    ('Inuyasha S04E01 1080p', 4, 1, True),
])
def test_season_less_number(name, season, episode, expected):
    kept, reason = _kept(name, season, episode)
    assert kept is expected, reason


def test_another_shows_sub_series_is_not_the_last_season():
    # Like "Fairy Tail - 100 Years Quest - 02": no alias of the show has those words
    from scraper.functions.filter_results import filter_results as _  # noqa: F401
    names_season = sys.modules['scraper.functions.filter_results']._names_wanted_season
    args = ('Fairy Tail - 100 Years Quest - 02', 'fairy.tail.100.years.quest', 'fairy.tail', set(), 8, {7: 12, 8: 51})
    assert not names_season(*args, ['fairy.tail', 'fairy.tail.final.series'])
    assert names_season(*args, ['fairy.tail', 'fairy.tail.100.years.quest'])
