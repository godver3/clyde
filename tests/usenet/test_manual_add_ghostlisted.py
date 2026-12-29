"""A hand-picked NZB for a title that was removed (ghostlisted) earlier.

The NZB went to the mount, but add_media_item refused the row, so nothing
tracked it and no symlink was made. The torrent route already passed
user_initiated=True; the usenet one did not.
"""

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import database  # noqa: F401  (import order: database before routes)
import database.core as core
import database.database_writing as dw
import database.not_wanted_magnets as nwm
from flask import Flask

import routes.scraper_routes.usenet_add as ua

NZB = '<?xml version="1.0"?><nzb><file><segments><segment>a@b</segment></segments></file></nzb>'
META = {'imdb_id': 'tt1', 'seasons': {1: {'episodes': {1: {'title': 'One'}, 2: {'title': 'Two'}}}}}


class ManualNzbForRemovedTitle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, 'media_items.db')

        def connect(*a, **kw):
            conn = sqlite3.connect(self.path)
            conn.row_factory = sqlite3.Row
            return conn

        self.connect = connect
        from database.schema_management import create_tables, migrate_schema
        client = mock.Mock(is_enabled=mock.Mock(return_value=True),
                           add_nzb_content=mock.Mock(return_value='JOB'), last_missing_segments=None)
        client.check_entry_health.return_value = 'ok'
        patches = [
            mock.patch.object(core, 'get_db_connection', connect),
            mock.patch('database.schema_management.get_db_connection', connect),
            mock.patch.object(dw, 'get_db_connection', connect),
            mock.patch('database.get_db_connection', connect),
            mock.patch('usenet.get_usenet_client', return_value=client),
            mock.patch('usenet.reset_usenet_client'),
            mock.patch('metadata.metadata.get_metadata', return_value=META),
            mock.patch('metadata.metadata.get_release_date', return_value='2026-11-05'),
            mock.patch.object(nwm, 'is_nzb_segment_not_wanted', return_value=False),
            mock.patch.object(dw, 'log_state_change'),
            mock.patch.object(ua, '_record_manual_grab'),
            mock.patch('queues.queue_manager.QueueManager'),
            mock.patch.object(ua, '_submit_single_episode_nzb', return_value=('JOB', NZB, False)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        create_tables()
        migrate_schema()

    def removed(self, **extra):
        row = {'imdb_id': 'tt1', 'tmdb_id': '1', 'title': 'Scene', 'type': 'movie', 'version': 'Default',
               'state': 'Blacklisted', 'ghostlisted': 1, 'blacklisted_date': '2026-12-20',
               'filled_by_torrent_id': 'nzb:OLD', 'upgrading': 1, 'upgrading_from': 'old.mkv',
               'upgrading_from_torrent_id': 'nzb:OLDER', 'upgrading_from_version': 'Default',
               'sleep_cycles': 3, 'selected_folder': 'Old folder', **extra}
        conn = self.connect()
        cur = conn.execute(f"INSERT INTO media_items ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                           list(row.values()))
        conn.commit()
        conn.close()
        return cur.lastrowid

    def rows(self):
        conn = self.connect()
        try:
            return [dict(r) for r in conn.execute('SELECT * FROM media_items ORDER BY id')]
        finally:
            conn.close()

    def add(self, media_type='movie', season=None, episode=None, version='Default', **kw):
        with Flask(__name__).app_context():
            ua._add_nzb_to_usenet(None, 'Scene', 2026, media_type, season, episode, version, '1',
                                  nzb_content=NZB, original_scraped_torrent_title='Scene.2026.2160p.WEB-NEW',
                                  selected_folder='New folder', **kw)

    def assert_revived(self, row, item_id):
        self.assertEqual(row['id'], item_id)
        self.assertEqual((row['state'], row['ghostlisted'], row['filled_by_torrent_id']), ('Adding', 0, 'nzb:JOB'))
        for field in ('blacklisted_date', 'upgrading_from', 'upgrading_from_torrent_id', 'upgrading_from_version'):
            self.assertIsNone(row[field], field)
        self.assertEqual((row['upgrading'], row['sleep_cycles']), (0, 0))

    def test_movie_comes_back_with_the_new_pick(self):
        item_id = self.removed()
        self.add()
        (row,) = self.rows()
        self.assert_revived(row, item_id)
        self.assertEqual(row['selected_folder'], 'New folder')

    def test_episode_comes_back(self):
        item_id = self.removed(type='episode', season_number=1, episode_number=2)
        self.add('tv', 1, 2)
        (row,) = self.rows()
        self.assert_revived(row, item_id)

    def test_season_pack_brings_back_the_removed_episode_and_adds_the_other(self):
        item_id = self.removed(type='episode', season_number=1, episode_number=2)
        self.add('tv', 1, None)
        rows = self.rows()
        self.assertEqual([r['episode_number'] for r in rows], [2, 1])
        self.assert_revived(rows[0], item_id)
        self.assertEqual(rows[1]['state'], 'Adding')

    def test_pack_of_single_episode_nzbs(self):
        item_id = self.removed(type='episode', season_number=1, episode_number=2)
        with Flask(__name__).app_context():
            ua._add_nzb_pack_to_usenet({2: 'http://x/2'}, {}, 'Scene', 2026, 'tv', 1, 'Default', '1',
                                       'Scene.S01.1080p')
        (row,) = self.rows()
        self.assert_revived(row, item_id)

    def test_other_version_gets_its_own_row(self):
        self.removed(version='1080p')
        self.add()
        old, new = self.rows()
        self.assertEqual((old['ghostlisted'], old['state']), (1, 'Blacklisted'))
        self.assertEqual((new['version'], new['state']), ('Default', 'Adding'))

    def test_automatic_adds_stay_blocked(self):
        self.removed()
        self.assertIsNone(dw.add_media_item({'imdb_id': 'tt1', 'tmdb_id': '1', 'type': 'movie',
                                             'title': 'Scene', 'version': 'Default', 'state': 'Wanted'}))
        self.assertEqual(self.rows()[0]['ghostlisted'], 1)


if __name__ == '__main__':
    unittest.main()
