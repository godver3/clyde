"""A failed upgrade whose snapshot can't be restored must still leave Checking.

handle_missing_torrent used to only log when restore_item_state failed: the row
stayed 'Checking', reloaded every 30 s and re-sent the failed-upgrade
notification each time. It now falls back to Wanted like the stalled path.
"""
import unittest
from unittest import mock

import database  # noqa: F401  (app import order)
from queues import checking_queue
from queues.checking_queue import CheckingQueue

TID = 'RD123'


def _queue(item):
    q = CheckingQueue.__new__(CheckingQueue)
    q.items = [item]
    q.unknown_strikes = {}
    q.progress_checks = {}
    q.checking_queue_times = {}
    q.remove_item = lambda it: q.items.remove(it)
    return q


def _item(**kw):
    base = {'id': 1, 'title': 'Show', 'state': 'Checking', 'filled_by_torrent_id': TID,
            'filled_by_magnet': '', 'upgrading': True, 'filled_by_title': 'Rel'}
    base.update(kw)
    return base


class MissingTorrentUpgradeFallbackTests(unittest.TestCase):
    def _run(self, item, restored):
        q = _queue(item)
        qm = mock.Mock()
        qm.generate_identifier.return_value = 'Show'
        up = mock.Mock()
        up.restore_item_state.return_value = restored
        with mock.patch.object(checking_queue, 'UpgradingQueue', return_value=up), \
                mock.patch.object(checking_queue, 'send_upgrade_failed_notification'):
            q.handle_missing_torrent(TID, qm)
        return q, qm

    def test_restore_failure_moves_item_to_wanted_and_out_of_queue(self):
        item = _item()
        q, qm = self._run(item, restored=False)
        qm.move_to_wanted.assert_called_once_with(item, 'Checking')
        self.assertEqual(q.items, [])

    def test_restore_success_does_not_use_fallback(self):
        q, qm = self._run(_item(), restored=True)
        qm.move_to_wanted.assert_not_called()
        self.assertEqual(q.items, [])

    def test_blacklisted_item_is_not_moved_to_wanted_but_leaves_queue(self):
        q, qm = self._run(_item(state='Blacklisted'), restored=False)
        qm.move_to_wanted.assert_not_called()
        self.assertEqual(q.items, [])


if __name__ == '__main__':
    unittest.main()
