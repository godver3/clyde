"""Version filters scoped to one debrid provider ('debrid:<provider>').

A Filter Out for 'Real-Debrid only' must not reject the release: Torbox can still
take it. It's only rejected when every provider that adds releases is blocked.
"""
import importlib
from unittest import mock

from PTT import parse_title

import database  # noqa: F401  (app import order)
from scraper.functions import provider_filters as pf

RD_TB = {'Debrid Provider': {'provider': 'RealDebrid',
                             'fallback_providers': [{'provider': 'Torbox', 'api_key': 'k'}]}}
RD_ONLY_ADDS = {'Debrid Provider': {'provider': 'RealDebrid',
                                    'fallback_providers': [{'provider': 'Torbox', 'api_key': 'k', 'stream_only': True}]}}


import pytest


@pytest.fixture(autouse=True)
def _builtin_mount_holds_debrid():
    """Streaming only needs the built-in mount; these tests assume it."""
    with mock.patch('debrid._stream_only_allowed', return_value=True):
        yield


def _settings(cfg):
    def get(section, key=None, default=None):
        sec = cfg.get(section, {})
        return sec if key is None else sec.get(key, default)
    return get


def test_keys_and_configured_providers():
    assert pf.provider_key('Real-Debrid') == pf.provider_key('RealDebrid') == 'realdebrid'
    with mock.patch.object(pf, 'get_setting', side_effect=_settings(RD_ONLY_ADDS)):
        assert pf.configured_providers() == [
            {'key': 'realdebrid', 'name': 'Real-Debrid', 'adds': True},
            {'key': 'torbox', 'name': 'Torbox', 'adds': False}]
        assert pf.adding_provider_keys() == ['realdebrid']


def test_streaming_only_flag_ignored_without_builtin_mount():
    # With cli_mount/Zurg the fallback still receives new releases (debrid.get_debrid_providers).
    with mock.patch.object(pf, 'get_setting', side_effect=_settings(RD_ONLY_ADDS)), \
            mock.patch('debrid._stream_only_allowed', return_value=False):
        assert pf.adding_provider_keys() == ['realdebrid', 'torbox']


def test_blocked_providers_rules():
    match = lambda pat: pat == 'WEB-DL'  # noqa: E731
    out = [{'pattern': 'WEB-DL', 'source': 'debrid:realdebrid'}, {'pattern': 'WEB-DL', 'source': 'both'}]
    assert pf.blocked_providers([], out, match) == {'realdebrid'}
    # a scoped Filter In that doesn't match blocks that provider
    fin = [{'pattern': 'REMUX', 'source': 'debrid:torbox'}]
    assert pf.blocked_providers(fin, [], match) == {'torbox'}
    assert pf.blocked_providers([{'pattern': 'WEB-DL', 'source': 'debrid:torbox'}], [], match) == set()
    assert pf.allowed('Real-Debrid', ['torbox']) and not pf.allowed('Real-Debrid', ['realdebrid'])


VERSION = {"similarity_threshold": 0.5, "max_resolution": "1080p", "resolution_wanted": "<=",
           "min_size_gb": 0.01, "max_size_gb": None}


def _filter(title, filter_out, cfg, nzb=False):
    fr = importlib.import_module('scraper.functions.filter_results')
    r = {"title": title, "original_title": title, "size": 2.0, "parsed_info": parse_title(title),
         "scraper_type": "Torrentio", "scraper_instance": "Torrentio_1"}
    if nzb:
        r.update(protocol='nzb', nzb_url='https://x/1')
    else:
        r['magnet'] = "magnet:?xt=urn:btih:" + "a" * 40
    with mock.patch.object(pf, 'get_setting', side_effect=_settings(cfg)):
        passed, _ = fr.filter_results([r], "1", "Some Movie", 2020, "movie", None, None, False,
                                      {**VERSION, 'filter_out': filter_out}, 110, 1, {}, ["Drama"], imdb_id="tt1")
    return passed, r


RD_WEBDL = [{'pattern': 'WEB-DL', 'source': 'debrid:realdebrid'}]


def test_scoped_filter_blocks_only_that_provider():
    passed, r = _filter("Some.Movie.2020.1080p.WEB-DL.x264-GRP", RD_WEBDL, RD_TB)
    assert passed and passed[0]['blocked_providers'] == ['realdebrid']


def test_rejected_when_every_adding_provider_is_blocked():
    passed, r = _filter("Some.Movie.2020.1080p.WEB-DL.x264-GRP", RD_WEBDL, RD_ONLY_ADDS)
    assert not passed
    assert 'every debrid provider' in r['filter_reason']


def test_scoped_filter_is_not_applied_as_both_or_to_nzbs():
    passed, _ = _filter("Some.Movie.2020.1080p.BluRay.x264-GRP", RD_WEBDL, RD_ONLY_ADDS)
    assert passed and 'blocked_providers' not in passed[0]
    passed, _ = _filter("Some.Movie.2020.1080p.WEB-DL.x264-GRP", RD_WEBDL, RD_ONLY_ADDS, nzb=True)
    assert passed and 'blocked_providers' not in passed[0]


def test_add_to_account_skips_blocked_providers():
    from queues import torrent_processor as tp
    rd, tb = mock.Mock(PROVIDER_NAME='Real-Debrid'), mock.Mock(PROVIDER_NAME='Torbox')
    tb.add_torrent.side_effect = RuntimeError('stop after first add attempt')
    proc = tp.TorrentProcessor.__new__(tp.TorrentProcessor)
    with mock.patch.object(tp.TorrentProcessor, '_providers', new_callable=mock.PropertyMock, return_value=[rd, tb]), \
            mock.patch.object(tp.TorrentProcessor, 'process_torrent', return_value=('magnet:?xt=urn:btih:' + 'a' * 40, None)):
        try:
            proc.add_to_account('magnet:?xt=urn:btih:' + 'a' * 40, blocked_providers=['realdebrid'])
        except Exception:
            pass
        assert not rd.add_torrent.called
        assert tb.add_torrent.called
        rd.reset_mock(); tb.reset_mock()
        assert proc.add_to_account('magnet:?xt=urn:btih:' + 'a' * 40, blocked_providers=['realdebrid', 'torbox']) is None
        assert not rd.add_torrent.called and not tb.add_torrent.called
