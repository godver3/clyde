#!/usr/bin/env python3
"""A broken file inside a season pack must not take the whole torrent with it.

Replacing one flagged episode used to call db_items[0] and DELETE the torrent.
For a complete-series pack that reset an unrelated episode and broke every
sibling symlink.
"""

import importlib.util
import sqlite3
import sys
import types
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
HASH = '6643f623b8ef54d91bcc9a64a4c930cb9f46ab73'
PACK = 'The Office (2005-2013) Complete Series - Superfan Episodes'


def _load():
    spec = importlib.util.spec_from_file_location(
        'debrid_repair_engine_under_test',
        PROJECT_ROOT / 'usenet' / 'debrid_repair_engine.py',
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


eng = _load()


def _ep(item_id, season, episode, magnet=None, state='Collected'):
    return {
        'id': item_id,
        'title': 'The Office (US)',
        'type': 'episode',
        'state': state,
        'season_number': season,
        'episode_number': episode,
        'filled_by_magnet': magnet if magnet is not None else f'magnet:?xt=urn:btih:{HASH}',
        'filled_by_torrent_id': 'WW3GF6P2SY2U6',
        'debrid_folder_name': PACK,
        'location_on_disk': f'/symlinks/S{season:02d}E{episode:02d}.mkv',
    }


class TestSelectBrokenDbItems(unittest.TestCase):
    def test_cli_debrid_id_picks_the_flagged_episode_not_the_first_row(self):
        rows = [_ep(23794, 9, 23), _ep(23651, 4, 1), _ep(23600, 2, 1)]
        broken = [{'file_name': 'S04E01 Fun Run Part 1 (Extended Cut).mkv', 'cli_debrid_id': 23651}]
        items, status = eng.select_broken_db_items(rows, broken, HASH)
        self.assertEqual(status, 'ok')
        self.assertEqual([i['id'] for i in items], [23651])

    def test_filename_season_episode_matches_when_id_is_missing(self):
        rows = [_ep(23794, 9, 23), _ep(23651, 4, 1)]
        broken = [{'file_name': 'S04E01 Fun Run Part 1 (Extended Cut).mkv'}]
        items, status = eng.select_broken_db_items(rows, broken, HASH)
        self.assertEqual(status, 'ok')
        self.assertEqual([i['id'] for i in items], [23651])

    def test_pack_without_a_broken_file_is_unresolved(self):
        rows = [_ep(1, 1, 1), _ep(2, 1, 2)]
        items, status = eng.select_broken_db_items(rows, [], HASH)
        self.assertEqual(status, 'unresolved')
        self.assertEqual(items, [])

    def test_single_item_without_a_broken_file_is_that_item(self):
        rows = [_ep(9, 1, 1)]
        items, status = eng.select_broken_db_items(rows, None, HASH)
        self.assertEqual(status, 'ok')
        self.assertEqual([i['id'] for i in items], [9])

    def test_stale_cli_debrid_id_on_a_different_magnet_is_not_used(self):
        rows = [
            _ep(23794, 9, 23, magnet='magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'),
            _ep(23651, 4, 1),
        ]
        broken = [{'file_name': 'S04E01 Fun Run.mkv', 'cli_debrid_id': 23794}]
        items, status = eng.select_broken_db_items(rows, broken, HASH)
        self.assertEqual(status, 'ok')
        self.assertEqual([i['id'] for i in items], [23651])


class TestCountTorrentSiblings(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute(
            """CREATE TABLE media_items (
                id INTEGER PRIMARY KEY,
                state TEXT,
                filled_by_magnet TEXT,
                filled_by_torrent_id TEXT,
                debrid_folder_name TEXT
            )"""
        )

    def _add(self, item_id, state, magnet, torrent_id, folder=PACK):
        self.conn.execute(
            'INSERT INTO media_items VALUES (?, ?, ?, ?, ?)',
            (item_id, state, magnet, torrent_id, folder),
        )

    def test_other_episodes_on_the_same_hash_count(self):
        self._add(23651, 'Collected', f'magnet:?xt=urn:btih:{HASH}', 'RD1')
        self._add(23600, 'Collected', f'magnet:?xt=urn:btih:{HASH}', 'RD1')
        self._add(23794, 'Checking', f'magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', 'RD2')
        self.assertEqual(eng.count_torrent_siblings(self.conn, HASH, PACK, [23651]), 1)

    def test_nzb_replacement_with_a_stale_folder_name_does_not_count(self):
        self._add(23651, 'Collected', f'magnet:?xt=urn:btih:{HASH}', 'RD1')
        self._add(23600, 'Collected', '', 'nzb:dead-job', PACK)
        self.assertEqual(eng.count_torrent_siblings(self.conn, HASH, PACK, [23651]), 0)

    def test_empty_magnet_on_the_same_folder_still_counts(self):
        self._add(23651, 'Collected', f'magnet:?xt=urn:btih:{HASH}', 'RD1')
        self._add(23600, 'Collected', '', 'RD1', PACK)
        self.assertEqual(eng.count_torrent_siblings(self.conn, HASH, PACK, [23651]), 1)


class _EngineStubs(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.deleted = []
        self.logged = []
        self.rows = []
        self.siblings = 0
        self.waiting = []
        self.recent = set()
        self._orig = {}
        self.stub('_find_db_items_by_entry_name', lambda *a, **k: self.rows)
        self.stub('_delete_from_climount', lambda *a, **k: self.deleted.append(a) or True)
        self.stub('_torrent_sibling_count', lambda *a, **k: self.siblings)
        self.stub('_fetch_media_item', lambda item_id: None)
        self.stub('send_broken_to_wanted', lambda rows, **kw: self.sent.append((rows, kw)) or [r['id'] for r in rows])
        self.stub('rows_waiting_on', lambda *a, **k: list(self.waiting))
        self.stub('log_once', lambda **kw: self.logged.append(kw) or True)
        self.stub('logged_recently', lambda broken_id, outcome, hours=24: (outcome, hours) in self.recent)
        self.stub('added_by_clyde', lambda *a, **k: True)
        self._saved = []
        self._patch('database.nzb_repair_activity', 'log_repair_activity', lambda **k: self.logged.append(k))
        self._patch('usenet.repair_engine', '_junk_nzb_source_reason', lambda *a, **k: None)

    def stub(self, name, value):
        self._orig.setdefault(name, getattr(eng, name))
        setattr(eng, name, value)

    def _patch(self, modname, attr, value):
        created = modname not in sys.modules
        if created:
            sys.modules[modname] = types.ModuleType(modname)
        module = sys.modules[modname]
        had = hasattr(module, attr)
        old = getattr(module, attr, None)
        setattr(module, attr, value)
        self._saved.append((modname, attr, old, had, created))

    def tearDown(self):
        for name, original in self._orig.items():
            setattr(eng, name, original)
        for modname, attr, old, had, created in reversed(self._saved):
            if created:
                sys.modules.pop(modname, None)
            elif had:
                setattr(sys.modules[modname], attr, old)
            else:
                delattr(sys.modules[modname], attr)


class TestReplaceEntrySendsToWanted(_EngineStubs):
    def test_office_pack_sends_only_the_flagged_episode_back(self):
        self.rows = [_ep(23794, 9, 23), _ep(23651, 4, 1), _ep(23600, 2, 1)]
        self.siblings = 2
        result = eng.replace_entry(PACK, HASH, broken_files=[{
            'file_name': 'S04E01 Fun Run Part 1 (Extended Cut).mkv',
            'cli_debrid_id': 23651,
            'info_hash': HASH,
        }])
        self.assertEqual(result['outcome'], 'sent_to_wanted')
        self.assertEqual([[r['id'] for r in rows] for rows, _ in self.sent], [[23651]])
        self.assertEqual(self.sent[0][1]['broken_id'], f'debrid:{HASH}')
        self.assertFalse(result['torrent_deleted'])
        self.assertEqual(self.deleted, [])

    def test_single_file_torrent_stays_until_the_replacement_is_collected(self):
        # The torrent, symlink and media-server entry go in the replacement's cleanup.
        self.rows = [_ep(9, 1, 1)]
        result = eng.replace_entry('Movie.mkv', HASH, broken_files=[{'file_name': 'Movie.mkv', 'cli_debrid_id': 9}])
        self.assertEqual(result['outcome'], 'sent_to_wanted')
        self.assertFalse(result['torrent_deleted'])
        self.assertEqual(self.deleted, [])

    def test_file_already_sent_back_is_left_waiting(self):
        self.rows = [_ep(9, 1, 1, state='Wanted')]
        self.waiting = [9]
        result = eng.replace_entry('Movie.mkv', HASH, broken_files=[{'file_name': 'Movie.mkv', 'cli_debrid_id': 9}])
        self.assertEqual(result['outcome'], 'waiting')
        self.assertEqual(self.sent, [])
        self.assertEqual(self.deleted, [])

    def test_junk_file_keeps_the_torrent_it_plays_from(self):
        self.rows = [_ep(9, 1, 1)]
        self._patch('usenet.repair_engine', '_junk_nzb_source_reason', lambda *a, **k: 'sample/trailer filename')
        seen = []
        self.stub('_torrent_sibling_count', lambda h, name, exclude: seen.append(set(exclude)) or 0)
        result = eng.replace_entry('Movie.mkv', HASH, broken_files=[{'file_name': 'Movie.mkv', 'cli_debrid_id': 9}])
        self.assertEqual(result['outcome'], 'skipped_junk_source')
        self.assertEqual(seen, [set()])  # the junk row still counts as using the torrent
        self.assertEqual(self.sent, [])

    def test_second_copy_whose_item_plays_another_torrent_is_a_leftover(self):
        # Live box: "The.Westies.S01.1080p (2)" is still registered to item 27969, which
        # plays a different torrent; the copy is left on the mount, nothing is sent back.
        self.rows = []
        other = _ep(27969, 1, 1, magnet='magnet:?xt=urn:btih:059f977b66da1df1e93f5ad1ce2764d8dd05ca3e')
        self.stub('_fetch_media_item', lambda item_id: other if item_id == 27969 else None)
        result = eng.replace_entry('The.Westies.S01.1080p (2)', HASH,
                                   broken_files=[{'file_name': 'The.Westies.S01E01.1080p.mkv', 'cli_debrid_id': 27969}])
        self.assertEqual(result['outcome'], 'not_found')
        self.assertEqual((self.sent, self.deleted), ([], []))

    def test_double_episode_file_sends_both_episodes(self):
        e1, e2, e3 = _ep(1, 1, 1), _ep(2, 1, 2), _ep(3, 1, 3)
        e1['filled_by_file'] = e2['filled_by_file'] = 'Show.S01E01E02.mkv'
        e3['filled_by_file'] = 'Show.S01E03.mkv'
        self.rows = [e1, e2, e3]
        eng.replace_entry(PACK, HASH, broken_files=[{'file_name': 'Show.S01E01E02.mkv', 'cli_debrid_id': 1}])
        self.assertEqual(sorted(r['id'] for rows, _ in self.sent for r in rows), [1, 2])

    def test_unidentified_pack_is_not_deleted_or_reset(self):
        self.rows = [_ep(1, 1, 1), _ep(2, 1, 2)]
        result = eng.replace_entry(PACK, HASH, broken_files=None)
        self.assertEqual(result['outcome'], 'ambiguous')
        self.assertEqual(self.sent, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual([k['outcome'] for k in self.logged], ['ambiguous'])


class TestHosterUnavailableReaddsFirst(_EngineStubs):
    FLAGGED = [{'file_name': 'S04E01 Fun Run Part 1 (Extended Cut).mkv', 'cli_debrid_id': 23651,
                'reason': 'hoster_unavailable'}]

    def setUp(self):
        super().setUp()
        self.readds = []
        self.stub('_readd_torrent', lambda name, h, item: self.readds.append(item['id']) or {'outcome': 'reinserted'})
        self.rows = [_ep(23794, 9, 23), _ep(23651, 4, 1), _ep(23600, 2, 1)]

    def test_first_break_re_adds_the_torrent_and_sends_nothing_back(self):
        result = eng.replace_entry(PACK, HASH, broken_files=self.FLAGGED, readd_first=True)
        self.assertEqual(result['outcome'], 'reinserted')
        self.assertEqual(self.readds, [23651])
        self.assertEqual(self.sent, [])

    def test_still_listed_right_after_a_re_add_waits(self):
        self.recent = {('reinserted', 1), ('reinserted', eng.REINSERT_ONCE_DAYS * 24)}
        self.assertEqual(eng.replace_entry(PACK, HASH, broken_files=self.FLAGGED, readd_first=True)['outcome'],
                         'waiting')
        self.assertEqual((self.readds, self.sent), ([], []))

    def test_broken_again_this_week_sends_only_the_broken_episode(self):
        self.recent = {('reinserted', eng.REINSERT_ONCE_DAYS * 24)}
        result = eng.replace_entry(PACK, HASH, broken_files=self.FLAGGED, readd_first=True)
        self.assertEqual(result['outcome'], 'sent_to_wanted')
        self.assertEqual([[r['id'] for r in rows] for rows, _ in self.sent], [[23651]])
        self.assertEqual(self.readds, [])

    def test_a_leftover_nobody_plays_is_not_re_added(self):
        self.rows = []
        files = [{'file_name': 'x.mkv', 'reason': 'hoster_unavailable'}]
        result = eng.replace_entry('Ted.Lasso.S01.1080p', HASH, broken_files=files, readd_first=True)
        self.assertEqual(result['outcome'], 'not_found')
        self.assertEqual(self.readds, [])

    def test_run_repair_re_adds_first_only_for_hoster_unavailable(self):
        calls = []
        self.stub('replace_entry', lambda *a, **k: calls.append(k['readd_first']) or {'outcome': 'reinserted'})
        self.stub('fetch_broken_items', lambda: [
            {'entry_name': 'A', 'info_hash': HASH, 'failure_reason': 'hoster_unavailable'},
            {'entry_name': 'B', 'info_hash': HASH, 'failure_reason': 'media_probe_failed'},
        ])
        self.stub('time', types.SimpleNamespace(sleep=lambda s: None))
        eng.run_repair()
        self.assertEqual(calls, [True, False])


class TestReinsertOnce(_EngineStubs):
    def test_torrent_re_added_this_week_goes_to_wanted_instead(self):
        self.recent = {('reinserted', eng.REINSERT_ONCE_DAYS * 24)}
        self.rows = [_ep(9, 1, 1)]
        result = eng.reinsert_entry('Movie.mkv', HASH, broken_files=[{'file_name': 'Movie.mkv', 'cli_debrid_id': 9}])
        self.assertEqual(result['outcome'], 'sent_to_wanted')

    def test_pack_whose_link_went_missing_again_sends_every_episode(self):
        # The torrent is gone from the debrid: no file of it plays, named or not.
        self.recent = {('reinserted', eng.REINSERT_ONCE_DAYS * 24)}
        other = _ep(5, 1, 5, magnet='magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa')
        self.rows = [_ep(1, 1, 1), _ep(2, 1, 2), _ep(3, 1, 3), other]
        result = eng.reinsert_entry(PACK, HASH, broken_files=[])
        self.assertEqual(result['outcome'], 'sent_to_wanted')
        self.assertEqual(sorted(r['id'] for rows, _ in self.sent for r in rows), [1, 2, 3])

    def test_torrent_re_added_within_the_hour_waits_for_the_recheck(self):
        self.recent = {('reinserted', eng.REINSERT_ONCE_DAYS * 24), ('reinserted', 1)}
        result = eng.reinsert_entry('Movie.mkv', HASH)
        self.assertEqual(result['outcome'], 'waiting')
        self.assertEqual(self.sent, [])

    def test_torrent_no_library_item_uses_is_not_re_added(self):
        readds = []
        self.stub('_readd_torrent', lambda *a, **k: readds.append(a) or {'outcome': 'reinserted'})
        result = eng.reinsert_entry('Old.Show.S01.1080p', HASH, broken_files=[])
        self.assertEqual(result['outcome'], 'not_found')
        self.assertEqual(readds, [])
        self.assertEqual(self.logged[-1]['outcome'], 'not_found')

    def test_torrent_other_items_use_is_re_added(self):
        readds = []
        self.stub('_readd_torrent', lambda *a, **k: readds.append(a) or {'outcome': 'reinserted'})
        self.siblings = 2
        self.assertEqual(eng.reinsert_entry(PACK, HASH)['outcome'], 'reinserted')
        self.siblings = 0
        # A click on Re-add does what it says
        self.assertEqual(eng.reinsert_entry(PACK, HASH, force=True)['outcome'], 'reinserted')
        self.assertEqual(len(readds), 2)

    def test_manual_re_add_is_not_limited(self):
        self.recent = {('reinserted', eng.REINSERT_ONCE_DAYS * 24)}
        self.stub('_find_db_items_by_entry_name', lambda *a, **k: eng.AMBIGUOUS)
        result = eng.reinsert_entry('Movie.mkv', HASH, force=True)
        # Got past the once-a-week check to the matching step.
        self.assertEqual(result['outcome'], 'ambiguous')


class EntryIsEpisodeTests(unittest.TestCase):
    """The Plex scan after a re-add picks shows/ vs movies/ from the entry name."""

    def test_separated_and_ep_prefixed_markers_are_episodes(self):
        for name in ('Lost S01 EP01 1080p BluRay DTS x264-CtrlHD', 'Show.S01.E01.1080p',
                     'Show.S01E01.1080p', 'Show.S01E101.WEB-DL'):
            self.assertTrue(eng._entry_is_episode(name), name)

    def test_movie_is_not_an_episode(self):
        self.assertFalse(eng._entry_is_episode('Parasite.2019.1080p.BluRay.x264'))

    def test_plex_scan_path_uses_the_helper(self):
        src = (PROJECT_ROOT / 'usenet' / 'debrid_repair_engine.py').read_text()
        self.assertEqual(src.count('is_episode = _entry_is_episode(entry_name)'), 1)
        self.assertNotIn(r"[Ss]\d{1,2}[Ee]\d{1,2}'", src)

    def test_pattern_matches_shared_season_pack_marker(self):
        spec = importlib.util.spec_from_file_location(
            'debrid_common_utils_under_test', PROJECT_ROOT / 'debrid' / 'common' / 'utils.py')
        utils = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(utils)
        self.assertEqual(eng._EPISODE_MARKER_RE.pattern, utils._SEASON_PACK_EPISODE_RE.pattern)


if __name__ == '__main__':
    unittest.main()
