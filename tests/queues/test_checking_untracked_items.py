"""Symlinked/Local Checking rows with no torrent ID are settled, not skipped forever.

Checking only ever looked at rows grouped by torrent ID, so a row without one sat
in Checking for good. Its episode's other row then waited behind it in Scraping
("already in-flight"), and a full Scraping queue paused Wanted: nothing moved.
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

import database  # noqa: F401  (app import order; queue_manager first is circular)
from queues import checking_queue as cq
from queues.checking_queue import CheckingQueue

NOW = 1_000_000.0


def _queue(items, times=None):
    q = object.__new__(CheckingQueue)
    q.items = [dict(i) for i in items]
    q.checking_queue_times = dict(times or {})
    return q


def _row(item_id, **kw):
    row = {'id': item_id, 'type': 'episode', 'state': 'Checking', 'filled_by_torrent_id': None,
           'filled_by_file': f'ep{item_id}.mkv', 'ghostlisted': 0, 'last_updated': None}
    row.update(kw)
    return row


class UntrackedItemsTest(unittest.TestCase):
    def setUp(self):
        self.qm = mock.MagicMock()
        for target, value in (('get_media_item_by_id', None), ('get_setting', False)):
            p = mock.patch.object(cq, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def _run(self, q, items, found=False):
        with mock.patch.object(cq, 'check_local_file_for_item', return_value=found) as check:
            q._process_untracked_items(items, self.qm, NOW)
        return check

    def test_found_locally_is_collected(self):
        item = _row(1)
        q = _queue([item], {1: NOW})
        with mock.patch.object(cq, 'get_media_item_by_id',
                               return_value=dict(item, state='Collected', location_on_disk='/m/tv/S/ep1.mkv')):
            self._run(q, [item], found=True)
        self.qm.move_to_collected.assert_called_once()
        self.assertEqual(self.qm.move_to_collected.call_args.args[1], 'Checking')
        self.qm.move_to_wanted.assert_not_called()

    def test_not_found_waits_then_goes_to_wanted(self):
        item = _row(1)
        q = _queue([item], {1: NOW - 60})
        self._run(q, [item])
        self.qm.move_to_wanted.assert_not_called()

        q._untracked_checked_at = {}
        q.checking_queue_times[1] = NOW - CheckingQueue.UNTRACKED_GIVE_UP_SECONDS - 1
        self._run(q, [item])
        self.qm.move_to_wanted.assert_called_once_with(item, 'Checking')

    def test_old_last_updated_counts_after_restart(self):
        # The in-memory clock restarts with the app; the row's last write does not.
        stale = (datetime.fromtimestamp(NOW) - timedelta(hours=2)).strftime('%Y-%m-%d %H:%M:%S.%f')
        item = _row(1, last_updated=stale)
        q = _queue([item], {1: NOW})
        self._run(q, [item])
        self.qm.move_to_wanted.assert_called_once()

    def test_no_file_name_skips_lookup(self):
        item = _row(1, filled_by_file=None)
        q = _queue([item], {1: NOW})
        check = self._run(q, [item])
        check.assert_not_called()

    def test_ghostlisted_is_blacklisted_not_wanted(self):
        item = _row(1, ghostlisted=1)
        q = _queue([item], {1: NOW - 2 * CheckingQueue.UNTRACKED_GIVE_UP_SECONDS})
        with mock.patch('database.database_writing.update_media_item_state') as set_state:
            self._run(q, [item])
        set_state.assert_called_once_with(1, 'Blacklisted')
        self.qm.move_to_wanted.assert_not_called()
        self.assertEqual(q.items, [])

    def test_rate_limited_per_pass_and_per_row(self):
        items = [_row(i) for i in range(1, 61)]
        q = _queue(items, {i: NOW for i in range(1, 61)})
        check = self._run(q, items)
        self.assertEqual(check.call_count, CheckingQueue.UNTRACKED_CHECKS_PER_PASS)
        # Next pass checks rows not looked at yet, not the same ones again.
        first = {c.args[0]['id'] for c in check.call_args_list}
        check = self._run(q, items)
        second = {c.args[0]['id'] for c in check.call_args_list}
        self.assertFalse(first & second)

    def test_process_routes_untracked_rows_only_in_symlink_mode(self):
        item = _row(1)
        for mode, expected in (('Symlinked/Local', 1), ('Plex', 0)):
            q = _queue([item], {1: NOW})
            q.uncached_torrents = {}
            with mock.patch.object(cq, 'get_setting', side_effect=lambda s, k, d=None: mode
                                   if k == 'file_collection_management' else d), \
                    mock.patch.object(cq, 'AddingQueue'), mock.patch.object(cq, 'PhalanxDBClassManager'), \
                    mock.patch.object(CheckingQueue, '_process_untracked_items') as settle:
                q.process(self.qm, mock.MagicMock())
            self.assertEqual(settle.call_count, expected, mode)


if __name__ == '__main__':
    unittest.main()
