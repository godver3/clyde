"""TMDB working titles are not aliases: Digger (2026) had the working title "Judy",
which let 'Judy.BDRemux.1080p.pk.mkv' pass the title check and get collected."""
from unittest.mock import Mock

from cli_battery.app import trakt_client
from cli_battery.app.trakt_client import (
    WORKING_TITLES_KEY, _fetch_tmdb_alternative_titles, _merge_tmdb_aliases,
)

DIGGER_TITLES = [
    {'iso_3166_1': 'IN', 'title': 'डिगर', 'type': 'Hindi'},
    {'iso_3166_1': 'US', 'title': 'Judy', 'type': 'working title'},
    {'iso_3166_1': 'US', 'title': 'Blah, Blah, Blah', 'type': 'Alternate title'},
    {'iso_3166_1': 'LT', 'title': 'Digeris', 'type': ''},
]


def _tmdb(monkeypatch, titles, title='Digger'):
    from utilities import settings
    response = Mock(status_code=200)
    response.json.return_value = {'title': title, 'alternative_titles': {'titles': titles}}
    monkeypatch.setattr(settings, 'get_setting', lambda *_: 'test-key')
    monkeypatch.setattr(trakt_client._http, 'get', Mock(return_value=response))


def test_working_title_kept_apart_from_aliases(monkeypatch):
    _tmdb(monkeypatch, DIGGER_TITLES)
    alts = _fetch_tmdb_alternative_titles(1248832, 'movie', 'Digger')
    assert alts == {
        'in': ['डिगर'], 'us': ['Blah, Blah, Blah'], 'lt': ['Digeris'],
        WORKING_TITLES_KEY: ['Judy'],
    }


def test_merge_drops_working_title_from_trakt_aliases(monkeypatch):
    _tmdb(monkeypatch, DIGGER_TITLES)
    alts = _fetch_tmdb_alternative_titles(1248832, 'movie', 'Digger')
    merged = _merge_tmdb_aliases({'us': ['judy', 'Digger: The Movie'], 'gb': ['Judy']}, alts)
    assert merged == {
        'us': ['Digger: The Movie', 'Blah, Blah, Blah'], 'in': ['डिगर'], 'lt': ['Digeris'],
    }
    assert WORKING_TITLES_KEY not in merged


def test_working_title_also_listed_as_real_title_is_kept():
    alts = {'gb': ['Judy'], WORKING_TITLES_KEY: ['Judy']}
    assert _merge_tmdb_aliases({'us': ['Judy']}, alts) == {'us': ['Judy'], 'gb': ['Judy']}


def test_only_working_titles_still_cleans_trakt_aliases():
    assert _merge_tmdb_aliases({'us': ['Judy']}, {WORKING_TITLES_KEY: ['Judy']}) == {}


def test_movie_refresh_drops_working_title(monkeypatch):
    """get_movie_data merges Trakt aliases with TMDB's and stores no working title."""
    _tmdb(monkeypatch, DIGGER_TITLES)
    movie = Mock(status_code=200)
    movie.json.return_value = {'title': 'Digger', 'year': 2026,
                               'ids': {'imdb': 'tt31450459', 'tmdb': 1248832, 'slug': 'digger-2026'}}
    monkeypatch.setattr(trakt_client, '_make_request', Mock(return_value=movie))
    monkeypatch.setattr(trakt_client, 'get_movie_aliases', Mock(return_value={'us': ['Judy']}))
    monkeypatch.setattr(trakt_client, '_fetch_movie_releases', Mock(return_value=None))
    data = trakt_client.get_movie_data('tt31450459')
    assert 'Judy' not in [t for titles in data['aliases'].values() for t in titles]
