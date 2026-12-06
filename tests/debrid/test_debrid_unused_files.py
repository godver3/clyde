#!/usr/bin/env python3
"""Flagged debrid files that no live item plays are cleared, not repaired.

A Real-Debrid takedown ("infringing_file") inside a 1,100-file Pokémon pack
flagged 90 S22/S23 files whose episodes play from other packs. The repair
gave up as "ambiguous" every cycle, and its SxxEyy fallback could blame a
row that carries the same number under a chosen episode order but plays a
different file.
"""

import importlib.util
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
HASH = '80ef7334c8e201e2b3651828f478fbb990607fb2'
OTHER = '1111111111111111111111111111111111111111'
JOB = 'rd-I2SGOFK756SSQ'
PACK = 'Pokemon'


def _load():
    spec = importlib.util.spec_from_file_location(
        'debrid_repair_engine_unused_under_test',
        PROJECT_ROOT / 'usenet' / 'debrid_repair_engine.py',
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


eng = _load()


def _row(item_id, season, episode, file_name, magnet_hash=HASH, state='Collected', source=None):
    return (item_id, state, season, episode, f'magnet:?xt=urn:btih:{magnet_hash}&dn=x', file_name,
            file_name, source if source is not None else f'/mnt/__all__/{PACK}/{file_name}')


class _DB:
    def __init__(self, rows):
        fd, self.path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        conn = sqlite3.connect(self.path)
        conn.execute("CREATE TABLE media_items (id INTEGER PRIMARY KEY, state TEXT, season_number INT, "
                     "episode_number INT, filled_by_magnet TEXT, filled_by_file TEXT, original_filename TEXT, "
                     "original_path_for_symlink TEXT, filled_by_torrent_id TEXT)")
        conn.executemany("INSERT INTO media_items VALUES (?,?,?,?,?,?,?,?,?)",
                         [tuple(r) + (None,) * (9 - len(r)) for r in rows])
        conn.commit()
        conn.close()

    def connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn


def _broken(*names, cli_id=None):
    return [{'file_name': n, 'reason': 'hoster_unavailable', 'cli_debrid_id': cli_id} for n in names]


S22E01 = 'Pokemon.S22E01.Lillier.and.the.Staff.DUBBED.1080p.WEBRip.AAC.2.0.x264-SRS.mkv'
S22E02 = 'Pokemon.S22E02.A.Haunted.House.for.Everyone.DUBBED.1080p.WEBRip.AAC.2.0.x264-SRS.mkv'
S05E01 = 'Pokemon.S05E01.Johto.1080p.mkv'


class TestSplitUnused(unittest.TestCase):
    def split(self, rows, broken):
        db = _DB(rows)
        self.addCleanup(os.remove, db.path)
        conn = db.connect()
        self.addCleanup(conn.close)
        return eng.split_unused_broken_files(conn, HASH, broken)

    def test_takedown_files_nobody_plays_are_unused(self):
        unused, rest = self.split([_row(1, 5, 1, S05E01)], _broken(S22E01, S22E02))
        self.assertEqual([b['file_name'] for b in unused], [S22E01, S22E02])
        self.assertEqual(rest, [])

    def test_chosen_order_row_with_same_number_but_other_file_is_not_blamed(self):
        # Library S22E01 (chosen order) plays a file from this pack named differently.
        unused, rest = self.split([_row(1, 22, 1, 'Pokemon.S21E40.Some.Other.mkv')], _broken(S22E01))
        self.assertEqual(len(unused), 1)
        self.assertEqual(rest, [])

    def test_file_a_row_of_this_torrent_plays_is_kept_for_repair(self):
        unused, rest = self.split([_row(1, 5, 1, S05E01)], _broken(S05E01.upper(), S22E01))
        self.assertEqual([b['file_name'] for b in rest], [S05E01.upper()])
        self.assertEqual([b['file_name'] for b in unused], [S22E01])

    def test_where_the_library_symlink_points_counts_as_played(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        link = os.path.join(tmp, 'Pokemon - S22E01.mkv')
        os.symlink(f'/mnt/__all__/{PACK}/{S22E01}', link)
        db = _DB([_row(1, 22, 1, 'drifted.mkv', source='/mnt/__all__/x/drifted.mkv')])
        self.addCleanup(os.remove, db.path)
        conn = db.connect()
        self.addCleanup(conn.close)
        conn.execute("ALTER TABLE media_items ADD COLUMN location_on_disk TEXT")
        conn.execute("UPDATE media_items SET location_on_disk = ?", (link,))
        unused, rest = eng.split_unused_broken_files(conn, HASH, _broken(S22E01))
        self.assertEqual((unused, len(rest)), ([], 1))

    def test_real_symlink_source_counts_even_when_recorded_file_is_wrong(self):
        rows = [_row(1, 3, 10, 'S03E09 wrong name.mkv', source=f'/mnt/__all__/{PACK}/{S22E01}')]
        unused, rest = self.split(rows, _broken(S22E01))
        self.assertEqual((unused, len(rest)), ([], 1))

    def test_same_name_played_from_another_torrent_is_that_torrents_copy(self):
        rows = [_row(1, 5, 1, S05E01), _row(2, 22, 1, S22E01, magnet_hash=OTHER)]
        unused, rest = self.split(rows, _broken(S22E01))
        self.assertEqual((len(unused), rest), (1, []))

    def test_same_name_played_from_another_source_does_not_block(self):
        # Live box: S22E01 plays from an NZB whose recorded name matches this pack's file.
        rows = [_row(1, 5, 1, S05E01),
                (2, 'Collected', 22, 1, 'https://indexer/getnzb/abc', S22E01, S22E01, '/mnt/__all__/nzb/other.mkv')]
        unused, rest = self.split(rows, _broken(S22E01))
        self.assertEqual((len(unused), rest), (1, []))

    def test_nzb_row_still_carrying_the_pack_file_name_does_not_block(self):
        # Live box: Supernatural S01E07 was replaced by an NZB; its row keeps the pack
        # file's name in original_filename but has no magnet (NZB rows never do).
        rows = [_row(1, 5, 1, S05E01),
                (2, 'Collected', 22, 1, None, 'other.mkv', S22E01, '/mnt/__all__/nzb/other.mkv', 'nzb:job')]
        unused, rest = self.split(rows, _broken(S22E01))
        self.assertEqual((len(unused), rest), (1, []))

    def test_row_without_magnet_playing_the_name_is_kept(self):
        rows = [_row(1, 5, 1, S05E01), (2, 'Collected', 22, 1, '', S22E01, S22E01, None)]
        unused, rest = self.split(rows, _broken(S22E01))
        self.assertEqual((unused, len(rest)), ([], 1))

    def test_registered_live_item_is_kept(self):
        unused, rest = self.split([_row(7, 5, 1, S05E01)], _broken(S22E01, cli_id=7))
        self.assertEqual((unused, len(rest)), ([], 1))

    def test_unclear_cases_keep_old_behaviour(self):
        # A live row without any recorded file: can't tell what it plays.
        rows = [(1, 'Collected', 5, 1, f'magnet:?xt=urn:btih:{HASH}', None, None, None)]
        self.assertEqual(self.split(rows, _broken(S22E01))[0], [])
        # No live row on the torrent: orphan handling stays with the old path.
        self.assertEqual(self.split([_row(1, 5, 1, S05E01, state='Wanted')], _broken(S22E01))[0], [])


class TestReplaceEntryClearsUnused(unittest.TestCase):
    def setUp(self):
        self.acks, self.activity, self.selected = [], [], []
        self._saved = []
        self._patch_mod('usenet.repair_engine', 'acknowledge_stale_target',
                        lambda t: self.acks.append(t) or True)
        self._patch_eng('rows_waiting_on', lambda *a, **k: [])
        self._patch_eng('added_by_clyde', lambda *a, **k: True)
        self._patch_mod('database.nzb_repair_activity', 'log_repair_activity',
                        lambda **k: self.activity.append(k))
        self._patch_eng('select_broken_db_items',
                        lambda rows, broken, *a, **k: self.selected.append(list(broken)) or ([], 'unresolved'))
        self._patch_eng('_find_db_items_by_entry_name', lambda *a, **k: [{'id': 1, 'state': 'Collected'}])
        self.addCleanup(eng._unused_reported.clear)

    def use_db(self, rows):
        db = _DB(rows)
        self.addCleanup(os.remove, db.path)
        self._patch_mod('database.core', 'get_db_connection', db.connect)

    def _patch_eng(self, name, value):
        original = getattr(eng, name)
        setattr(eng, name, value)
        self.addCleanup(setattr, eng, name, original)

    def _patch_mod(self, modname, attr, value):
        created = modname not in sys.modules
        if created:
            sys.modules[modname] = types.ModuleType(modname)
        module = sys.modules[modname]
        had = hasattr(module, attr)
        old = getattr(module, attr, None)
        setattr(module, attr, value)

        def restore():
            if created:
                sys.modules.pop(modname, None)
            elif had:
                setattr(module, attr, old)
            else:
                delattr(module, attr)
        self.addCleanup(restore)

    def test_all_unused_files_are_hidden_by_job_id_and_logged_once(self):
        self.use_db([_row(1, 5, 1, S05E01)])
        broken = _broken(S22E01, S22E02)

        first = eng.replace_entry(PACK, HASH, broken_files=broken, job_id=JOB)
        eng.replace_entry(PACK, HASH, broken_files=broken, job_id=JOB)

        self.assertEqual(first['outcome'], 'unused_file')
        self.assertEqual((first['unused'], first['cleared']), (2, 2))
        self.assertEqual(self.selected, [])  # never reached the SxxEyy matcher
        # The engine looks jobs up by id: the torrent hash would be a silent no-op.
        self.assertEqual({a['info_hash'] for a in self.acks}, {JOB})
        self.assertEqual({a['cli_debrid_id'] for a in self.acks}, {1})
        self.assertEqual(len(self.acks), 4)
        self.assertEqual([a['outcome'] for a in self.activity], ['unused_file'])

    def test_only_the_files_someone_plays_go_on_to_repair(self):
        self.use_db([_row(1, 5, 1, S05E01)])
        eng.replace_entry(PACK, HASH, broken_files=_broken(S05E01, S22E01), job_id=JOB)
        self.assertEqual([a['file_name'] for a in self.acks], [S22E01])
        self.assertEqual([[b['file_name'] for b in s] for s in self.selected], [[S05E01]])

    def test_check_failure_falls_back_to_old_path(self):
        def boom():
            raise RuntimeError('db locked')
        self._patch_mod('database.core', 'get_db_connection', boom)
        eng.replace_entry(PACK, HASH, broken_files=_broken(S22E01), job_id=JOB)
        self.assertEqual(self.acks, [])
        self.assertEqual(len(self.selected), 1)


if __name__ == '__main__':
    unittest.main()
