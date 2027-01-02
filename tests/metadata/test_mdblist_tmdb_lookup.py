"""TMDB uses the same number for a movie and a show (99583 is both), so the MDBList
lookup has to ask for the right one."""
import logging

import pytest
import requests

from cli_battery.app.direct_api import DirectAPI

MOVIE, SHOW = 'tt0000001', 'tt0000002'


@pytest.fixture
def mdblist(monkeypatch):
    """api.mdblist.com: the type is part of the path."""
    def get(url, params=None, timeout=None):
        assert params == {'apikey': 'SECRET'}
        resp = requests.Response()
        ids = {'https://api.mdblist.com/tmdb/movie/99583/': b'{"imdb_id": "%s"}' % MOVIE.encode(),
               'https://api.mdblist.com/tmdb/show/99583/': b'{"imdb_id": "%s"}' % SHOW.encode(),
               'https://api.mdblist.com/tmdb/show/5/': b'{"imdb_id": null}'}
        resp.status_code, resp._content = (200, ids[url]) if url in ids else (404, b'{}')
        return resp
    monkeypatch.setattr('utilities.mdblist_api.get_mdblist_api_key', lambda: 'SECRET')
    monkeypatch.setattr(requests, 'get', get)


@pytest.mark.parametrize('media_type, expected', [('show', SHOW), ('tv', SHOW), ('movie', MOVIE)])
def test_shared_tmdb_id_gives_the_asked_type(mdblist, media_type, expected):
    assert DirectAPI._mdblist_tmdb_to_imdb('99583', media_type) == expected


def test_no_imdb_id_or_no_match_is_none(mdblist):
    assert DirectAPI._mdblist_tmdb_to_imdb('5', 'show') is None
    assert DirectAPI._mdblist_tmdb_to_imdb('6', 'show') is None


def test_failed_request_does_not_log_the_key(mdblist, monkeypatch, caplog):
    def fail(*a, **k):
        raise requests.ConnectionError('Max retries: /tmdb/show/1/?apikey=SECRET')
    monkeypatch.setattr(requests, 'get', fail)
    with caplog.at_level(logging.DEBUG):
        assert DirectAPI._mdblist_tmdb_to_imdb('1', 'show') is None
    assert 'apikey=REDACTED' in caplog.text and 'SECRET' not in caplog.text
