"""What scrape() searches for when a show has a TheXEM map.

Fairy Tail S05E39 is scene S2E39 and absolute 214. The absolute number was
worked out from the scene S/E (48 + 39 = 87), so "S2 - 39 (214)" was rejected.
An episode the map doesn't have yet (S06E02) was searched as S01E02.
"""
import importlib
from unittest.mock import Mock

import pytest

import database  # noqa: F401  -- importing scraper.scraper first is circular

COUNTS = {1: 48, 2: 48, 3: 54, 4: 25, 5: 51, 6: 39}


def _metadata():
    seasons, n = {}, 0
    for s, count in COUNTS.items():
        eps = {}
        for e in range(1, count + 1):
            n += 1
            eps[e] = {'title': f'Episode {n}', 'absolute': n, 'first_aired': '2010-01-01T00:00:00Z'}
        seasons[s] = {'episode_count': count, 'episodes': eps}
    before_5 = sum(COUNTS[s] for s in range(1, 5))
    xem = [{'tvdb': {'season': 2, 'episode': 39, 'absolute': 87}, 'scene': {'season': 1, 'episode': 87, 'absolute': 87}},
           {'tvdb': {'season': 1, 'episode': 2, 'absolute': 2}, 'scene': {'season': 1, 'episode': 2, 'absolute': 2}},
           {'tvdb': {'season': 5, 'episode': 39, 'absolute': before_5 + 39},
            'scene': {'season': 2, 'episode': 39, 'absolute': before_5 + 39}}]
    return {'title': 'Fairy Tail', 'year': 2009, 'seasons': seasons, 'xem_mapping': xem, 'genres': ['anime']}


@pytest.fixture
def searched(monkeypatch):
    scraper = importlib.import_module('scraper.scraper')
    anime_utils = importlib.import_module('scraper.functions.anime_utils')
    calls = []

    def scrape_all(self, *args, **kwargs):
        calls.append(kwargs)
        return []

    md = _metadata()
    monkeypatch.setattr('scraper.scraper_manager.ScraperManager.scrape_all', scrape_all)
    for name, value in (('get_show_metadata', (md, 'battery')), ('get_show_aliases', ({}, 'battery')),
                        ('get_show_seasons', (md['seasons'], 'battery'))):
        monkeypatch.setattr(f'cli_battery.app.direct_api.DirectAPI.{name}', Mock(return_value=value))
    monkeypatch.setattr(scraper, 'get_all_season_episode_counts', lambda *_: dict(COUNTS))
    monkeypatch.setattr('metadata.metadata.get_media_country_code', lambda *_, **__: None)
    monkeypatch.setattr(anime_utils, 'stored_absolute_episode', lambda *_: None)

    def run(season, episode):
        calls.clear()
        scraper.scrape('tt1528406', '46261', 'Fairy Tail', 2009, 'episode', '1080p', season, episode, False, ['anime'])
        assert calls
        return calls[0]
    return run


def test_absolute_is_the_episodes_own_not_the_scene_numbers(searched):
    call = searched(5, 39)
    assert (call['season'], call['episode']) == (2, 39)
    assert call['episode_formats']['absolute'] == '214'
    assert call['episode_formats']['combined'] == 'S02E214'


def test_episode_missing_from_the_map_keeps_its_season(searched):
    call = searched(6, 2)
    assert (call['season'], call['episode']) == (6, 2)
    assert call['episode_formats']['absolute'] == '228'
