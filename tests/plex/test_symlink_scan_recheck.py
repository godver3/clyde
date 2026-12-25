#!/usr/bin/env python3
"""Symlink mode follows Plex's scan activity so a folder scan isn't lost.

Reported 2026-12-24 (Stormy, Symlinked/Local, a library per resolution): the
2160p and 1080p copies of a movie finished a minute apart; Clyde asked each
library to scan its folder the moment its file was ready and Plex accepted both
requests, but only added the first. The second needed a manual scan.
"""

import os
import tempfile
import unittest
from unittest import mock

for _var in ('USER_CONFIG', 'USER_DB_CONTENT', 'USER_LOGS'):
    os.environ.setdefault(_var, tempfile.mkdtemp())

import database  # noqa: F401  (app import order; avoids a debrid<->routes cycle)
from utilities.plex_functions import scan_recheck as sr
from utilities.plex_functions import update


class TestScanRecheck(unittest.TestCase):
    def setUp(self):
        sr._pending.clear()
        self.addCleanup(sr._pending.clear)
        self.mode = 'Symlinked/Local'
        self.now = 1_000_000.0
        self.folder = tempfile.mkdtemp()
        self.key = os.path.abspath(self.folder)
        self.target = os.path.join(self.folder, 'target.bin')
        open(self.target, 'w').close()
        self.link = 'Movie (2026) - tt1 - 1080p.mkv'
        os.symlink(self.target, os.path.join(self.folder, self.link))
        self.activities = {'Activity': []}   # what /activities answers (None: no answer)
        self.plex_has = []                   # what find_plex_items_by_filename answers
        self.lookups = []
        self.scans = []
        for target_obj, name, value in (
            (sr, 'get_setting', lambda section, key, *a, **k: self.mode),
            (sr, '_ensure_worker', lambda: None),
            (sr.sections_scan, '_plex_json', lambda path, params=None: self.activities),
            (sr.sections_scan, 'find_plex_items_by_filename', self._lookup),
            (update, 'plex_update_item', lambda item: self.scans.append(item) or True),
        ):
            patcher = mock.patch.object(target_obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _lookup(self, filename, item_type):
        self.lookups.append((filename, item_type))
        return self.plex_has

    def _scanning(self, on=True):
        self.activities = {'Activity': [{'type': 'library.update.section'}] if on else []}

    def test_plex_busy_reads_activities(self):
        self.assertFalse(sr.plex_busy())
        self._scanning()
        self.assertTrue(sr.plex_busy())
        self.activities = {'Activity': [{'type': 'media.generate.bif'}]}
        self.assertFalse(sr.plex_busy(), 'only library scans count')
        self.activities = None
        self.assertIsNone(sr.plex_busy())

    def test_held_scan_is_sent_as_soon_as_plex_is_idle(self):
        self._scanning()
        sr.hold(self.folder, 'movie', now=self.now)
        sr.run_once(now=self.now + 3)
        self.assertEqual(self.scans, [], 'still scanning: keep holding')
        self._scanning(False)
        sr.run_once(now=self.now + 6)
        self.assertEqual(len(self.scans), 1)
        self.assertEqual(self.scans[0]['full_path'], self.key)
        self.assertTrue(self.scans[0]['_scan_recheck'])
        self.assertEqual(sr._pending[self.key]['state'], 'sent')

    def test_sent_scan_checked_once_plex_is_idle_and_dropped_if_found(self):
        self.plex_has = [{'ratingKey': '1'}]
        sr.sent(self.folder, 'movie', now=self.now)
        self._scanning()
        sr.run_once(now=self.now + sr.SETTLE + 1)
        self.assertEqual(self.lookups, [], 'Plex still scanning: not yet')
        self._scanning(False)
        sr.run_once(now=self.now + sr.SETTLE + 4)
        self.assertEqual(self.lookups, [(self.link, 'movie')])
        self.assertEqual(self.scans, [])
        self.assertEqual(sr._pending, {})

    def test_waits_for_plex_to_start_the_scan(self):
        sr.sent(self.folder, 'movie', now=self.now)
        sr.run_once(now=self.now + 1)
        self.assertEqual(self.lookups, [])

    def test_missing_file_is_scanned_again_right_away(self):
        sr.sent(self.folder, 'movie', now=self.now)
        sr.run_once(now=self.now + sr.SETTLE)
        self.assertEqual(len(self.scans), 1)
        self.assertEqual(sr._pending[self.key]['rescans'], 1)

    def test_gives_up_after_the_rescan_limit(self):
        sr.sent(self.folder, 'movie', now=self.now)
        t = self.now
        for _ in range(sr.RESCANS + 1):
            t += sr.SETTLE
            sr.run_once(now=t)
        self.assertEqual(len(self.scans), sr.RESCANS)
        self.assertEqual(sr._pending, {})

    def test_plex_not_answering_waits(self):
        sr.sent(self.folder, 'movie', now=self.now)
        self.activities = None
        sr.run_once(now=self.now + sr.SETTLE)
        self.assertEqual((self.lookups, self.scans), ([], []))
        self.assertIn(self.key, sr._pending)

    def test_held_scan_sent_anyway_when_plex_scans_for_ages(self):
        self._scanning()
        sr.hold(self.folder, 'movie', now=self.now)
        sr.run_once(now=self.now + sr.MAX_HOLD)
        self.assertEqual(len(self.scans), 1)

    def test_folder_dropped_after_max_age(self):
        self._scanning()
        sr.sent(self.folder, 'movie', now=self.now)
        sr.run_once(now=self.now + sr.MAX_AGE)
        self.assertEqual(sr._pending, {})

    def test_new_file_after_a_sent_scan_is_held(self):
        sr.sent(self.folder, 'movie', now=self.now)
        sr.hold(self.folder, 'movie', now=self.now + 1)
        self.assertEqual(sr._pending[self.key]['state'], 'held')

    def test_checks_the_newest_video_in_the_folder(self):
        newer = 'Movie (2026) - tt1 - 2160p.mkv'
        path = os.path.join(self.folder, newer)
        os.symlink(self.target, path)
        old = os.lstat(os.path.join(self.folder, self.link)).st_mtime
        os.utime(path, (old + 100, old + 100), follow_symlinks=False)
        self.plex_has = [{'ratingKey': '1'}]
        sr.sent(self.folder, 'movie', now=self.now)
        sr.run_once(now=self.now + sr.SETTLE)
        self.assertEqual(self.lookups, [(newer, 'movie')])

    def test_applies_only_outside_plex_mode(self):
        self.assertTrue(sr.applies())
        self.mode = 'Plex'
        self.assertFalse(sr.applies())


class TestPlexUpdateItemFollowsTheScan(unittest.TestCase):
    """plex_update_item holds a scan while Plex is busy and follows the ones it sends."""

    FOLDER = '/lib/movies/1080p/Movie (2026)'

    def _run(self, item, busy=False, mode='Symlinked/Local'):
        section = mock.Mock(type='movie', key=1, locations=['/lib/movies/1080p'])
        section.title = 'Movies'
        server = mock.Mock()
        server.library.sections.return_value = [section]
        settings = {
            ('File Management', 'file_collection_management'): mode,
            ('File Management', 'plex_section_update_timeout'): 5,
        }
        calls = []
        with mock.patch.object(update, 'get_setting',
                               lambda s, k, default=None, *a, **kw: settings.get((s, k), default or '')), \
             mock.patch.object(update, 'plex_connection_settings', lambda: ('http://plex', 'tok')), \
             mock.patch.object(update, 'PlexServer', lambda *a, **k: server), \
             mock.patch.object(update.time, 'sleep', lambda s: None), \
             mock.patch.object(update, 'claim_plex_mode_scan', lambda path: True), \
             mock.patch('utilities.silo_functions.is_silo_mode', lambda: False), \
             mock.patch('utilities.jellyfin_direct.is_jellyfin_direct', lambda: False), \
             mock.patch('utilities.direct_mount.unconfigured_server', lambda: None), \
             mock.patch.object(sr, 'applies', lambda: mode != 'Plex'), \
             mock.patch.object(sr, 'plex_busy', lambda: busy), \
             mock.patch.object(sr, 'hold', lambda d, t: calls.append(('hold', d, t))), \
             mock.patch.object(sr, 'sent', lambda d, t: calls.append(('sent', d, t))):
            self.assertTrue(update.plex_update_item(item))
        return section, calls

    def test_idle_plex_scans_now_and_follows(self):
        section, calls = self._run({'full_path': self.FOLDER, 'type': 'movie'})
        section.update.assert_called_once_with(path=self.FOLDER)
        self.assertEqual(calls, [('sent', self.FOLDER, 'movie')])

    def test_busy_plex_holds_the_scan(self):
        section, calls = self._run({'full_path': self.FOLDER, 'type': 'movie'}, busy=True)
        section.update.assert_not_called()
        self.assertEqual(calls, [('hold', self.FOLDER, 'movie')])

    def test_recheck_scan_is_sent_without_following_again(self):
        section, calls = self._run({'full_path': self.FOLDER, 'type': 'movie', '_scan_recheck': True},
                                   busy=True)
        section.update.assert_called_once_with(path=self.FOLDER)
        self.assertEqual(calls, [])

    def test_plex_mode_unchanged(self):
        section, calls = self._run({'full_path': self.FOLDER, 'type': 'movie'}, busy=True, mode='Plex')
        section.update.assert_called_once_with(path=self.FOLDER)
        self.assertEqual(calls, [])


if __name__ == '__main__':
    unittest.main()
