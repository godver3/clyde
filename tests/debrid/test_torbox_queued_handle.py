"""A TorBox ``queued:<id>`` handle is never reported as missing.

get_torrent_info used to send the handle to /torrents/mylist, get nothing back
and return None. Checking read that as NOT_FOUND, returned the item to Wanted
and added the hash to not-wanted while TorBox went on to start the job.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import database  # noqa: F401  (app import order)
from debrid.status import TorrentFetchStatus
from debrid.torbox.client import TorboxProvider

HANDLE = 'queued:777'
HASH = 'a' * 40


def _provider(mapping=None):
    p = TorboxProvider.__new__(TorboxProvider)
    p._api_key = 'k'
    p._status = {}
    p._cached_torrent_ids = {}
    p._cached_torrent_titles = {}
    p._all_torrent_ids = dict(mapping or {})
    return p


class QueuedHandleTests(unittest.TestCase):
    def test_unresolved_handle_reports_downloading_not_missing(self):
        p = _provider({HASH: HANDLE})
        with mock.patch.object(p, '_find_existing_torrent', return_value=None), \
                mock.patch('debrid.torbox.client.make_request') as req:
            result = p.get_torrent_info_with_status(HANDLE)
        req.assert_not_called()  # the handle is not a mylist id
        self.assertEqual(result.status, TorrentFetchStatus.OK)
        self.assertEqual(result.data['status'], 'downloading')
        self.assertEqual(result.data['hash'], HASH)

    def test_handle_without_a_hash_mapping_still_not_missing(self):
        p = _provider()  # e.g. after a restart
        result = p.get_torrent_info_with_status(HANDLE)
        self.assertEqual(result.status, TorrentFetchStatus.OK)
        self.assertEqual(result.data['status'], 'downloading')

    def test_lookup_error_keeps_waiting(self):
        p = _provider({HASH: HANDLE})
        with mock.patch.object(p, '_find_existing_torrent', side_effect=RuntimeError('502')):
            result = p.get_torrent_info_with_status(HANDLE)
        self.assertEqual(result.status, TorrentFetchStatus.OK)

    def test_handle_resolves_to_real_torrent_once_listed(self):
        p = _provider({HASH: HANDLE})
        with mock.patch.object(p, '_find_existing_torrent', return_value={'id': 555, 'hash': HASH}), \
                mock.patch('debrid.torbox.client.make_request',
                           return_value={'data': {'id': 555, 'hash': HASH, 'name': 'X',
                                                  'download_state': 'cached', 'progress': 1, 'files': []}}):
            info = p.get_torrent_info(HANDLE)
        self.assertEqual(info['id'], '555')
        self.assertEqual(info['status'], 'downloaded')
        self.assertEqual(p._all_torrent_ids[HASH], '555')

    def test_real_ids_still_use_mylist(self):
        p = _provider()
        with mock.patch('debrid.torbox.client.make_request', return_value={'data': []}) as req:
            self.assertIsNone(p.get_torrent_info('555'))
        req.assert_called_once()


class QueuedHandleKeepsResolvingTests(unittest.TestCase):
    REAL = {'data': {'id': 555, 'hash': HASH, 'name': 'X', 'download_state': 'cached',
                     'progress': 1, 'files': []}}

    def test_handle_still_resolves_after_the_first_call(self):
        # Review finding: resolving overwrote the only hash -> handle entry, so the
        # second call for the same handle fell back to the empty placeholder.
        p = _provider({HASH: HANDLE})
        with mock.patch.object(p, '_find_existing_torrent', return_value={'id': 555, 'hash': HASH}), \
                mock.patch('debrid.torbox.client.make_request', return_value=self.REAL):
            first = p.get_torrent_info(HANDLE)
            second = p.get_torrent_info(HANDLE)
        self.assertEqual(first['id'], '555')
        self.assertEqual(second['id'], '555')

    def test_handle_resolves_after_restart_from_the_items_magnet(self):
        p = _provider()  # restart: no in-memory mapping at all
        rows = [{'filled_by_magnet': f'magnet:?xt=urn:btih:{HASH.upper()}&dn=x'}]
        with mock.patch('database.database_reading.get_media_items_by_torrent_id', return_value=rows), \
                mock.patch.object(p, '_find_existing_torrent', return_value={'id': 555, 'hash': HASH}) as find, \
                mock.patch('debrid.torbox.client.make_request', return_value=self.REAL):
            info = p.get_torrent_info(HANDLE)
        find.assert_called_with(HASH)
        self.assertEqual(info['id'], '555')


class QueuedHandleRemovalAndLossTests(unittest.TestCase):
    def test_removing_a_resolved_handle_deletes_the_real_torrent(self):
        p = _provider({HASH: HANDLE})
        p._queued_handle_resolved()[HANDLE] = '555'
        p.update_status = mock.Mock()
        with mock.patch.object(p, 'get_torrent_info', return_value={'id': '555', 'hash': HASH}), \
                mock.patch('debrid.torbox.client.make_request', return_value={'success': True}) as req, \
                mock.patch('database.torrent_tracking.mark_torrent_removed'):
            self.assertTrue(p.remove_torrent(HANDLE))
        sent = req.call_args.kwargs.get('json_data') or {}
        self.assertEqual(sent.get('torrent_id'), 555)

    def test_unresolved_handle_removal_is_a_noop(self):
        p = _provider()
        with mock.patch.object(p, '_find_existing_torrent', return_value=None), \
                mock.patch('database.database_reading.get_media_items_by_torrent_id', return_value=[]), \
                mock.patch('debrid.torbox.client.make_request') as req:
            self.assertTrue(p.remove_torrent(HANDLE))
        req.assert_not_called()

    def test_resolved_torrent_that_disappeared_reads_as_missing(self):
        p = _provider({HASH: HANDLE})
        p._queued_handle_resolved()[HANDLE] = '555'
        with mock.patch('debrid.torbox.client.make_request', return_value={'data': []}):
            self.assertIsNone(p.get_torrent_info(HANDLE))

    def test_unresolved_handle_lookups_are_rate_limited(self):
        p = _provider({HASH: HANDLE})
        with mock.patch.object(p, '_find_existing_torrent', return_value=None) as find:
            p.get_torrent_info(HANDLE)
            p.get_torrent_info(HANDLE)
        self.assertEqual(find.call_count, 1)

    def test_already_gone_needs_a_real_404(self):
        self.assertTrue(TorboxProvider._delete_already_gone('404 Client Error: Not Found'))
        self.assertFalse(TorboxProvider._delete_already_gone('500 error deleting transfer 140412'))


if __name__ == '__main__':
    unittest.main()
