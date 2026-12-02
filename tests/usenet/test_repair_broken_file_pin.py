#!/usr/bin/env python3
"""Per-file broken reports are pinned to the row that plays the file.

The health check reports one entry per broken file. When several live rows
share the job (a season pack, or two rows for one episode) the sweep used to
give up as "ambiguous" on every cycle, and when one row was left it repaired
that row even if the broken file was another, already-replaced episode.
"""

import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests.usenet.test_repair_readcheck import re_mod  # noqa: E402  (shared stubbed loader)

JOB = 'd5c8faa6-75bb-4282-abd4-b0b72229e9b2'


class _DB:
    def __init__(self, rows):
        fd, self.path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        conn = sqlite3.connect(self.path)
        conn.execute("CREATE TABLE media_items (id INTEGER PRIMARY KEY, title TEXT, season_number INT, "
                     "episode_number INT, state TEXT, version TEXT, filled_by_torrent_id TEXT, "
                     "filled_by_file TEXT)")
        conn.executemany("INSERT INTO media_items VALUES (?,?,?,?,?,?,?,?)", rows)
        conn.commit()
        conn.close()

    def connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn


def _pack_rows(episodes, job=JOB, state='Collected'):
    return [(7000 + e, 'Game of Thrones', 3, e, state, '1080p', f'nzb:{job}',
             f'Game.of.Thrones.S03E{e:02d}.1080p.AMZN.WEB-DL-playWEB (1).mkv') for e in episodes]


def _entry(file_name, cli_id=None, job=JOB):
    return {'entry_name': 'Game of Thrones (2011) S03 1080p AMZN WEB-DL', 'file_name': file_name,
            'info_hash': job, 'cli_debrid_id': cli_id, 'failure_reason': 'media_header_invalid',
            'via': 'check', 'hash_is_authoritative': True}


class _Base(unittest.TestCase):
    def use_db(self, rows):
        db = _DB(rows)
        self.addCleanup(os.remove, db.path)
        self.patch('get_db_connection', db.connect)

    def patch(self, name, value):
        original = getattr(re_mod, name)
        setattr(re_mod, name, value)
        self.addCleanup(setattr, re_mod, name, original)


class TestResolveBrokenFile(_Base):
    def test_pack_file_no_row_plays_is_unused(self):
        self.use_db(_pack_rows([1, 2, 3, 10]))
        kind, rows = re_mod._resolve_broken_file(
            _entry('Game.of.Thrones.S03E07.1080p.AMZN.WEB-DL-playWEB (1).mkv'), JOB)
        self.assertEqual(kind, 'unused')
        self.assertEqual(len(rows), 4)

    def test_pack_file_a_row_plays_pins_that_row(self):
        self.use_db(_pack_rows([1, 2, 3]))
        kind, row = re_mod._resolve_broken_file(
            _entry('game.of.thrones.S03E02.1080p.AMZN.WEB-DL-playWEB (1).mkv'), JOB)
        self.assertEqual((kind, row['id']), ('item', 7002))

    def test_lone_remaining_row_is_not_blamed_for_another_episode(self):
        # Old path: _find_db_item_by_info_hash returned E10 and repaired it.
        self.use_db(_pack_rows([10]))
        kind, _ = re_mod._resolve_broken_file(
            _entry('Game.of.Thrones.S03E07.1080p.AMZN.WEB-DL-playWEB (1).mkv'), JOB)
        self.assertEqual(kind, 'unused')

    def test_duplicate_rows_for_one_episode_pin_by_file_and_id(self):
        self.use_db([
            (32409, 'CSI', 3, 18, 'Collected', '720 and below', f'nzb:{JOB}', 'mse-csi-s03e18dvd.avi'),
            (39430, 'CSI', 3, 18, 'Collected', '720 and below', f'nzb:{JOB}', 'CSI.S03E18.info.avi'),
        ])
        kind, row = re_mod._resolve_broken_file(_entry('CSI.S03E18.info.avi', cli_id=39430), JOB)
        self.assertEqual((kind, row['id']), ('item', 39430))

    def test_row_without_recorded_file_keeps_old_behaviour(self):
        rows = _pack_rows([1, 2])
        rows[1] = rows[1][:7] + (None,)
        self.use_db(rows)
        self.assertIsNone(re_mod._resolve_broken_file(_entry('Game.of.Thrones.S03E07.mkv'), JOB))

    def test_two_rows_on_the_same_file_keep_old_behaviour(self):
        rows = _pack_rows([1, 1])
        rows[1] = (7999,) + rows[1][1:]
        self.use_db(rows)
        self.assertIsNone(re_mod._resolve_broken_file(_entry(rows[0][7]), JOB))

    def test_no_file_name_or_no_live_rows_keeps_old_behaviour(self):
        self.use_db(_pack_rows([1], state='Wanted'))
        self.assertIsNone(re_mod._resolve_broken_file(_entry(''), JOB))
        self.assertIsNone(re_mod._resolve_broken_file(_entry('x.mkv'), JOB))


class TestSweepUsesPinnedFile(_Base):
    def setUp(self):
        self.activity, self.acks, self.scrapes = [], [], []
        self.patch('PLAYBACK_REPAIR_REASONS', {'usenet_segment_missing'})  # media_header_invalid isn't one
        self.patch('has_active_exact_repair', lambda *a: False)
        self.patch('has_ended_exact_repair', lambda *a: False)
        self.patch('_blacklist_broken_nzb', lambda *a, **k: None)
        self.patch('begin_playback_repair', lambda *a, **k: None)
        self.patch('log_repair_activity', lambda **kw: self.activity.append(kw))
        self.patch('acknowledge_stale_target', lambda t: self.acks.append(t) or True)
        self.patch('_scrape_for_replacement', lambda *a, **k: self.scrapes.append(a) or [])
        self.addCleanup(re_mod._unused_reported.clear)

    def test_unused_pack_file_is_hidden_and_logged_once(self):
        self.use_db(_pack_rows([1, 2, 10]))
        broken = [_entry('Game.of.Thrones.S03E07.1080p.AMZN.WEB-DL-playWEB (1).mkv')]
        self.patch('fetch_broken_items', lambda *a, **k: list(broken))

        first = re_mod._run_repair_inner(triggered_by='auto_detected')
        re_mod._run_repair_inner(triggered_by='auto_detected')

        self.assertEqual(first.get('unused_files'), 1)
        self.assertEqual(first.get('errors'), 0)
        self.assertEqual([a['outcome'] for a in self.activity], ['unused_file'])
        self.assertEqual(len(self.acks), 2)
        ack = self.acks[0]
        self.assertEqual(ack['file_name'], broken[0]['file_name'])
        self.assertEqual(ack['info_hash'], JOB)
        self.assertIn(ack['cli_debrid_id'], (7001, 7002, 7010))
        self.assertEqual(self.scrapes, [])

    def test_pinned_duplicate_row_is_repaired_not_ambiguous(self):
        self.use_db([
            (32409, 'CSI', 3, 18, 'Collected', '720 and below', f'nzb:{JOB}', 'mse-csi-s03e18dvd.avi'),
            (39430, 'CSI', 3, 18, 'Collected', '720 and below', f'nzb:{JOB}', 'CSI.S03E18.info.avi'),
        ])
        self.patch('fetch_broken_items', lambda *a, **k: [_entry('CSI.S03E18.info.avi', cli_id=39430)])
        pinned = []
        original = re_mod._find_db_item_by_info_hash
        self.patch('_find_db_item_by_info_hash', lambda h: pinned.append(h) or original(h))

        # Stop at the attempt-limit step: it logs the rows the repair would act on.
        self.patch('get_repair_state', lambda key: {'attempts': 5, 'give_up': True})

        re_mod._run_repair_inner(triggered_by='auto_detected')

        self.assertEqual(pinned, [])  # job-level lookup no longer needed
        self.assertEqual(self.acks, [])
        self.assertEqual([(a['outcome'], a.get('item_id')) for a in self.activity],
                         [('skipped_max_attempts', 39430)])


class TestRecordedNameDrift(_Base):
    """filled_by_file can differ from the file the row really plays (live
    12-02: 28 of 11207 rows, e.g. '- 01.mkv' recorded, symlink to '- 02.mkv').
    Such a file must never be judged unused and hidden."""

    def use_rows(self, rows):
        fd, path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.addCleanup(os.remove, path)
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE media_items (id INTEGER PRIMARY KEY, state TEXT, filled_by_torrent_id TEXT, "
                     "filled_by_file TEXT, original_path_for_symlink TEXT, original_filename TEXT, "
                     "location_on_disk TEXT)")
        conn.executemany("INSERT INTO media_items VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()
        conn.close()

        def connect():
            c = sqlite3.connect(path)
            c.row_factory = sqlite3.Row
            return c
        self.patch('get_db_connection', connect)

    def test_symlink_target_counts_as_played(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        played = 'Percy.Jackson.S03E02.1080p.WEB.H264-CAKES - 02.mkv'
        link = os.path.join(tmp, 'Percy Jackson - S03E02.mkv')
        os.symlink(f'/mnt/__all__/Percy.Jackson.S03E02/{played}', link)
        self.use_rows([(33024, 'Collected', f'nzb:{JOB}', 'Percy.Jackson.S03E02.1080p.WEB.H264-CAKES - 01.mkv',
                        '/mnt/__all__/x/Percy.Jackson.S03E02.1080p.WEB.H264-CAKES - 01.mkv', None, link)])
        kind, row = re_mod._resolve_broken_file(_entry(played), JOB)
        self.assertEqual((kind, row['id']), ('item', 33024))

    def test_original_filename_and_direct_mount_path_count(self):
        self.use_rows([
            (1, 'Collected', f'nzb:{JOB}', 'obfuscated123.mkv', None, 'Real.Name.S01E01.mkv', None),
            (2, 'Collected', f'nzb:{JOB}', 'other.mkv', None, None, '/mnt/__all__/job/Direct.S01E02.mkv'),
        ])
        self.assertEqual(re_mod._resolve_broken_file(_entry('Real.Name.S01E01.mkv'), JOB)[1]['id'], 1)
        self.assertEqual(re_mod._resolve_broken_file(_entry('Direct.S01E02.mkv'), JOB)[1]['id'], 2)
        self.assertEqual(re_mod._resolve_broken_file(_entry('Nobody.S01E03.mkv'), JOB)[0], 'unused')


if __name__ == '__main__':
    unittest.main()
