#!/usr/bin/env python3
"""
Unit tests for repair_engine._verify_file_readable's conservative aggregation.

This guard decides whether the repair engine may delete + re-scrape an item the
provider flagged as broken: a False return permits deletion. The safety-critical
property is that transient/inconclusive read results on lazy debrid/FUSE mounts
must NEVER be reported as 'dead' (which would delete a good file) — only a
consistent CLEAN failure counts as unreadable.

The per-attempt probe (_probe_readable_once) is monkeypatched so we test the
retry/aggregation decision, not ffprobe itself.
"""

import unittest
import sys
import os
import types
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


from tests._isolation import isolated_modules


def _permissive_module(name):
    m = types.ModuleType(name)
    m.__getattr__ = lambda attr: (lambda *a, **k: None)  # any imported name → dummy callable
    return m


@isolated_modules
def _load():
    # Stub third-party + cli-debrid imports repair_engine pulls at module scope.
    if 'requests' not in sys.modules:
        sys.modules['requests'] = _permissive_module('requests')
    for n in ['database', 'database.core', 'database.nzb_repair_activity',
              'database.not_wanted_magnets']:
        sys.modules[n] = _permissive_module(n)
    if 'utilities' not in sys.modules:
        sys.modules['utilities'] = types.ModuleType('utilities')
    uss = types.ModuleType('utilities.settings')
    uss.get_setting = lambda *a, **k: (a[2] if len(a) > 2 else None)
    sys.modules['utilities.settings'] = uss
    import importlib.util
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    # The real shared repair action: it imports only the standard library at load.
    rspec = importlib.util.spec_from_file_location('utilities.repair', os.path.join(root, 'utilities', 'repair.py'))
    rmod = importlib.util.module_from_spec(rspec)
    rspec.loader.exec_module(rmod)
    sys.modules['utilities.repair'] = rmod
    path = os.path.join(root, 'usenet', 'repair_engine.py')
    spec = importlib.util.spec_from_file_location('repair_engine_under_test', path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


re_mod = _load()


class TestVerifyFileReadable(unittest.TestCase):
    def setUp(self):
        # real file so os.path.exists() is True; path must not start with /debrid/
        self.tmp = tempfile.NamedTemporaryFile(delete=False)
        self.tmp.write(b'x')
        self.tmp.close()
        self.addCleanup(lambda: os.unlink(self.tmp.name))
        # no-op sleeps to keep tests fast
        import time
        self._orig_sleep = time.sleep
        time.sleep = lambda *a, **k: None
        self.addCleanup(lambda: setattr(time, 'sleep', self._orig_sleep))
        self._orig_probe = re_mod._probe_readable_once
        self.addCleanup(lambda: setattr(re_mod, '_probe_readable_once', self._orig_probe))
        # keep tests hermetic: don't actually shell out for duration
        self._orig_dur = re_mod._media_duration_seconds
        re_mod._media_duration_seconds = lambda *a, **k: None
        self.addCleanup(lambda: setattr(re_mod, '_media_duration_seconds', self._orig_dur))

    def _stub_probe(self, sequence):
        seq = list(sequence)
        default = sequence[-1] if sequence else None
        self.calls = 0
        self.offsets = []
        def fake(file_path, offset_seconds=None, timeout=10):
            self.calls += 1
            self.offsets.append(offset_seconds)
            return seq.pop(0) if seq else default
        re_mod._probe_readable_once = fake

    def test_missing_path_is_unreadable(self):
        self.assertFalse(re_mod._verify_file_readable('/does/not/exist/file.mkv'))

    def test_empty_path_is_unreadable(self):
        self.assertFalse(re_mod._verify_file_readable(''))

    def test_success_first_attempt(self):
        self._stub_probe([True])
        self.assertTrue(re_mod._verify_file_readable(self.tmp.name))
        self.assertEqual(self.calls, 1)  # short-circuits on success

    def test_all_clean_failures_is_unreadable(self):
        self._stub_probe([False, False, False])
        self.assertFalse(re_mod._verify_file_readable(self.tmp.name, attempts=3))
        self.assertEqual(self.calls, 3)

    def test_transient_then_success(self):
        self._stub_probe([None, True])
        self.assertTrue(re_mod._verify_file_readable(self.tmp.name, attempts=3))

    def test_any_inconclusive_means_keep(self):
        # a clean fail mixed with a transient -> must NOT delete (conservative True)
        self._stub_probe([False, None, False])
        self.assertTrue(re_mod._verify_file_readable(self.tmp.name, attempts=3))

    def test_all_inconclusive_means_keep(self):
        self._stub_probe([None, None, None])
        self.assertTrue(re_mod._verify_file_readable(self.tmp.name, attempts=3))

    def test_offset_is_random_fraction_of_duration(self):
        # With a known duration, the probe offset must be a deep 20–80% point,
        # and constant across the retries within one call.
        re_mod._media_duration_seconds = lambda *a, **k: 1000.0
        self._stub_probe([False, False])  # force 2 attempts (no success)
        re_mod._verify_file_readable(self.tmp.name, attempts=2)
        self.assertTrue(self.offsets, 'probe was not called')
        for off in self.offsets:
            self.assertIsNotNone(off)
            self.assertGreaterEqual(off, 200.0)   # >= 20% of 1000
            self.assertLessEqual(off, 800.0)       # <= 80% of 1000
        self.assertEqual(len(set(self.offsets)), 1, 'offset must be constant across retries')

    def test_unknown_duration_falls_back_to_start(self):
        re_mod._media_duration_seconds = lambda *a, **k: None
        self._stub_probe([False])
        re_mod._verify_file_readable(self.tmp.name, attempts=1)
        self.assertEqual(self.offsets, [None])  # start-read (no offset)


class _Sweep(unittest.TestCase):
    """_run_repair_inner with the database and mount stubbed out."""

    ROW = {'id': 42, 'state': 'Collected', 'filled_by_torrent_id': 'nzb:old-uuid', 'title': 'Old Show',
           'location_on_disk': '', 'debrid_folder_name': 'Old.Release'}

    def setUp(self):
        self.sent, self.logged, self.deleted, self.acks = [], [], [], []
        self.waiting = []
        self.patch('send_broken_to_wanted', lambda rows, **kw: self.sent.append((rows, kw)) or [r['id'] for r in rows])
        self.patch('log_once', lambda **kw: self.logged.append(kw) or True)
        self.patch('rows_waiting_on', lambda release, file_name='': list(self.waiting))
        self.patch('_delete_from_provider', lambda h, n: self.deleted.append(h) or True)
        self.patch('acknowledge_stale_target', lambda t: self.acks.append(t) or True)
        self.patch('_find_db_item_by_id', lambda item_id: dict(self.ROW) if item_id == 42 else None)
        self.patch('_resolve_broken_file', lambda entry, h: None)
        self.patch('_find_db_item_by_info_hash', lambda h: None)
        self.patch('_count_live_items_for_hash', lambda h: 0)
        self.patch('_junk_nzb_source_reason', lambda item, loc: None)
        self.patch('_verify_file_readable', lambda *a, **k: False)
        self.patch('_with_rows_on_the_same_file', lambda rows, *a, **k: rows)

    def patch(self, name, value):
        original = getattr(re_mod, name)
        setattr(re_mod, name, value)
        self.addCleanup(setattr, re_mod, name, original)

    @staticmethod
    def exact(**extra):
        entry = {'entry_name': 'Old.Release', 'file_name': 'old.mkv', 'info_hash': 'old-uuid',
                 'cli_debrid_id': 42, 'reason': 'usenet_segment_missing'}
        entry.update(extra)
        return entry


class TestSweepSendsToWanted(_Sweep):
    def test_broken_file_goes_back_to_wanted_and_nothing_is_deleted(self):
        summary = re_mod._run_repair_inner(triggered_by='auto_detected', broken_entries=[self.exact()])
        self.assertEqual(summary['sent_to_wanted'], 1)
        rows, kw = self.sent[0]
        self.assertEqual([r['id'] for r in rows], [42])
        self.assertEqual(kw['broken_id'], 'old-uuid')
        self.assertEqual(kw['reason'], 'missing usenet articles')
        self.assertEqual(self.deleted, [])
        self.assertEqual(self.acks, [])

    def test_release_already_sent_back_is_left_waiting(self):
        self.waiting = [42]
        summary = re_mod._run_repair_inner(triggered_by='auto_detected', broken_entries=[self.exact()])
        self.assertEqual(summary['waiting'], 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.deleted, [])
        self.assertEqual(self.logged, [])

    def test_row_now_on_another_job_is_not_repaired(self):
        self.patch('_find_db_item_by_id', lambda item_id: dict(self.ROW, filled_by_torrent_id='nzb:new-uuid'))
        summary = re_mod._run_repair_inner(triggered_by='auto_detected', broken_entries=[self.exact()])
        self.assertEqual(self.sent, [])
        # Nothing plays the old job any more: it is cleared from the mount once.
        self.assertEqual(self.deleted, ['old-uuid'])
        self.assertEqual(len(self.acks), 1)
        self.assertEqual(summary['not_found'], 1)

    def test_orphan_job_another_file_of_which_is_waiting_is_kept(self):
        self.patch('_find_db_item_by_id', lambda item_id: None)
        calls = []
        self.patch('rows_waiting_on', lambda release, file_name='': calls.append(file_name) or ([] if file_name else [7]))
        summary = re_mod._run_repair_inner(triggered_by='auto_detected', broken_entries=[self.exact()])
        self.assertEqual(self.deleted, [])
        self.assertEqual(summary['waiting'], 1)

    def test_job_shared_with_live_rows_is_not_deleted(self):
        self.patch('_find_db_item_by_id', lambda item_id: None)
        self.patch('_count_live_items_for_hash', lambda h: 3)
        summary = re_mod._run_repair_inner(triggered_by='auto_detected', broken_entries=[self.exact()])
        self.assertEqual(self.deleted, [])
        self.assertEqual(summary['ambiguous'], 1)
        self.assertEqual([k['outcome'] for k in self.logged], ['ambiguous'])

    def test_plain_health_mark_on_a_file_that_reads_is_not_repaired(self):
        entry = {'entry_name': 'Old.Release', 'info_hash': 'old-uuid', 'failure_reason': 'media_header_invalid'}
        self.patch('_find_db_item_by_info_hash',
                   lambda h: dict(self.ROW, location_on_disk='/mnt/Old.Release/old.mkv'))
        self.patch('_verify_file_readable', lambda *a, **k: True)
        summary = re_mod._run_repair_inner(triggered_by='scheduled', broken_entries=[entry])
        self.assertEqual(self.sent, [])
        self.assertEqual(summary['skipped_playable'], 1)

    def test_junk_source_is_logged_not_repaired(self):
        self.patch('_junk_nzb_source_reason', lambda item, loc: 'sample/trailer filename')
        summary = re_mod._run_repair_inner(triggered_by='auto_detected', broken_entries=[self.exact()])
        self.assertEqual(self.sent, [])
        self.assertEqual(summary['skipped_junk_source'], 1)
        self.assertEqual([k['outcome'] for k in self.logged], ['skipped_junk_source'])

    def test_name_match_on_a_pack_sends_only_the_broken_files_items(self):
        pack = [dict(self.ROW, id=n, episode_number=n, filled_by_file=f'Show.S01E{n:02d}.mkv') for n in (1, 2, 3)]
        self.patch('_find_db_items_by_entry_name', lambda name: [dict(r) for r in pack])
        self.patch('_row_plays_file', lambda row, name: row['filled_by_file'] == name)
        entry = {'entry_name': 'Show.S01', 'info_hash': 'old-uuid', 'file_name': 'Show.S01E02.mkv',
                 'failure_reason': 'usenet_segment_missing'}
        re_mod._run_repair_inner(triggered_by='scheduled', broken_entries=[entry])
        self.assertEqual([[r['id'] for r in rows] for rows, _ in self.sent], [[2]])

    def test_name_match_on_a_pack_without_a_file_name_sends_nothing(self):
        pack = [dict(self.ROW, id=n, episode_number=n, filled_by_file=f'Show.S01E{n:02d}.mkv') for n in (1, 2, 3)]
        self.patch('_find_db_items_by_entry_name', lambda name: [dict(r) for r in pack])
        entry = {'entry_name': 'Show.S01', 'info_hash': 'old-uuid', 'failure_reason': 'usenet_segment_missing'}
        summary = re_mod._run_repair_inner(triggered_by='scheduled', broken_entries=[entry])
        self.assertEqual(self.sent, [])
        self.assertEqual(summary['ambiguous'], 1)

    def test_playback_failure_is_proof_without_a_read_check(self):
        reads = []
        self.patch('_verify_file_readable', lambda *a, **k: reads.append(a) or True)
        entry = {'entry_name': 'Old.Release', 'info_hash': 'old-uuid', 'failure_reason': 'media_header_invalid',
                 'via': 'playback'}
        self.patch('_find_db_item_by_info_hash',
                   lambda h: dict(self.ROW, location_on_disk='/mnt/Old.Release/old.mkv'))
        re_mod._run_repair_inner(triggered_by='auto_detected', broken_entries=[entry])
        self.assertEqual(reads, [])
        self.assertEqual(self.sent[0][1]['reason'], 'media header invalid during playback')


if __name__ == '__main__':
    unittest.main(verbosity=2)
