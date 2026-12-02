import importlib
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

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
WRONG_FILM_RELEASE = 'Drishyam.3.2026.1080p.AMZN.WEB-DL.MULTi.DD 5.1.H.264-JeRi'
VERSION = {'similarity_threshold': 0.65, 'max_resolution': '1080p', 'resolution_wanted': '<='}


@pytest.fixture
def tmdb_movie_search(monkeypatch):
    real_get_setting = metadata.get_setting

    def get_setting(section, key, *args, **kwargs):
        if (section, key) == ('TMDB', 'api_key'):
            return 'test-key'
        return real_get_setting(section, key, *args, **kwargs)

    search = Mock(return_value={'results': [
        {'id': int(TMDB_ID), 'title': BATTERY_TITLE, 'release_date': '2026-10-02'},
        {'id': 100, 'title': BATTERY_TITLE, 'release_date': '2023-10-02'},
    ]})
    monkeypatch.setattr(metadata, 'get_setting', get_setting)
    monkeypatch.setattr('utilities.tmdb_cache.get_tmdb_json', search)
    return search


@pytest.fixture
def provider_metadata(monkeypatch, tmdb_movie_search):
    battery = {'title': BATTERY_TITLE, 'year': 2026, 'runtime': 148}
    monkeypatch.setattr(metadata, 'get_tmdb_metadata', lambda *_: {'title': TMDB_TITLE})
    monkeypatch.setattr(metadata.DirectAPI, 'tmdb_to_imdb', lambda *_, **__: (IMDB_ID, 'battery'))
    monkeypatch.setattr(metadata.DirectAPI, 'get_movie_metadata', lambda *_: (battery, 'battery'))
    monkeypatch.setattr(metadata.DirectAPI, 'get_movie_aliases', lambda *_: ({}, 'battery'))
    monkeypatch.setattr(metadata, 'get_release_date', lambda *_, **__: '2026-11-27')
    return battery


@pytest.mark.parametrize('conflicting_title', [False, True])
def test_movie_metadata_prefers_tmdb_title_when_added_by_tmdb_id(
    provider_metadata, tmdb_movie_search, conflicting_title,
):
    if conflicting_title:
        tmdb_movie_search.return_value = {'results': [
            {'id': 847742, 'title': BATTERY_TITLE, 'release_date': '2026-05-20'},
        ]}
    result = metadata.get_metadata(tmdb_id=TMDB_ID, item_media_type='movie')
    assert result['title'] == TMDB_TITLE
    assert result.get('title_aliases', []) == ([] if conflicting_title else [BATTERY_TITLE])
    result = metadata.get_metadata(imdb_id=IMDB_ID, tmdb_id=TMDB_ID, item_media_type='movie')
    assert result['title'] == BATTERY_TITLE
    assert result['title_aliases'] == [TMDB_TITLE]


@pytest.mark.parametrize('conflicting_title', [False, True])
def test_discover_movie_metadata_keeps_selected_title(
    monkeypatch, provider_metadata, tmdb_movie_search, conflicting_title,
):
    if conflicting_title:
        tmdb_movie_search.return_value = {'results': [
            {'id': 847742, 'title': BATTERY_TITLE, 'release_date': '2026-05-20'},
        ]}
    monkeypatch.setattr(metadata.trakt_client, '_check_rate_limit', lambda: True)
    monkeypatch.setattr(metadata.direct_api, 'get_bulk_movie_metadata', lambda _: {IMDB_ID: provider_metadata})
    monkeypatch.setattr(metadata, 'fetch_movie_release_dates_bundle', lambda _: {})
    item = {'imdb_id': IMDB_ID, 'tmdb_id': TMDB_ID, 'title': TMDB_TITLE,
            'media_type': 'movie', 'prefer_tmdb_title': True}
    [movie] = metadata.process_metadata([item])['movies']
    assert movie['title'] == TMDB_TITLE
    assert movie.get('title_aliases', []) == ([] if conflicting_title else [BATTERY_TITLE])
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


@pytest.fixture
def run_movie_scrape(monkeypatch):
    scraper = importlib.import_module('scraper.scraper')
    monkeypatch.setattr(scraper, 'load_config', lambda: {})
    monkeypatch.setattr(scraper, 'get_preferred_alias', lambda *_: None)
    monkeypatch.setattr('scraper.functions.file_processing.get_media_info_for_bitrate', lambda _: None)

    def run(stored_title, releases_by_title, version='No Version'):
        searched_titles = []

        def scrape_all(*, title, **_):
            searched_titles.append(title)
            return releases_by_title.get(title, [])

        monkeypatch.setattr(scraper, 'ScraperManager', lambda _: SimpleNamespace(scrape_all=scrape_all))
        kept, rejected = scraper.scrape(IMDB_ID, TMDB_ID, stored_title, 2026, 'movie', version, genres=['Drama'])
        return searched_titles, kept, rejected

    return run


@pytest.mark.parametrize('stored_title', [TMDB_TITLE, BATTERY_TITLE])
@pytest.mark.parametrize('search_outcome', ['no-conflict', 'timeout', 'no-api-key'])
def test_movie_scrape_searches_both_provider_titles_and_ranks_tmdb_first(
    monkeypatch, run_movie_scrape, provider_metadata, tmdb_movie_search, stored_title, search_outcome,
):
    if search_outcome == 'timeout':
        tmdb_movie_search.side_effect = TimeoutError('TMDB timed out')
    elif search_outcome == 'no-api-key':
        monkeypatch.setattr(metadata, 'get_setting', lambda *_, **__: None)
    searched_titles, kept, _ = run_movie_scrape(stored_title, {
        TMDB_TITLE: [_release(PRIMARY_RELEASE, 'a')],
        BATTERY_TITLE: [_release(ALIAS_RELEASE, 'b')],
    })

    assert sorted(searched_titles) == sorted([TMDB_TITLE, BATTERY_TITLE])
    assert [result['original_title'] for result in kept] == [PRIMARY_RELEASE, ALIAS_RELEASE]
    assert tmdb_movie_search.call_count == {'no-conflict': 3, 'timeout': 1, 'no-api-key': 0}[search_outcome]


def test_conflicting_movie_title_search_matches_original_title_in_adjacent_year(tmdb_movie_search):
    def search(url):
        url_parts = urlparse(url)
        query = parse_qs(url_parts.query)
        assert url_parts.path == '/3/search/movie'
        assert query['query'] == [BATTERY_TITLE]
        return {'results': [
            {'id': 847742, 'title': 'Different Localized Title', 'original_title': 'The Drishyam-3 (2027)',
             'release_date': '2027-01-02'},
        ] if query['year'] == ['2027'] else []}

    tmdb_movie_search.side_effect = search

    assert metadata.conflicting_tmdb_movie_id(TMDB_ID, TMDB_TITLE, BATTERY_TITLE, '2026') == '847742'
    assert tmdb_movie_search.call_count == 3


@pytest.mark.parametrize('stored_title', [TMDB_TITLE, BATTERY_TITLE])
def test_ambiguous_provider_movie_title_is_neither_searched_nor_matched(
    monkeypatch, caplog, run_movie_scrape, provider_metadata, tmdb_movie_search, stored_title,
):
    tmdb_movie_search.return_value = {'results': [
        {'id': 847742, 'title': BATTERY_TITLE, 'release_date': '2026-05-20'},
    ]}
    provider_metadata.update(country='us', original_title=BATTERY_TITLE)
    monkeypatch.setattr(metadata.DirectAPI, 'get_movie_aliases', lambda *_: (
        {'us': [BATTERY_TITLE], 'hi': ['Drishyam-3 (2026)']}, 'battery',
    ))
    monkeypatch.setattr(metadata.DirectAPI, 'get_movie_title_translation', lambda *_: (BATTERY_TITLE, 'battery'))
    scraper = importlib.import_module('scraper.scraper')
    monkeypatch.setattr(scraper, 'get_preferred_alias', lambda *_: BATTERY_TITLE)
    real_get_setting = scraper.get_setting

    def get_setting(section, key, *args, **kwargs):
        if (section, key) == ('Scraping', 'versions'):
            return {'test': {**VERSION, 'language_code': 'hi', 'use_alternative_titles': True}}
        return real_get_setting(section, key, *args, **kwargs)

    monkeypatch.setattr(scraper, 'get_setting', get_setting)
    with caplog.at_level('INFO'):
        searched_titles, kept, rejected = run_movie_scrape(stored_title, {
            TMDB_TITLE: [_release(WRONG_FILM_RELEASE, 'b'), _release(PRIMARY_RELEASE, 'a')],
        }, version='test')

    assert searched_titles == [TMDB_TITLE]
    assert [result['original_title'] for result in kept] == [PRIMARY_RELEASE]
    [wrong_release] = rejected
    assert wrong_release['original_title'] == WRONG_FILM_RELEASE
    assert wrong_release['filter_reason'] == 'Title similarity too low (best=0.00 < 0.65)'
    swap_logs = [message for message in caplog.messages if 'also identifies TMDB movie 847742' in message]
    assert len(swap_logs) == (1 if stored_title == BATTERY_TITLE else 0)


@pytest.mark.parametrize(('title', 'alias', 'also_country_alias'), [
    ('Spider-Man: No Way Home', 'Spider Man No Way Home', True),
    ('The Long Walk', 'Long Walk', False),
    ('Long Walk', 'Long Walk (2026)', False),
    ('Long Walk', 'Long Walk 2026', False),
    ('Love & Thunder', 'Love and Thunder', False),
])
def test_cosmetic_provider_title_alias_is_used_for_filtering_but_searched_once(
    monkeypatch, run_movie_scrape, provider_metadata, title, alias, also_country_alias,
):
    provider_metadata.update(title=alias, country='us')
    monkeypatch.setattr(metadata, 'get_tmdb_metadata', lambda *_: {'title': title})
    if also_country_alias:
        monkeypatch.setattr(metadata.DirectAPI, 'get_movie_aliases', lambda *_: ({'us': [alias]}, 'battery'))
    filter_spy = Mock(wraps=filter_results)
    filter_module = importlib.import_module('scraper.functions.filter_results')
    monkeypatch.setattr(filter_module, 'filter_results', filter_spy)

    searched_titles, _, _ = run_movie_scrape(title, {})

    assert searched_titles == [title]
    assert filter_spy.call_count == 1
    assert alias in filter_spy.call_args.kwargs['matching_aliases']


def test_numeric_movie_title_from_battery_does_not_crash_scrape(
    monkeypatch, run_movie_scrape, provider_metadata,
):
    # Battery JSON can store an all-digit title such as 1408 as an int.
    provider_metadata.update(title=1408)
    monkeypatch.setattr(metadata, 'get_tmdb_metadata', lambda *_: {'title': '1408'})
    release = '1408.2026.1080p.BluRay.x264-GRP'

    searched_titles, kept, _ = run_movie_scrape('1408', {'1408': [_release(release, 'a')]})

    assert searched_titles == ['1408']
    assert [result['original_title'] for result in kept] == [release]
