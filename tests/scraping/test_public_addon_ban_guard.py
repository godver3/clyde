"""Public addon instances: stop asking a host that banned us, and reuse its
answers for longer.

Two users were blocked by a public Torrentio/Comet host on 2026-12-05 for "a
high volume of automated stream requests across a large number of titles".
After a ban every search still sent one request to it, and the same item was
asked again hourly (Upgrading) and on every wake (Sleeping).

- 3 refusals (403) in a row block the host: no requests, one check an hour,
  shown on Connections and the home tile.
- A public host's answer, a real "no streams" included, is reused for 2 h.
  Self-hosted instances keep the 5 min window; a manual scrape always asks.
"""
import os
import sys
import time
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import database  # noqa: E402,F401  -- import order: debrid <-> database is circular
from scraper import aiostreams, comet, http_refusal as hr, mediafusion, scraper_manager as sm, torrentio, zilean  # noqa: E402

T1 = 'https://torrentio.strem.fun/sort=qualitysize/stream/movie/tt0133093.json'
T2 = 'https://torrentio.strem.fun/sort=qualitysize/stream/movie/tt0234215.json'
T3 = 'https://torrentio.strem.fun/sort=qualitysize/stream/movie/tt0242653.json'


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    response.url = 'https://example.org/'
    return requests.exceptions.HTTPError(f'{status} Client Error', response=response)


def _ok(payload):
    response = mock.Mock()
    response.status_code = 200
    response.json.return_value = payload
    return response


class _Base(unittest.TestCase):
    def setUp(self):
        hr.clear_pauses()
        self.addCleanup(hr.clear_pauses)
        for mod in (torrentio, aiostreams, comet):
            patcher = mock.patch.object(mod.time, 'sleep')
            patcher.start()
            self.addCleanup(patcher.stop)


class BanBlockTests(_Base):
    def test_three_refusals_in_a_row_block_the_host(self):
        with mock.patch.object(torrentio.api, 'get', side_effect=_http_error(403)) as get, \
                self.assertLogs(level='WARNING') as logs:
            for url in (T1, T2, T3):
                torrentio.fetch_data(url)
            self.assertEqual(get.call_count, 3)
            torrentio.fetch_data(T1)
            self.assertEqual(get.call_count, 3)  # blocked: not sent
        self.assertTrue(any('most likely blocked this IP' in line for line in logs.output))
        status = hr.blocked_status(T1)
        self.assertEqual(status['kind'], 'blocked')
        self.assertEqual(status['host'], 'torrentio.strem.fun')
        self.assertIn('probably an IP ban', hr.describe_block(status))

    def test_a_success_between_refusals_resets_the_streak(self):
        side = [_http_error(403), _http_error(403), _ok({'streams': []}), _http_error(403), _http_error(403)]
        with mock.patch.object(torrentio.api, 'get', side_effect=side):
            for url in (T1, T2, T3, T1, T2):
                torrentio.fetch_data(url)
        self.assertIsNone(hr.blocked_status(T1))

    def test_config_refusals_do_not_count(self):
        for status in (401, 404):
            with mock.patch.object(torrentio.api, 'get', side_effect=_http_error(status)):
                for url in (T1, T2, T3):
                    torrentio.fetch_data(url)
        self.assertIsNone(hr.blocked_status(T1))

    def _block(self):
        with mock.patch.object(torrentio.api, 'get', side_effect=_http_error(403)):
            for url in (T1, T2, T3):
                torrentio.fetch_data(url)
        self.assertIsNotNone(hr.blocked_status(T1))

    def _hour_passes(self):
        with hr._lock:
            hr._blocked['torrentio.strem.fun']['retry_at'] = time.monotonic() - 1

    def test_one_check_an_hour_then_blocked_again(self):
        self._block()
        self._hour_passes()
        with mock.patch.object(torrentio.api, 'get', side_effect=_http_error(403)) as get:
            torrentio.fetch_data(T1)  # the hourly check
            torrentio.fetch_data(T2)  # everyone else waits for the next hour
        self.assertEqual(get.call_count, 1)
        self.assertGreater(hr.paused_seconds(T1), 3500)

    def test_a_check_that_is_answered_lifts_the_block(self):
        self._block()
        self._hour_passes()
        with mock.patch.object(torrentio.api, 'get', return_value=_ok({'streams': []})) as get:
            torrentio.fetch_data(T1)
            torrentio.fetch_data(T2)
        self.assertEqual(get.call_count, 2)
        self.assertIsNone(hr.blocked_status(T1))

    def test_comet_mediafusion_zilean_block_too(self):
        comet_url = 'https://comet.example.org/eyJ9/stream/movie/tt1.json'
        resp = mock.Mock(status_code=403, headers={})
        with mock.patch.object(comet, '_http_get', return_value=resp) as get:
            for _ in range(4):
                comet.fetch_data(comet_url)
        self.assertEqual(get.call_count, 3)

        mf_url = 'https://mf.example.org/cfg/stream/movie/tt1.json'
        with mock.patch.object(mediafusion.api, 'get', side_effect=_http_error(403)) as get:
            for _ in range(4):
                self.assertEqual(mediafusion.fetch_data(mf_url), {})
        self.assertEqual(get.call_count, 3)

        settings = {'url': 'https://zilean.example.org'}
        with mock.patch.object(zilean.api, 'get', side_effect=_http_error(403)) as get:
            for _ in range(4):
                self.assertEqual(zilean.scrape_zilean_instance('Zilean_1', settings, 'tt1', 'X', 2000, 'movie'), [])
        self.assertEqual(get.call_count, 3)
        self.assertEqual(hr.blocked_status('https://zilean.example.org/dmm/filtered')['kind'], 'blocked')

    def test_aiostreams_api_401_does_not_block(self):
        url = 'https://aio.example.org/api/v1/search'
        with mock.patch.object(aiostreams.api, 'get', side_effect=_http_error(401)) as get:
            for _ in range(4):
                aiostreams.fetch_api_data(url, 'u', 'p')
        self.assertEqual(get.call_count, 4)
        self.assertIsNone(hr.blocked_status(url))


class ConnectionsShowTheBlockTests(_Base):
    def test_tile_overlays_a_live_block(self):
        from utilities import connection_health as ch
        with mock.patch.object(ch, '_ensure_started'), \
                mock.patch.dict(ch._results, {}, clear=True), mock.patch.dict(ch._checked_at, {}, clear=True):
            ch.record('scrapers', [{'name': 'Torrentio (Torrentio_1)', 'connected': True},
                                   {'name': 'Zilean (Zilean_1)', 'connected': True}])
            with mock.patch.object(torrentio.api, 'get', side_effect=_http_error(403)):
                for url in (T1, T2, T3):
                    torrentio.fetch_data(url)
            scrapers = {'Torrentio_1': {'type': 'Torrentio', 'enabled': True},
                        'Zilean_1': {'type': 'Zilean', 'enabled': True, 'url': 'http://zilean:8181'}}
            with mock.patch('utilities.settings.get_setting', return_value=scrapers):
                s = ch.summary()
        self.assertEqual(s['ok'], 1)
        self.assertEqual([d['name'] for d in s['down']], ['Torrentio (Torrentio_1)'])
        self.assertIn('refused every request', s['down'][0]['error'])

    def test_connections_page_reports_the_block_without_a_request(self):
        import routes.connections_routes as cr
        with mock.patch.object(torrentio.api, 'get', side_effect=_http_error(403)):
            for url in (T1, T2, T3):
                torrentio.fetch_data(url)
        with mock.patch('scraper.torrentio.scrape_torrentio_instance',
                        side_effect=AssertionError('must not search a blocked host')):
            result = cr.check_scraper_connection('Torrentio_1', {'type': 'Torrentio', 'enabled': True})
        self.assertFalse(result['connected'])
        self.assertIn('torrentio.strem.fun', result['error'])


class PublicHostTests(unittest.TestCase):
    def test_public_and_self_hosted(self):
        public = ['https://torrentio.strem.fun', 'https://comet.elfhosted.com/x', 'http://8.8.8.8:80']
        private = ['http://localhost:7000', 'http://comet:2020', 'http://192.168.1.5:8080',
                   'http://10.0.0.2', 'http://127.0.0.1:3000', 'http://nas.local:80',
                   'http://aio.home.arpa', 'http://box.tail1234.ts.net', 'http://[::1]:80', '']
        for url in public:
            self.assertTrue(hr.is_public_host(url), url)
        for url in private:
            self.assertFalse(hr.is_public_host(url), url)


ARGS = {'instance': 'Torrentio_1', 'settings': {'enabled': True, 'opts': ''},
        'imdb_id': 'tt0133093', 'title': 'The Matrix', 'year': 1999,
        'content_type': 'movie', 'season': None, 'episode': None, 'multi': False}
RESULT = [{'title': 'The.Matrix.1999.1080p', 'info_hash': 'a' * 40}]


def _call(fn, scraper_type='Torrentio', settings=None, **override):
    args = {**ARGS, **override}
    if settings is not None:
        args['settings'] = settings
    return sm.call_id_only_scraper(fn, args['instance'], scraper_type, args['settings'], args)


def _age(seconds):
    key = next(iter(sm._id_result_cache))
    ts, ttl, res = sm._id_result_cache[key]
    sm._id_result_cache[key] = (ts - seconds, ttl, res)


class PublicAnswerReuseTests(_Base):
    def setUp(self):
        super().setUp()
        sm._id_result_cache.clear()
        self.addCleanup(sm._id_result_cache.clear)
        sm._id_inflight._results.clear()
        self.addCleanup(sm._id_inflight._results.clear)

    def test_public_answer_is_reused_for_two_hours(self):
        fake = mock.Mock(return_value=RESULT)
        _call(fake)
        _age(90 * 60)
        self.assertEqual(_call(fake), RESULT)
        self.assertEqual(fake.call_count, 1)
        _age(31 * 60)
        _call(fake)
        self.assertEqual(fake.call_count, 2)

    def test_self_hosted_answer_keeps_five_minutes(self):
        fake = mock.Mock(return_value=RESULT)
        own = {'enabled': True, 'url': 'http://comet:2020'}
        _call(fake, 'Comet', own)
        _age(6 * 60)
        _call(fake, 'Comet', own)
        self.assertEqual(fake.call_count, 2)

    def test_public_no_streams_answer_is_kept(self):
        fetch = hr.tracked_fetch(lambda url: {'streams': []})

        def scraper(**kwargs):
            fetch(T1)
            return []
        fake = mock.Mock(side_effect=scraper)
        _call(fake)
        _call(fake)
        self.assertEqual(fake.call_count, 1)

    def test_empty_after_a_failure_is_not_kept(self):
        fetch = hr.tracked_fetch(lambda url: {})

        def scraper(**kwargs):
            fetch(T1)
            return []
        fake = mock.Mock(side_effect=scraper)
        _call(fake)
        _call(fake)
        self.assertEqual(fake.call_count, 2)

    def test_empty_after_comet_notice_is_not_kept(self):
        notice = {'streams': [{'name': '[🔄] Comet', 'description': 'Scraping in progress', 'url': 'https://comet.feels.legal'}]}
        url = 'https://comet.example.org/eyJ9/stream/movie/tt0133093.json'
        resp = mock.Mock(status_code=200, headers={})
        resp.json.return_value = notice
        settings = {'enabled': True, 'url': 'https://comet.example.org/eyJ9/manifest.json'}
        with mock.patch.object(comet, '_http_get', return_value=resp), \
                mock.patch.object(comet, 'derive_base_url', return_value='https://comet.example.org/eyJ9'), \
                mock.patch.object(comet, 'get_imdb_aliases', return_value=['tt0133093']), \
                mock.patch.object(comet, 'construct_url', return_value=url):
            _call(comet.scrape_comet_instance, 'Comet', settings, instance='Comet_1')
        self.assertEqual(sm._id_result_cache, {})

    def test_manual_scrape_asks_again_and_refreshes(self):
        fake = mock.Mock(return_value=RESULT)
        _call(fake)
        with sm.fresh_id_answers():
            _call(fake)
        self.assertEqual(fake.call_count, 2)
        _call(fake)
        self.assertEqual(fake.call_count, 2)


if __name__ == '__main__':
    unittest.main()
