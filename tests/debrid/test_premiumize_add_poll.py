"""Premiumize add_torrent backs off while polling and cleans up a failed transfer.

It used to list every transfer once a second for up to 30 s, and left a transfer
that errored mid-poll on the account.
"""
import types
import unittest
from unittest import mock

import database  # noqa: F401 - app import order

from debrid.base import TorrentAdditionError
from debrid.premiumize.client import PremiumizeProvider

MAGNET = 'magnet:?xt=urn:btih:' + 'a' * 40


class _Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def sleep(self, secs):
        self.sleeps.append(secs)
        self.now += secs

    def monotonic(self):
        return self.now


def _provider():
    p = PremiumizeProvider.__new__(PremiumizeProvider)
    p._cached_torrent_ids = {}
    p._all_torrent_ids = {}
    p._req = mock.Mock(return_value={'status': 'success', 'id': 'T1', 'name': 'n'})
    return p


class AddPollTests(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock()
        patcher = mock.patch('debrid.premiumize.client.time',
                             types.SimpleNamespace(sleep=self.clock.sleep, monotonic=self.clock.monotonic))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.p = _provider()

    def test_polls_with_backoff_within_the_budget(self):
        running = [{'id': 'T1', 'status': 'running'}]
        with mock.patch.object(self.p, '_list_transfers_raw', return_value=running) as lst:
            self.assertEqual(self.p.add_torrent(MAGNET), 'T1')  # unfinished: handed to the checking queue
        self.assertEqual(self.clock.sleeps[:5], [1, 2, 4, 8, 8])
        self.assertLessEqual(sum(self.clock.sleeps), 30)
        self.assertGreaterEqual(sum(self.clock.sleeps), 29)
        self.assertLess(lst.call_count, 10)  # was 30 one-second polls

    def test_stops_polling_once_finished(self):
        seq = [[{'id': 'T1', 'status': 'running'}], [{'id': 'T1', 'status': 'finished'}]]
        with mock.patch.object(self.p, '_list_transfers_raw', side_effect=seq) as lst, \
                mock.patch.object(self.p, 'get_torrent_info', return_value=None):
            self.assertEqual(self.p.add_torrent(MAGNET), 'T1')
        self.assertEqual(lst.call_count, 2)
        self.assertEqual(self.clock.sleeps, [1])

    def test_errored_transfer_is_deleted_then_raises(self):
        seq = [[{'id': 'T1', 'status': 'error', 'message': 'no seeds'}]]
        with mock.patch.object(self.p, '_list_transfers_raw', side_effect=seq), \
                mock.patch.object(self.p, 'remove_torrent', return_value=True) as rm:
            with self.assertRaises(TorrentAdditionError) as ctx:
                self.p.add_torrent(MAGNET)
        rm.assert_called_once()
        self.assertEqual(rm.call_args.args[0], 'T1')
        self.assertIn('no seeds', str(ctx.exception))

    def test_cleanup_failure_still_raises_the_add_error(self):
        seq = [[{'id': 'T1', 'status': 'timeout'}]]
        with mock.patch.object(self.p, '_list_transfers_raw', side_effect=seq), \
                mock.patch.object(self.p, 'remove_torrent', side_effect=RuntimeError('down')):
            with self.assertRaises(TorrentAdditionError) as ctx:
                self.p.add_torrent(MAGNET)
        self.assertIn('timeout', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
