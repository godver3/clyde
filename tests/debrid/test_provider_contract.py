"""Every debrid provider exposes the attributes cli_debrid's callers read directly.

queues/torrent_processor.py, routes/scraper_routes.py and utilities/web_scraper.py
read provider._all_torrent_ids without getattr, so a provider that lacks it makes
every add fail with AttributeError.
"""

import pytest

import database  # noqa: F401 - app import order

import debrid

PROVIDER_CLASSES = [
    debrid.RealDebridProvider,
    debrid.AllDebridProvider,
    debrid.PremiumizeProvider,
    debrid.TorboxProvider,
    debrid.DebridLinkProvider,
]
if hasattr(debrid, 'HighwayProvider'):
    PROVIDER_CLASSES.append(debrid.HighwayProvider)


@pytest.mark.parametrize('cls', PROVIDER_CLASSES, ids=lambda c: c.__name__)
def test_provider_exposes_attributes_callers_read(cls):
    p = cls()
    assert isinstance(getattr(p, '_all_torrent_ids', None), dict)
    assert isinstance(getattr(p, '_cached_torrent_ids', None), dict)
    assert isinstance(p.PROVIDER_NAME, str) and p.PROVIDER_NAME != 'Debrid'
    for cap in ('supports_direct_cache_check', 'supports_bulk_cache_checking', 'supports_uncached'):
        assert isinstance(getattr(p, cap), bool)


@pytest.mark.parametrize('cls', PROVIDER_CLASSES, ids=lambda c: c.__name__)
def test_provider_has_connectivity_check(cls):
    # utilities/acquisition_health.py calls provider.check_connectivity() on every
    # configured debrid provider; a missing method marks it degraded (Debrid-Link
    # was unusable from 0.7.60 until this was added).
    assert callable(getattr(cls, 'check_connectivity', None))


def test_debridlink_connectivity_reports_auth_and_network_errors(monkeypatch):
    from debrid.base import ProviderUnavailableError
    from debrid.debridlink import client as dl
    from debrid.debridlink.exceptions import DebridLinkAuthError

    p = debrid.DebridLinkProvider()
    p._api_key = 'k'
    calls = []

    def ok(method, endpoint, api_key, **kw):
        calls.append((method, endpoint, api_key))
        return {'success': True, 'value': {}}
    monkeypatch.setattr(dl, 'make_request', ok)
    assert p.check_connectivity() == (True, None)
    assert calls == [('GET', '/account/infos', 'k')]

    for exc, kind in ((DebridLinkAuthError('badToken'), 'AUTH_ERROR'),
                      (ProviderUnavailableError('timed out'), 'CONNECTION_ERROR')):
        def fail(*a, exc=exc, **kw):
            raise exc
        monkeypatch.setattr(dl, 'make_request', fail)
        ok_, detail = p.check_connectivity()
        assert ok_ is False
        assert detail['type'] == kind and detail['message'] == str(exc)


@pytest.mark.parametrize('cls', PROVIDER_CLASSES, ids=lambda c: c.__name__)
def test_provider_answers_cached_torrent_title(cls):
    # torrent_processor calls get_cached_torrent_title after every cache hit on a
    # torrent already in the account. Debrid-Link lacked it, so every such grab
    # failed with AttributeError (a user's own uploads were never collected).
    p = cls()
    assert p.get_cached_torrent_title('0' * 40) is None


def test_debridlink_preexisting_cached_torrent_keeps_its_name(monkeypatch):
    import asyncio
    from debrid.debridlink import client as dl

    h = '6a6721a81eece9a00ff1e7fb1353ab46ac795495'
    seedbox = [{'id': 'abc123', 'hashString': h.upper(), 'name': 'Dar-E-Nijaat - S01E16 - Episode 16.mp4',
                'downloadPercent': 100, 'downloaded': True, 'status': 100, 'files': []}]
    monkeypatch.setattr(dl, 'get_all_torrents', lambda api_key: seedbox)
    monkeypatch.setattr(dl, 'make_request', lambda *a, **k: pytest.fail('a pre-existing torrent is not re-added'))
    p = debrid.DebridLinkProvider()
    p._api_key = 'k'
    monkeypatch.setattr(p, '_is_complete', lambda t: True)
    result = asyncio.run(p.is_cached(f'magnet:?xt=urn:btih:{h}'))
    assert result is True
    assert p.get_cached_torrent_id(h) == 'abc123'
    assert p.get_cached_torrent_title(h) == 'Dar-E-Nijaat - S01E16 - Episode 16.mp4'
    assert p.get_cached_torrent_title(h.upper()) == 'Dar-E-Nijaat - S01E16 - Episode 16.mp4'
