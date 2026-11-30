"""TorBox and HighWay remove_torrent report a failed delete instead of False.

Both used to swallow every error and return False, which no caller checks, so
the torrent stayed on the account while the caller logged a successful removal.
They now raise ProviderUnavailableError like Real-Debrid, AllDebrid and
Premiumize; "already gone" (404 / not found) is still success.
"""
import unittest
from unittest import mock

import database  # noqa: F401 - app import order

from debrid.base import ProviderUnavailableError
from debrid.highway.client import HighwayProvider
from debrid.highway.exceptions import HighwayAPIError
from debrid.torbox.client import TorboxProvider
from debrid.torbox.exceptions import TorboxAPIError


def _torbox():
    p = TorboxProvider.__new__(TorboxProvider)
    p._api_key = 'k'
    p._cached_torrent_ids = {'h1': '7'}
    p._cached_torrent_titles = {'h1': 'T'}
    p._all_torrent_ids = {'h1': '7'}
    p.update_status = mock.Mock()
    p.get_torrent_info = mock.Mock(return_value={'hash': 'H1'})
    return p


class TorboxRemoveTests(unittest.TestCase):
    def setUp(self):
        self.p = _torbox()
        patcher = mock.patch('database.torrent_tracking.mark_torrent_removed')
        self.mark = patcher.start()
        self.addCleanup(patcher.stop)

    def test_success(self):
        with mock.patch('debrid.torbox.client.make_request', return_value={'success': True}) as req:
            self.assertTrue(self.p.remove_torrent('7', 'why'))
        self.assertEqual(req.call_args.kwargs['json_data'], {'operation': 'delete', 'torrent_id': 7})
        self.p.update_status.assert_called_once()
        self.mark.assert_called_once_with('h1', 'why')
        self.assertEqual(self.p._cached_torrent_ids, {})

    def test_failure_raises_and_changes_nothing(self):
        with mock.patch('debrid.torbox.client.make_request', side_effect=TorboxAPIError('unavailable (HTTP 503)')):
            with self.assertRaises(ProviderUnavailableError):
                self.p.remove_torrent('7')
        self.p.update_status.assert_not_called()
        self.mark.assert_not_called()
        self.assertEqual(self.p._cached_torrent_ids, {'h1': '7'})

    def test_provider_unavailable_is_propagated_as_unavailable(self):
        with mock.patch('debrid.torbox.client.make_request', side_effect=ProviderUnavailableError('Torbox request timed out')):
            with self.assertRaises(ProviderUnavailableError):
                self.p.remove_torrent('7')

    def test_already_gone_is_success(self):
        for err in (ProviderUnavailableError('Torbox request failed: 404 - {}'),
                    TorboxAPIError('Torbox API error ITEM_NOT_FOUND: Item not found')):
            self.p.update_status.reset_mock()
            with mock.patch('debrid.torbox.client.make_request', side_effect=err):
                self.assertTrue(self.p.remove_torrent('7'))
            self.p.update_status.assert_called_once()

    def test_info_lookup_failure_does_not_block_delete(self):
        self.p.get_torrent_info.side_effect = RuntimeError('boom')
        with mock.patch('debrid.torbox.client.make_request', return_value={'success': True}):
            self.assertTrue(self.p.remove_torrent('7'))

    def test_queued_handle_is_a_noop_true(self):
        with mock.patch('debrid.torbox.client.make_request') as req:
            self.assertTrue(self.p.remove_torrent('queued:abc'))
        req.assert_not_called()
        self.p.update_status.assert_not_called()


def _highway():
    p = HighwayProvider.__new__(HighwayProvider)
    p._api_key = 'token'
    p._cached_torrent_ids = {}
    p._cached_torrent_titles = {}
    p._all_torrent_ids = {'h': '5'}
    p.update_status = mock.Mock()
    return p


class HighwayRemoveTests(unittest.TestCase):
    def setUp(self):
        self.p = _highway()

    def _delete(self, **kw):
        return mock.patch('debrid.highway.client.hw.delete_torrent', **kw)

    def test_removed(self):
        with self._delete(return_value={'removed': True}):
            self.assertTrue(self.p.remove_torrent('5'))
        self.p.update_status.assert_called_once()
        self.assertEqual(self.p._all_torrent_ids, {})

    def test_not_found_is_already_gone(self):
        with self._delete(return_value={'removed': False, 'reason': 'not_found'}):
            self.assertTrue(self.p.remove_torrent('5'))

    def test_404_error_is_already_gone(self):
        with self._delete(side_effect=HighwayAPIError('HighWay request failed: 404 not_found: nope')):
            self.assertTrue(self.p.remove_torrent('5'))

    def test_not_owner_raises(self):
        with self._delete(return_value={'removed': False, 'reason': 'not_owner'}):
            with self.assertRaises(ProviderUnavailableError):
                self.p.remove_torrent('5')
        self.p.update_status.assert_not_called()
        self.assertEqual(self.p._all_torrent_ids, {'h': '5'})

    def test_other_reason_raises(self):
        with self._delete(return_value={'removed': False, 'reason': 'busy'}):
            with self.assertRaises(ProviderUnavailableError):
                self.p.remove_torrent('5')

    def test_request_failure_raises(self):
        with self._delete(side_effect=ProviderUnavailableError('HighWay request timed out')):
            with self.assertRaises(ProviderUnavailableError):
                self.p.remove_torrent('5')
        self.p.update_status.assert_not_called()

    def test_temporary_add_cleanup_failure_does_not_mask_file_list(self):
        info = {'status': 'downloaded', 'files': [{'path': 'a.mkv'}], 'filename': 'P'}
        with mock.patch.object(self.p, '_extract_hash', return_value=None), \
                mock.patch.object(self.p, 'add_torrent', return_value='9'), \
                mock.patch.object(self.p, 'get_torrent_info', return_value=info), \
                self._delete(side_effect=ProviderUnavailableError('HighWay request timed out')):
            files, name, torrent_id = self.p.get_torrent_file_list('magnet:?xt=urn:btih:' + 'a' * 40)
        self.assertEqual((name, torrent_id), ('P', '9'))


if __name__ == '__main__':
    unittest.main()
