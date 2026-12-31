"""NZBgeek request pacing (usenet/indexer_pacing.py)."""
import threading
import time
from unittest import mock

import database  # noqa: F401  (app import order: avoids a debrid<->database import cycle)
import pytest
import requests

from usenet import indexer_pacing as p

API = 'https://api.nzbgeek.info/api'
SEARCH = {'t': 'search', 'apikey': 'SECRET'}
GRAB = {'t': 'get', 'id': 'x', 'apikey': 'SECRET'}


@pytest.fixture(autouse=True)
def _reset():
    p.reset_for_tests()
    yield
    p.reset_for_tests()


def _resp(status, headers=None):
    r = requests.Response()
    r.status_code = status
    r.headers.update(headers or {})
    r._content = b'error code: 1015'
    return r


def test_burst_then_spaced(monkeypatch):
    monkeypatch.setattr(p, 'SECONDS_PER_REQUEST', 0.1)
    t0 = time.monotonic()
    for _ in range(p.BURST):
        p.wait_turn(API, SEARCH)
    assert time.monotonic() - t0 < 0.08
    for _ in range(3):
        p.wait_turn(API, SEARCH)
    assert time.monotonic() - t0 >= 0.28


def test_other_hosts_never_wait_or_block():
    t0 = time.monotonic()
    for _ in range(50):
        p.wait_turn('https://api.althub.co.za/api', SEARCH)
        p.wait_turn('https://notnzbgeek.info/api', SEARCH)
    p.note_response('https://api.althub.co.za/api', _resp(429))
    p.wait_turn('https://api.althub.co.za/api', SEARCH)
    assert time.monotonic() - t0 < 0.5
    assert p.blocked_for(API) is None


def test_429_blocks_searches_and_grabs_for_the_whole_retry_after():
    p.note_response(API, _resp(429, {'Retry-After': '1800'}))
    for params in (SEARCH, GRAB):
        with pytest.raises(requests.HTTPError) as e:
            p.wait_turn(API, params)
        assert e.value.response.status_code == 429
        assert 1790 <= int(e.value.response.headers['Retry-After']) <= 1801
        assert 'SECRET' not in str(e.value)
    assert p.blocked_for(API) > 1790


def test_429_without_retry_after_blocks_half_an_hour():
    p.note_response(API, _resp(429))
    assert 1790 <= p.blocked_for(API) <= 1801


def test_a_waiting_request_is_not_sent_once_blocked(monkeypatch):
    monkeypatch.setattr(p, 'SECONDS_PER_REQUEST', 5.0)
    for _ in range(p.BURST):
        p.wait_turn(API, SEARCH)
    got = []

    def wait():
        try:
            p.wait_turn(API, SEARCH)
            got.append('sent')
        except requests.HTTPError:
            got.append('refused')

    t = threading.Thread(target=wait)
    t.start()
    time.sleep(0.05)
    p.note_response(API, _resp(429, {'Retry-After': '1800'}))
    t.join(2)
    assert got == ['refused']


def test_search_gives_up_and_grab_defers_when_the_queue_is_long(monkeypatch):
    monkeypatch.setattr(p, 'SECONDS_PER_REQUEST', 60.0)
    monkeypatch.setattr(p, 'SEARCH_MAX_WAIT', 0.05)
    monkeypatch.setattr(p, 'GRAB_MAX_WAIT', 0.05)
    for _ in range(p.BURST):
        p.wait_turn(API, SEARCH)
    with pytest.raises(p.IndexerBusy) as e:
        p.wait_turn(API, SEARCH)
    # newznab._fetch caches "no results" on these; a skipped search must not be cached.
    assert not any(c in str(e.value) for c in ('429', '503', '502', '500'))
    with pytest.raises(requests.HTTPError) as e:
        p.wait_turn(API, GRAB)
    assert e.value.response.status_code == 429
    assert p.blocked_for(API) is None


def test_grabs_go_before_waiting_searches(monkeypatch):
    monkeypatch.setattr(p, 'SECONDS_PER_REQUEST', 0.15)
    for _ in range(p.BURST):
        p.wait_turn(API, SEARCH)
    order = []

    def run(kind, params):
        p.wait_turn(API, params)
        order.append(kind)

    ts = [threading.Thread(target=run, args=('search', SEARCH)) for _ in range(3)]
    for t in ts:
        t.start()
    time.sleep(0.03)
    g = threading.Thread(target=run, args=('grab', GRAB))
    g.start()
    for t in ts + [g]:
        t.join(3)
    assert order[0] == 'grab' and len(order) == 4


def test_api_get_stops_sending_and_counting_after_a_429():
    # Loaded by path: importing the routes package pulls in the whole app.
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        '_api_tracker_pacing', Path(__file__).parents[2] / 'routes' / 'api_tracker.py')
    api_tracker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api_tracker)
    from usenet import indexer_quota
    api = api_tracker.APITracker()
    with mock.patch.object(api_tracker, 'api_logger', mock.Mock(), create=True), \
         mock.patch.object(indexer_quota, 'note_request') as count, \
         mock.patch.object(api.session, 'get', return_value=_resp(429, {'Retry-After': '1800'})) as get:
        for _ in range(4):
            with pytest.raises(requests.HTTPError) as e:
                api.get(API, params=SEARCH)
            assert e.value.response.status_code == 429
    assert get.call_count == 1
    assert count.call_count == 1


def test_search_pause_lasts_as_long_as_the_block():
    from scraper import newznab
    newznab.reset_search_cooldowns()
    try:
        p.note_response(API, _resp(429, {'Retry-After': '1800'}))
        newznab._record_search_refusal(API, 'NZBGeek_1', 600, 429)
        assert newznab._search_cooldown_left(API) > 1790
    finally:
        newznab.reset_search_cooldowns()


def test_blocked_nzb_is_not_handed_to_cli_mount():
    from usenet import climount_client as cc
    client = cc.CliMountClient.__new__(cc.CliMountClient)
    client.base_url, client.download_folder = 'http://mount', ''
    p.note_response(API, _resp(429, {'Retry-After': '1800'}))
    err = requests.HTTPError('429', response=_resp(429))
    with mock.patch.object(client, 'is_enabled', return_value=True), \
         mock.patch.object(cc, 'api') as api:
        api.get.side_effect = err
        assert client.add_nzb(API + '?t=get&id=1', 'X') is None
    api.post.assert_not_called()


def test_blocked_nzb_is_not_handed_to_nzbdav():
    from usenet import nzbdav_client as nd
    client = nd.NzbdavClient.__new__(nd.NzbdavClient)
    client.default_category = 'x'
    p.note_response(API, _resp(429, {'Retry-After': '1800'}))
    with mock.patch.object(client, 'is_enabled', return_value=True), mock.patch.object(nd, 'api') as api:
        assert client.add_nzb(API + '?t=get&id=1', 'X', category='tv') is None
    api.post.assert_not_called()


def test_search_wait_applies_to_searches_only(monkeypatch):
    monkeypatch.setattr(p, 'SECONDS_PER_REQUEST', 0.2)
    for _ in range(p.BURST):
        p.wait_turn(API, SEARCH)
    with p.search_wait(0):
        with pytest.raises(p.IndexerBusy):
            p.wait_turn(API, SEARCH)
        p.wait_turn(API, GRAB)
    p.wait_turn(API, SEARCH)


def test_untimed_requests_use_up_turns():
    for _ in range(p.BURST):
        p.note_sent(API)
    with p.search_wait(0), pytest.raises(p.IndexerBusy):
        p.wait_turn(API, SEARCH)


def _busy_api(newznab, calls):
    def get(url, params=None, **kw):
        calls.append(url)
        if p.is_paced(url):
            raise p.IndexerBusy('busy')
        return mock.Mock(status_code=200, text='<rss><channel></channel></rss>', headers={}, url='u')
    return mock.patch.object(newznab.api, 'get', side_effect=get)


def test_busy_scrape_sends_no_fallback_searches_and_caches_nothing():
    from scraper import newznab
    calls = []
    cfg = {'url': 'https://api.nzbgeek.info', 'api_key': 'k'}
    with _busy_api(newznab, calls), mock.patch.object(newznab, '_cache_set') as cached:
        out = newznab.scrape_newznab_instance('NZBGeek_1', cfg, 'tt7654321', 'Busy Movie', 2020, 'movie')
    assert out == []
    assert 1 <= len(calls) <= 2      # the first pair only, not the cross-category retry
    cached.assert_not_called()


def test_busy_indexer_does_not_hold_up_a_season_search():
    from scraper import newznab
    calls = []
    scrapers = [('NZBGeek_1', {'url': 'https://api.nzbgeek.info', 'api_key': 'k'}),
                ('Other_1', {'url': 'https://other.test', 'api_key': 'k'})]
    with _busy_api(newznab, calls), mock.patch.object(newznab, '_cache_get', return_value=None), \
         mock.patch.object(newznab, '_cache_set'):
        newznab.scrape_newznab_season_aggregate(scrapers, 'tt7654321', 'Busy Show', 2020, 1, episode_count=40)
    assert sum('other.test' in u for u in calls) == 80
    assert sum('nzbgeek' in u for u in calls) <= 16
