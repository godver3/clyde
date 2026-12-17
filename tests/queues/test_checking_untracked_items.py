"""Symlinked/Local Checking rows with no torrent ID are settled, not skipped forever.

Checking only ever looked at rows grouped by torrent ID, so a row without one sat
in Checking for good. Its episode's other row then waited behind it in Scraping
("already in-flight"), and a full Scraping queue paused Wanted: nothing moved.
"""
import sqlite3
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
           'filled_by_file': f'ep{item_id}.mkv', 'ghostlisted': 0, 'last_updated': None,
           'imdb_id': 'tt1', 'season_number': 1, 'episode_number': 2, 'version': '2160p'}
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
        rows = {i['id']: i for i in items}
        with mock.patch.object(cq, 'check_local_file_for_item', return_value=found) as check, \
                mock.patch.object(cq, 'get_media_item_by_id', side_effect=lambda i: dict(rows[i])):
            q._process_untracked_items(items, self.qm, NOW)
        return check

    def test_found_locally_is_collected(self):
        item = _row(1)
        q = _queue([item], {1: NOW})
        reads = [dict(item), dict(item, state='Collected', location_on_disk='/m/tv/S/ep1.mkv')]
        with mock.patch.object(cq, 'check_local_file_for_item', return_value=True), \
                mock.patch.object(cq, 'get_media_item_by_id', side_effect=lambda i: reads.pop(0)):
            q._process_untracked_items([item], self.qm, NOW)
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

    def test_process_passes_mode(self):
        item = _row(1)
        for mode, expected in (('Symlinked/Local', True), ('Plex', False)):
            q = _queue([item], {1: NOW})
            q.uncached_torrents = {}
            with mock.patch.object(cq, 'get_setting', side_effect=lambda s, k, d=None: mode
                                   if k == 'file_collection_management' else d), \
                    mock.patch.object(cq, 'AddingQueue'), mock.patch.object(cq, 'PhalanxDBClassManager'), \
                    mock.patch.object(CheckingQueue, '_process_untracked_items') as settle:
                q.process(self.qm, mock.MagicMock())
            settle.assert_called_once()
            self.assertIs(settle.call_args.kwargs['symlink_mode'], expected, mode)

    def test_other_modes_leave_rows_with_a_file_alone(self):
        item = _row(1)  # names a file
        q = _queue([item], {1: NOW - 2 * CheckingQueue.UNTRACKED_GIVE_UP_SECONDS})
        with mock.patch.object(cq, 'check_local_file_for_item') as check, \
                mock.patch.object(cq, 'get_media_item_by_id', side_effect=lambda i: dict(item)):
            q._process_untracked_items([item], self.qm, NOW, symlink_mode=False)
        check.assert_not_called()
        self.qm.move_to_wanted.assert_not_called()
        self.qm.move_to_collected.assert_not_called()

    def test_other_modes_send_empty_row_without_twin_to_wanted(self):
        item = _row(1, filled_by_file=None, imdb_id=None)  # no IDs -> no twin lookup
        q = _queue([item], {1: NOW - 2 * CheckingQueue.UNTRACKED_GIVE_UP_SECONDS})
        with mock.patch.object(cq, 'check_local_file_for_item') as check, \
                mock.patch.object(cq, 'get_media_item_by_id', side_effect=lambda i: dict(item)):
            q._process_untracked_items([item], self.qm, NOW, symlink_mode=False)
        check.assert_not_called()
        self.qm.move_to_wanted.assert_called_once_with(item, 'Checking')


class _Conn:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, *a):
        return self._conn.execute(*a)

    def close(self):
        pass


def _db(rows):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE media_items (id INTEGER PRIMARY KEY, imdb_id TEXT, tmdb_id TEXT, type TEXT, "
                 "season_number INTEGER, episode_number INTEGER, version TEXT, state TEXT, "
                 "filled_by_torrent_id TEXT, filled_by_file TEXT)")
    conn.executemany("INSERT INTO media_items VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    return conn


class EmptyTwinTest(unittest.TestCase):
    """The real case: 2160p rows left in Checking since Feb with nothing in them,
    each with a 2160p twin in Scraping/Wanted. Deleting the empty one loses nothing."""

    EMPTY = _row(10, filled_by_file=None)

    def setUp(self):
        self.qm = mock.MagicMock()
        for target, value in (('get_media_item_by_id', None), ('get_setting', False),
                              ('check_local_file_for_item', False)):
            p = mock.patch.object(cq, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def _run(self, rows, item=EMPTY, times=None, symlink_mode=True):
        q = _queue([item], times or {item['id']: NOW})
        conn = _db(rows)
        with mock.patch.object(cq, 'get_db_connection', return_value=_Conn(conn)), \
                mock.patch.object(cq, 'get_media_item_by_id', side_effect=lambda i: dict(item)), \
                mock.patch('database.database_writing.remove_from_media_items', return_value=True) as rm:
            q._process_untracked_items([item], self.qm, NOW, symlink_mode=symlink_mode)
        return q, rm

    def test_empty_row_with_live_twin_is_deleted(self):
        for twin_state in ('Scraping', 'Wanted', 'Collected', 'Adding'):
            q, rm = self._run([(11, 'tt1', None, 'episode', 1, 2, '2160p*', twin_state, None, None)])
            rm.assert_called_once_with(10)
            self.assertEqual(q.items, [], twin_state)
            self.qm.move_to_wanted.assert_not_called()

    def test_no_twin_other_episode_or_version_is_kept(self):
        q, rm = self._run([(11, 'tt1', None, 'episode', 1, 3, '2160p', 'Scraping', None, None),
                           (12, 'tt1', None, 'episode', 1, 2, '1080p', 'Collected', None, 'f.mkv')],
                          times={10: NOW - 2 * CheckingQueue.UNTRACKED_GIVE_UP_SECONDS})
        rm.assert_not_called()
        self.qm.move_to_wanted.assert_called_once()

    def test_twin_that_is_itself_empty_checking_does_not_count(self):
        # Two empty placeholders must not delete each other.
        q, rm = self._run([(11, 'tt1', None, 'episode', 1, 2, '2160p', 'Checking', None, None)])
        rm.assert_not_called()

    def test_row_holding_anything_is_never_deleted(self):
        rows = [(11, 'tt1', None, 'episode', 1, 2, '2160p', 'Scraping', None, None)]
        for col, value in (('filled_by_file', 'x.mkv'), ('location_on_disk', '/m/x.mkv'),
                           ('collected_at', '2026-01-01'), ('replaced_files', '["old.mkv"]'),
                           ('upgrading_from', 'old.mkv')):
            _, rm = self._run(rows, item=_row(10, **dict({'filled_by_file': None}, **{col: value})))
            rm.assert_not_called()

    def test_empty_twin_deleted_in_plex_mode_too(self):
        _, rm = self._run([(11, 'tt1', None, 'episode', 1, 2, '2160p', 'Scraping', None, None)],
                          symlink_mode=False)
        rm.assert_called_once_with(10)

    def test_row_changed_since_load_is_left_alone(self):
        # Rescraped, picked up by Adding, or deleted since the queue loaded it.
        rows = [(11, 'tt1', None, 'episode', 1, 2, '2160p', 'Scraping', None, None)]
        q = _queue([self.EMPTY], {10: NOW - 2 * CheckingQueue.UNTRACKED_GIVE_UP_SECONDS})
        for fresh in (dict(self.EMPTY, state='Wanted'), dict(self.EMPTY, filled_by_torrent_id='abc'), None):
            q._untracked_checked_at = {}
            with mock.patch.object(cq, 'get_db_connection', return_value=_Conn(_db(rows))), \
                    mock.patch.object(cq, 'get_media_item_by_id', return_value=fresh), \
                    mock.patch('database.database_writing.remove_from_media_items') as rm:
                q._process_untracked_items([self.EMPTY], self.qm, NOW)
            rm.assert_not_called()
            self.qm.move_to_wanted.assert_not_called()

    def test_movie_twin_matches_without_episode_numbers(self):
        movie = _row(10, filled_by_file=None, type='movie', season_number=None, episode_number=None)
        _, rm = self._run([(11, 'tt1', None, 'movie', None, None, '2160p', 'Wanted', None, None)], item=movie)
        rm.assert_called_once_with(10)


if __name__ == '__main__':
    unittest.main()
