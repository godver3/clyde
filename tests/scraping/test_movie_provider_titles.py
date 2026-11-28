import importlib

import pytest

from metadata import metadata
from scraper.functions.file_processing import _process_single_title
from scraper.functions.filter_results import filter_results


TMDB_TITLE = 'Drishyam: The Conclusion'
BATTERY_TITLE = 'Drishyam 3'
IMDB_ID = 'tt27050858'
TMDB_ID = '1269325'
PRIMARY_RELEASE = 'Drishyam.The.Conclusion.2026.1080p.NF.WEB-DL.DD+5.1.H.264-playWEB'
ALIAS_RELEASE = 'Drishyam.3.2026.1080p.AMZN.WEB-DL.DD+5.1.H.264-playWEB'
VERSION = {'similarity_threshold': 0.65, 'max_resolution': '1080p', 'resolution_wanted': '<='}


@pytest.fixture
def provider_metadata(monkeypatch):
    battery = {'title': BATTERY_TITLE, 'year': 2026, 'runtime': 148}
    monkeypatch.setattr(metadata, 'get_tmdb_metadata', lambda *_: {'title': TMDB_TITLE})
    monkeypatch.setattr(metadata.DirectAPI, 'tmdb_to_imdb', lambda *_, **__: (IMDB_ID, 'battery'))
    monkeypatch.setattr(metadata.DirectAPI, 'get_movie_metadata', lambda *_: (battery, 'battery'))
    monkeypatch.setattr(metadata.DirectAPI, 'get_movie_aliases', lambda *_: ({}, 'battery'))
    monkeypatch.setattr(metadata, 'get_release_date', lambda *_, **__: '2026-11-27')
    return battery


def test_movie_metadata_prefers_tmdb_title_when_added_by_tmdb_id(provider_metadata):
    result = metadata.get_metadata(tmdb_id=TMDB_ID, item_media_type='movie')
    assert result['title'] == TMDB_TITLE
    assert result['title_aliases'] == [BATTERY_TITLE]
    result = metadata.get_metadata(imdb_id=IMDB_ID, tmdb_id=TMDB_ID, item_media_type='movie')
    assert result['title'] == BATTERY_TITLE
    assert result['title_aliases'] == [TMDB_TITLE]


def test_discover_movie_metadata_keeps_selected_title(monkeypatch, provider_metadata):
    monkeypatch.setattr(metadata.trakt_client, '_check_rate_limit', lambda: True)
    monkeypatch.setattr(metadata.direct_api, 'get_bulk_movie_metadata', lambda _: {IMDB_ID: provider_metadata})
    monkeypatch.setattr(metadata, 'fetch_movie_release_dates_bundle', lambda _: {})
    item = {'imdb_id': IMDB_ID, 'tmdb_id': TMDB_ID, 'title': TMDB_TITLE,
            'media_type': 'movie', 'prefer_tmdb_title': True}
    [movie] = metadata.process_metadata([item])['movies']
    assert movie['title'] == TMDB_TITLE
    assert movie['title_aliases'] == [BATTERY_TITLE]
    assert provider_metadata['title'] == BATTERY_TITLE


def _release(title, info_hash):
    return {'title': title, 'original_title': title, 'size': 7.16, 'seeders': 10,
            'source': 'Test', 'magnet': f'magnet:?xt=urn:btih:{info_hash * 40}'}


def _filter(wanted_title, release_title, aliases=()):
    result = _release(release_title, 'a')
    result['parsed_info'] = _process_single_title((release_title, result['size']))
    kept, _ = filter_results(
        [result], None, wanted_title, 2026, 'movie', None, None, False,
        VERSION, 148, 1, {}, ['Drama'], matching_aliases=list(aliases),
    )
    return kept, result['filter_reason']


def test_movie_title_filter_preserves_number_guard_and_accepts_provider_aliases():
    kept, reason = _filter(BATTERY_TITLE, PRIMARY_RELEASE)
    assert not kept
    assert reason == 'Title similarity too low (best=0.00 < 0.65)'
    assert _filter(TMDB_TITLE, PRIMARY_RELEASE, [BATTERY_TITLE])[0]
    assert _filter(TMDB_TITLE, ALIAS_RELEASE, [BATTERY_TITLE])[0]
    assert _filter(BATTERY_TITLE, PRIMARY_RELEASE, [TMDB_TITLE])[0]
    assert not _filter('Movie 2', 'Movie.3.2026.1080p.NF.WEB-DL.H.264-playWEB')[0]


@pytest.mark.parametrize('stored_title', [TMDB_TITLE, BATTERY_TITLE])
def test_movie_scrape_searches_both_provider_titles_and_ranks_tmdb_first(
    monkeypatch, provider_metadata, stored_title,
):
    scraper = importlib.import_module('scraper.scraper')
    searched_titles = []

    class ScraperManager:
        def __init__(self, _config):
            pass

        def scrape_all(self, *, title, **_):
            searched_titles.append(title)
            if title == TMDB_TITLE:
                return [_release(PRIMARY_RELEASE, 'a')]
            return [_release(ALIAS_RELEASE, 'b')]

    monkeypatch.setattr(scraper, 'ScraperManager', ScraperManager)
    monkeypatch.setattr(scraper, 'load_config', lambda: {})
    monkeypatch.setattr(scraper, 'get_preferred_alias', lambda *_: None)
    monkeypatch.setattr('scraper.functions.file_processing.get_media_info_for_bitrate', lambda _: None)

    kept, _ = scraper.scrape(IMDB_ID, TMDB_ID, stored_title, 2026, 'movie', 'No Version', genres=['Drama'])

    assert sorted(searched_titles) == sorted([TMDB_TITLE, BATTERY_TITLE])
    assert [result['original_title'] for result in kept] == [PRIMARY_RELEASE, ALIAS_RELEASE]
