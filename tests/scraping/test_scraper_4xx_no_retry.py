"""A refused scraper request (HTTP 4xx) is not sent again.

api.get() raises on any non-2xx, so the Torrentio and AIOStreams retry loops
caught a 403/429 as a RequestException and sent it four times within about
four seconds. A log from a user whose public Zilean/MediaFusion/AIOStreams
instances answered 403 to every request (2026-12-05) showed ~9,800 AIOStreams
and ~9,400 Torrentio (429) requests for ~2,400 searches each.

Now: a 4xx returns at once, a 429 also pauses that host (Retry-After, else
60s), and 5xx / network errors keep their retries.
"""
import os
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import database  # noqa: E402,F401  -- import order: debrid <-> database is circular
from scraper import aiostreams, comet, http_refusal, torrentio  # noqa: E402

TORRENTIO_URL = 'https://torrentio.strem.fun/sort=qualitysize/stream/movie/tt0133093.json'
COMET_URL = 'https://comet.example.org/eyJzZWNyZXQiOiJrZXkifQ==/stream/movie/tt0133093.json'
AIO_URL = 'https://aio.example.org/api/v1/search?type=movie&id=tt0133093&requiredFields=infoHash'


def _http_error(status, headers=None):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    response.url = 'https://example.org/'
    return requests.exceptions.HTTPError(f'{status} Client Error', response=response)


def _ok(payload):
    response = mock.Mock()
    response.status_code = 200
    response.json.return_value = payload
    return response


class _Base(unittest.TestCase):
    def setUp(self):
        http_refusal.clear_pauses()
        self.addCleanup(http_refusal.clear_pauses)
        for mod in (torrentio, aiostreams, comet):
            patcher = mock.patch.object(mod.time, 'sleep')
            patcher.start()
            self.addCleanup(patcher.stop)


class TorrentioRefusalTest(_Base):
    def test_403_is_sent_once(self):
        with mock.patch.object(torrentio.api, 'get', side_effect=_http_error(403)) as get:
            self.assertEqual(torrentio.fetch_data(TORRENTIO_URL), {})
        self.assertEqual(get.call_count, 1)
        self.assertEqual(http_refusal.paused_seconds(TORRENTIO_URL), 0)

    def test_429_is_sent_once_and_pauses_the_host(self):
        err = _http_error(429, {'Retry-After': '120'})
        with mock.patch.object(torrentio.api, 'get', side_effect=err) as get:
            self.assertEqual(torrentio.fetch_data(TORRENTIO_URL), {})
            self.assertEqual(get.call_count, 1)
            self.assertGreater(http_refusal.paused_seconds(TORRENTIO_URL), 100)
            # The next search during the pause sends nothing.
            other = TORRENTIO_URL.replace('tt0133093', 'tt0111161')
            self.assertEqual(torrentio.fetch_data(other), {})
            self.assertEqual(get.call_count, 1)

    def test_429_without_retry_after_uses_default(self):
        with mock.patch.object(torrentio.api, 'get', side_effect=_http_error(429)):
            torrentio.fetch_data(TORRENTIO_URL)
        left = http_refusal.paused_seconds(TORRENTIO_URL)
        self.assertGreater(left, http_refusal.RATE_LIMIT_PAUSE_DEFAULT - 5)
        self.assertLessEqual(left, http_refusal.RATE_LIMIT_PAUSE_DEFAULT)

    def test_5xx_still_retried(self):
        side = [_http_error(502), _http_error(503), _ok({'streams': []})]
        with mock.patch.object(torrentio.api, 'get', side_effect=side) as get:
            self.assertEqual(torrentio.fetch_data(TORRENTIO_URL), {'streams': []})
        self.assertEqual(get.call_count, 3)

    def test_network_error_still_retried(self):
        side = [requests.exceptions.ConnectionError('reset'), _ok({'streams': [1]})]
        with mock.patch.object(torrentio.api, 'get', side_effect=side) as get:
            self.assertEqual(torrentio.fetch_data(TORRENTIO_URL), {'streams': [1]})
        self.assertEqual(get.call_count, 2)

    def test_success_unchanged(self):
        with mock.patch.object(torrentio.api, 'get', return_value=_ok({'streams': [1, 2]})) as get:
            self.assertEqual(torrentio.fetch_data(TORRENTIO_URL), {'streams': [1, 2]})
        self.assertEqual(get.call_count, 1)

    def test_pause_expires(self):
        with mock.patch.object(torrentio.api, 'get', side_effect=_http_error(429)):
            torrentio.fetch_data(TORRENTIO_URL)
        with mock.patch.object(http_refusal.time, 'monotonic',
                               return_value=http_refusal.time.monotonic() + 3600):
            self.assertEqual(http_refusal.paused_seconds(TORRENTIO_URL), 0)


class AIOStreamsRefusalTest(_Base):
    def test_fetch_data_403_is_sent_once(self):
        with mock.patch.object(aiostreams.api, 'get', side_effect=_http_error(403)) as get:
            self.assertEqual(aiostreams.fetch_data(AIO_URL), {})
        self.assertEqual(get.call_count, 1)

    def test_fetch_api_data_403_is_sent_once(self):
        with mock.patch.object(aiostreams.api, 'get', side_effect=_http_error(403)) as get:
            self.assertEqual(aiostreams.fetch_api_data(AIO_URL, 'uuid', 'pw'), {})
        self.assertEqual(get.call_count, 1)

    def test_fetch_api_data_401_logs_auth_hint(self):
        with mock.patch.object(aiostreams.api, 'get', side_effect=_http_error(401)) as get, \
                self.assertLogs(level='ERROR') as logs:
            self.assertEqual(aiostreams.fetch_api_data(AIO_URL, 'uuid', 'pw'), {})
        self.assertEqual(get.call_count, 1)
        self.assertTrue(any('check UUID and password' in line for line in logs.output))

    def test_fetch_api_data_429_pauses_only_that_host(self):
        with mock.patch.object(aiostreams.api, 'get', side_effect=_http_error(429)) as get:
            aiostreams.fetch_api_data(AIO_URL, 'uuid', 'pw')
            aiostreams.fetch_api_data(AIO_URL, 'uuid', 'pw')
        self.assertEqual(get.call_count, 1)
        self.assertEqual(http_refusal.paused_seconds('https://other.example.org/api/v1/search'), 0)
        self.assertEqual(http_refusal.paused_seconds(TORRENTIO_URL), 0)

    def test_fetch_api_data_5xx_still_retried(self):
        side = [_http_error(500), _ok({'success': True, 'data': {}})]
        with mock.patch.object(aiostreams.api, 'get', side_effect=side) as get:
            self.assertEqual(aiostreams.fetch_api_data(AIO_URL, 'uuid', 'pw'),
                             {'success': True, 'data': {}})
        self.assertEqual(get.call_count, 2)



def _status(status, headers=None, payload=None):
    response = mock.Mock()
    response.status_code = status
    response.headers = headers or {}
    response.json.return_value = payload if payload is not None else {}
    return response


class CometRefusalTest(_Base):
    """Comet reads the status itself (api.session.get, no raise_for_status)
    and resent a 429 four times with no pause."""

    def test_429_is_sent_once_and_pauses_the_host(self):
        with mock.patch.object(comet, '_http_get', return_value=_status(429, {'Retry-After': '120'})) as get:
            self.assertEqual(comet.fetch_data(COMET_URL), {})
            self.assertEqual(comet.fetch_data(COMET_URL), {})
        self.assertEqual(get.call_count, 1)
        self.assertGreater(http_refusal.paused_seconds(COMET_URL), 100)

    def test_429_log_names_the_host_not_the_config(self):
        with mock.patch.object(comet, '_http_get', return_value=_status(429)), \
                self.assertLogs(level='DEBUG') as logs:
            comet.fetch_data(COMET_URL)
        self.assertFalse(any('eyJzZWNyZXQi' in line for line in logs.output))

    def test_403_is_sent_once_without_pause(self):
        with mock.patch.object(comet, '_http_get', return_value=_status(403)) as get:
            self.assertEqual(comet.fetch_data(COMET_URL), {})
        self.assertEqual(get.call_count, 1)
        self.assertEqual(http_refusal.paused_seconds(COMET_URL), 0)

    def test_5xx_still_retried(self):
        side = [_status(502), _status(200, payload={'streams': []})]
        with mock.patch.object(comet, '_http_get', side_effect=side) as get:
            self.assertEqual(comet.fetch_data(COMET_URL), {'streams': []})
        self.assertEqual(get.call_count, 2)


if __name__ == '__main__':
    unittest.main()
