"""TheXEM client (cli_battery/app/xem_utils.py) and how its answers are stored.

From 08-19 to 12-02 every XEM request failed: Cloudflare blocked any user
agent containing "cli_debrid", and each failure was stored as {} forever, so
all 134 live shows had no mapping. Clyde now names itself, asks for one show
list a day (/map/havemap) and only fetches shows on it, backs off 6h on a
403/429, and never stores a failure.

test_xem_accepts_clydes_user_agent talks to the real XEM: run it with
`pytest -m online tests/metadata/test_xem_client.py`.
"""
import json
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest
import requests

from cli_battery.app import xem_utils

KAI_TVDB = 88031      # Dragon Ball Kai: XEM has a map
NOT_MAPPED = 999999999


class _Resp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data

    def json(self):
        if self._data is None:
            raise ValueError('not json')
        return self._data


@pytest.fixture(autouse=True)
def fresh_client(monkeypatch):
    xem_utils._reset_state()
    monkeypatch.setattr(xem_utils, 'MIN_REQUEST_INTERVAL', 0)
    yield
    xem_utils._reset_state()


def _fake_xem(calls, havemap=(KAI_TVDB,), show_status=200):
    def get(url, params=None, headers=None, timeout=None):
        calls.append((url, dict(params or {}), dict(headers or {})))
        if url == xem_utils.XEM_HAVEMAP_URL:
            return _Resp(200, {'result': 'success', 'data': [str(i) for i in havemap]})
        if show_status != 200:
            return _Resp(show_status)
        return _Resp(200, {'result': 'success', 'data': [
            {'scene': {'season': 1, 'episode': 1, 'absolute': 1}, 'tvdb': {'season': 1, 'episode': 1, 'absolute': 1}}]})
    return get


def test_user_agent_names_clyde_not_cli_debrid():
    assert xem_utils.USER_AGENT.startswith('Clyde/')
    assert 'cli_debrid' not in xem_utils.USER_AGENT  # the string XEM's Cloudflare rule blocks


def test_requests_send_clydes_user_agent():
    calls = []
    with mock.patch.object(xem_utils.requests, 'get', side_effect=_fake_xem(calls)):
        assert xem_utils.fetch_xem_mapping(KAI_TVDB)
    assert {c[2]['User-Agent'] for c in calls} == {xem_utils.USER_AGENT}


def test_show_not_on_havemap_is_none_without_asking():
    calls = []
    with mock.patch.object(xem_utils.requests, 'get', side_effect=_fake_xem(calls)):
        assert xem_utils.fetch_xem_mapping(NOT_MAPPED) == []
        assert xem_utils.fetch_xem_mapping(NOT_MAPPED + 1) == []
    assert [c[0] for c in calls] == [xem_utils.XEM_HAVEMAP_URL]  # one list request, no show requests


def test_havemap_is_asked_once_a_day():
    calls = []
    with mock.patch.object(xem_utils.requests, 'get', side_effect=_fake_xem(calls)):
        xem_utils.fetch_xem_mapping(KAI_TVDB)
        xem_utils.fetch_xem_mapping(NOT_MAPPED)
        xem_utils.fetch_xem_mapping(KAI_TVDB)
    assert [c[0] for c in calls].count(xem_utils.XEM_HAVEMAP_URL) == 1


def test_block_pauses_every_request_for_hours():
    calls = []
    with mock.patch.object(xem_utils.requests, 'get', side_effect=_fake_xem(calls, havemap=(KAI_TVDB, KAI_TVDB + 1), show_status=403)):
        assert xem_utils.fetch_xem_mapping(KAI_TVDB) is None
        assert xem_utils.fetch_xem_mapping(KAI_TVDB + 1) is None
    assert len(calls) == 2  # havemap + the blocked show; nothing after the 403
    assert xem_utils._blocked_until - xem_utils.time.time() > 5 * 3600


def test_failed_show_waits_a_day():
    calls = []
    with mock.patch.object(xem_utils.requests, 'get', side_effect=_fake_xem(calls, show_status=500)):
        assert xem_utils.fetch_xem_mapping(KAI_TVDB) is None
        assert xem_utils.fetch_xem_mapping(KAI_TVDB) is None
    assert [c[0] for c in calls].count(xem_utils.XEM_API_URL) == 1


def test_network_error_is_none():
    with mock.patch.object(xem_utils.requests, 'get', side_effect=requests.exceptions.ConnectionError('down')):
        assert xem_utils.fetch_xem_mapping(KAI_TVDB) is None


class TestStoredAnswers:
    def _item(self, value, age_days):
        row = mock.Mock(key='xem_mapping', value=json.dumps(value),
                        last_updated=datetime.now(timezone.utc) - timedelta(days=age_days))
        return mock.Mock(item_metadata=[row])

    def test_freshness(self):
        from cli_battery.app.direct_api import _xem_is_fresh
        assert _xem_is_fresh(self._item([{'scene': {}}], 1))
        assert _xem_is_fresh(self._item([], 1))                # XEM has none: asked again weekly
        assert not _xem_is_fresh(self._item([], 8))
        assert not _xem_is_fresh(self._item({}, 1))           # the old stored failure: asked again
        assert not _xem_is_fresh(mock.Mock(item_metadata=[]))

    def test_failure_stores_nothing(self, monkeypatch):
        from cli_battery.app import direct_api
        monkeypatch.setattr(direct_api, 'fetch_xem_mapping', lambda tvdb_id: None)
        stored = []
        monkeypatch.setattr(direct_api, '_store_xem', lambda *a: stored.append(a))
        md = {'ids': {'tvdb': KAI_TVDB}}
        direct_api._fetch_and_store_xem(mock.Mock(item_metadata=[], id=1, imdb_id='tt1'), mock.Mock(), md)
        assert stored == [] and 'xem_mapping' not in md


@pytest.mark.online
def test_xem_accepts_clydes_user_agent():
    """Fails when XEM blocks Clyde again (a 403 "Just a moment..." page)."""
    headers = {'User-Agent': xem_utils.USER_AGENT}
    have = requests.get(xem_utils.XEM_HAVEMAP_URL, params={'origin': 'tvdb'}, headers=headers, timeout=20)
    assert have.status_code == 200, f"XEM havemap answered HTTP {have.status_code} to {xem_utils.USER_AGENT!r}"
    assert str(KAI_TVDB) in have.json()['data']
    show = requests.get(xem_utils.XEM_API_URL, params={'id': KAI_TVDB, 'origin': 'tvdb'}, headers=headers, timeout=20)
    assert show.status_code == 200, f"XEM map answered HTTP {show.status_code} to {xem_utils.USER_AGENT!r}"
    data = show.json()
    assert data.get('result') == 'success' and data.get('data'), data


def test_a_block_does_not_mark_shows_failed_for_a_day(monkeypatch):
    xem_utils._reset_state()
    monkeypatch.setattr(xem_utils, '_blocked_until', xem_utils.time.time() + 60)
    assert xem_utils.fetch_xem_mapping(KAI_TVDB) is None
    assert not xem_utils._failed_at
    xem_utils._reset_state()
