"""Overseerr's IMDb -> TMDB lookup asks the content source's own Overseerr.

It read an 'Overseerr' settings section nothing writes (Overseerr is a content
source), so removing a request for an item without a TMDB ID always failed
with "Could not find TMDB ID".
"""
from unittest import mock

import database  # noqa: F401  (app import order)

import content_checkers.overseerr as ov


def _response(results):
    resp = mock.Mock(status_code=200)
    resp.json.return_value = {'results': results}
    return resp


def test_lookup_uses_the_url_and_key_it_is_given():
    found = [{'id': 550, 'mediaType': 'movie', 'externalIds': {'imdbId': 'tt0137523'}}]
    with mock.patch.object(ov, 'get_setting', return_value=None), \
            mock.patch.object(ov.api, 'get', return_value=_response(found)) as get:
        assert ov.get_tmdb_from_imdb('tt0137523', 'http://seerr:5055', 'key') == (550, 'movie')
    assert get.call_args.args[0].startswith('http://seerr:5055')


def test_removal_without_tmdb_id_passes_the_source_on():
    with mock.patch.object(ov, 'get_setting', return_value=None), \
            mock.patch.object(ov, 'get_tmdb_from_imdb', return_value=(None, None)) as lookup:
        ov.remove_from_overseerr_by_tmdb_id(None, 'movie', imdb_id='tt0137523',
                                            overseerr_url='http://seerr:5055', api_key='key')
    lookup.assert_called_once_with('tt0137523', 'http://seerr:5055', 'key')
