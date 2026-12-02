"""remove_torrent reports a failed delete instead of calling it a success.

make_request (Real-Debrid / AllDebrid) returns None once its own retries are
used up (429/503), which used to be read as "deleted". Premiumize and
Debrid-Link swallowed every error and returned False, which no caller checked.
All four now raise ProviderUnavailableError for a real failure and treat
"already gone" as success.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import database  # noqa: F401  (app import order)
from debrid.base import ProviderUnavailableError
from debrid.alldebrid.client import AllDebridProvider
from debrid.alldebrid.exceptions import AllDebridNotFoundError
from debrid.debridlink.client import DebridLinkProvider
from debrid.premiumize.client import PremiumizeProvider
from debrid.real_debrid.client import RealDebridProvider


def _bare(cls):
    p = cls.__new__(cls)
    p._load_api_key = lambda: 'k'
    p._cached_torrent_ids = {}
    p._cached_torrent_titles = {}
    p._all_torrent_ids = {}
    p._files_cache = {}
    return p


class RealDebridRemoveTests(unittest.TestCase):
    def setUp(self):
        self.p = _bare(RealDebridProvider)
        self.p.get_torrent_info = mock.Mock(return_value=None)
        self.p.update_status = mock.Mock()

    def test_none_from_make_request_is_a_failure(self):
        with mock.patch('debrid.real_debrid.client.make_request', return_value=None) as req, \
                mock.patch('debrid.real_debrid.client.time.sleep'):
            with self.assertRaises(ProviderUnavailableError) as ctx:
                self.p.remove_torrent('ABC', skip_hash_tracking=True)
        self.assertEqual(req.call_count, 1)  # make_request already retried; no compounding
        self.assertIn('429', str(ctx.exception))  # callers' "abort and retry later" marker
        self.p.update_status.assert_not_called()

    def test_204_is_success(self):
        with mock.patch('debrid.real_debrid.client.make_request',
                        return_value={'success': True, 'status_code': 204}):
            self.p.remove_torrent('ABC', skip_hash_tracking=True)
        self.p.update_status.assert_called_once()

    def test_404_means_already_gone(self):
        err = ProviderUnavailableError('Request failed: 404 Client Error: Not Found')
        with mock.patch('debrid.real_debrid.client.make_request', side_effect=err):
            self.p.remove_torrent('ABC', skip_hash_tracking=True)
        self.p.update_status.assert_called_once()


class AllDebridRemoveTests(unittest.TestCase):
    def setUp(self):
        self.p = _bare(AllDebridProvider)
        self.p.get_torrent_info = mock.Mock(return_value=None)
        self.p.update_status = mock.Mock()

    def test_none_from_make_request_is_a_failure(self):
        with mock.patch('debrid.alldebrid.client.make_request', return_value=None):
            with self.assertRaises(ProviderUnavailableError) as ctx:
                self.p.remove_torrent('42')
        self.assertIn('429', str(ctx.exception))
        self.p.update_status.assert_not_called()

    def test_failed_delete_of_an_id_containing_404_is_not_already_gone(self):
        # Review finding: the "no response" error names the torrent id, and the
        # "already gone" check used a bare '404' substring test on that message.
        with mock.patch('debrid.alldebrid.client.make_request', return_value=None):
            with self.assertRaises(ProviderUnavailableError):
                self.p.remove_torrent('1404077')
        self.p.update_status.assert_not_called()

    def test_success_status(self):
        with mock.patch('debrid.alldebrid.client.make_request',
                        return_value={'status': 'success', 'data': {'message': 'deleted'}}):
            self.p.remove_torrent('42')
        self.p.update_status.assert_called_once()

    def test_error_status_is_a_failure(self):
        with mock.patch('debrid.alldebrid.client.make_request',
                        return_value={'status': 'error', 'error': {'message': 'boom'}}):
            with self.assertRaises(ProviderUnavailableError):
                self.p.remove_torrent('42')

    def test_unknown_magnet_is_already_gone(self):
        err = AllDebridNotFoundError('AllDebrid API error MAGNET_INVALID_ID: no such magnet')
        with mock.patch('debrid.alldebrid.client.make_request', side_effect=err):
            self.p.remove_torrent('42')  # no raise
        self.p.update_status.assert_called_once()

    def test_unknown_magnet_is_not_retried_by_make_request(self):
        from debrid.alldebrid import api as ad_api
        self.assertIs(ad_api.ALLDEBRID_ERROR_CODES['MAGNET_INVALID_ID'], AllDebridNotFoundError)
        self.assertFalse(issubclass(AllDebridNotFoundError, ad_api.AllDebridAPIError))


class PremiumizeRemoveTests(unittest.TestCase):
    def setUp(self):
        self.p = _bare(PremiumizeProvider)
        self.p._cached_torrent_ids = {'h': 'T1', 'g': 'T2'}

    def test_success_clears_cache(self):
        with mock.patch.object(self.p, '_req', return_value={'status': 'success'}):
            self.assertTrue(self.p.remove_torrent('T1'))
        self.assertEqual(self.p._cached_torrent_ids, {'g': 'T2'})

    def test_error_response_raises_and_keeps_cache(self):
        with mock.patch.object(self.p, '_req', return_value={'status': 'error', 'message': 'busy'}):
            with self.assertRaises(ProviderUnavailableError):
                self.p.remove_torrent('T1')
        self.assertIn('h', self.p._cached_torrent_ids)

    def test_request_exception_raises(self):
        with mock.patch.object(self.p, '_req', side_effect=ProviderUnavailableError('Premiumize request timed out')):
            with self.assertRaises(ProviderUnavailableError):
                self.p.remove_torrent('T1')

    def test_empty_response_raises(self):
        with mock.patch.object(self.p, '_req', return_value=None):
            with self.assertRaises(ProviderUnavailableError):
                self.p.remove_torrent('T1')

    def test_not_found_is_already_gone(self):
        with mock.patch.object(self.p, '_req', return_value={'status': 'error', 'message': 'Transfer not found'}):
            self.assertTrue(self.p.remove_torrent('T1'))


class DebridLinkRemoveTests(unittest.TestCase):
    def setUp(self):
        self.p = _bare(DebridLinkProvider)
        self.p._cached_torrent_ids = {'h': 'T1'}

    def test_success_clears_cache(self):
        with mock.patch('debrid.debridlink.client.make_request', return_value={'success': True}):
            self.assertTrue(self.p.remove_torrent('T1'))
        self.assertEqual(self.p._cached_torrent_ids, {})

    def test_failure_raises_and_keeps_cache(self):
        with mock.patch('debrid.debridlink.client.make_request',
                        side_effect=ProviderUnavailableError('Debrid-Link unavailable [x]: down')):
            with self.assertRaises(ProviderUnavailableError):
                self.p.remove_torrent('T1')
        self.assertIn('h', self.p._cached_torrent_ids)

    def test_not_found_is_already_gone(self):
        from debrid.debridlink.exceptions import DebridLinkAPIError
        with mock.patch('debrid.debridlink.client.make_request',
                        side_effect=DebridLinkAPIError('Debrid-Link API error [notFound]: no torrent')):
            self.assertTrue(self.p.remove_torrent('T1'))


if __name__ == '__main__':
    unittest.main()


class HasStatusTests(unittest.TestCase):
    def test_status_codes_match_only_as_their_own_number(self):
        from debrid.base import has_status
        self.assertTrue(has_status('Request failed: 404 Client Error: Not Found', 404))
        self.assertTrue(has_status(Exception('no response after retries (HTTP 429/503 or network error)'), 429))
        self.assertTrue(has_status('HTTP 429', 429))
        self.assertFalse(has_status('Failed to remove torrent 1404077', 404))
        self.assertFalse(has_status('Torbox delete of 4290 failed', 429))
        self.assertFalse(has_status(None, 404))

    def test_status_code_inside_an_alphanumeric_id_does_not_match(self):
        # Review finding: the digit-only boundary still matched a code embedded in
        # an alphanumeric id, turning a failed delete of "AB404CD" into "already gone".
        from debrid.base import has_status
        self.assertFalse(has_status('Failed to remove torrent AB404CD', 404))
        self.assertFalse(has_status('remove of job f429e failed', 429))
        self.assertFalse(has_status('torrent 404abc not removed', 404))
        self.assertFalse(has_status('torrent ab404 not removed', 404))
        # Real statuses keep matching, letters elsewhere in the message or not.
        self.assertTrue(has_status('404 Client Error: Not Found for url', 404))
        self.assertTrue(has_status('HTTP 429/503', 429))
        self.assertTrue(has_status('HTTP 429/503', 503))
        self.assertTrue(has_status('Request failed (429)', 429))
        self.assertTrue(has_status('status=404', 404))
