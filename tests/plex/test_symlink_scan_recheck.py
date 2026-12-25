#!/usr/bin/env python3
"""Symlink mode checks that Plex really added what a folder scan was asked for.

Reported 2026-12-24 (Stormy, Symlinked/Local, a library per resolution): the
2160p and 1080p copies of a movie finished a minute apart; Clyde asked each
library to scan its folder and Plex accepted both requests, but only added the
first. The second needed a manual scan.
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


class TestSymlinkScanRecheck(unittest.TestCase):
    def setUp(self):
        sr._pending.clear()
        self.addCleanup(sr._pending.clear)
        self.mode = 'Symlinked/Local'
        self.now = 1_000_000.0
        self.folder = tempfile.mkdtemp()
        target = os.path.join(self.folder, 'target.bin')
        open(target, 'w').close()
        self.link = 'Movie (2026) - tt1 - 1080p.mkv'
        os.symlink(target, os.path.join(self.folder, self.link))
        self.scanning = False
        self.plex_has = []          # what find_plex_items_by_filename answers
        self.lookups = []
        self.rescans = []
        for target_obj, name, value in (
            (sr, 'get_setting', lambda section, key, *a, **k: self.mode),
            (sr, '_ensure_worker', lambda: None),
            (sr.sections_scan, 'plex_is_scanning', lambda: self.scanning),
            (sr.sections_scan, 'find_plex_items_by_filename', self._lookup),
            (update, 'plex_update_item', lambda item: self.rescans.append(item) or True),
        ):
            patcher = mock.patch.object(target_obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _lookup(self, filename, item_type):
        self.lookups.append((filename, item_type))
        return self.plex_has

    def _schedule(self):
        sr.schedule_recheck(self.folder, 'movie', now=self.now)

    def test_rescans_when_plex_did_not_add_the_file(self):
        self._schedule()
        sr.run_due_rechecks(now=self.now + 60)
        self.assertEqual(self.lookups, [], 'too early to look')
        sr.run_due_rechecks(now=self.now + sr.CHECK_DELAY)
        self.assertEqual(self.lookups, [(self.link, 'movie')])
        self.assertEqual(len(self.rescans), 1)
        self.assertEqual(self.rescans[0]['full_path'], os.path.abspath(self.folder))
        self.assertTrue(self.rescans[0]['_scan_recheck'])
        self.assertIn(os.path.abspath(self.folder), sr._pending, 'checked again after the rescan')

    def test_forgets_folder_once_plex_has_it(self):
        self.plex_has = [{'ratingKey': '1'}]
        self._schedule()
        sr.run_due_rechecks(now=self.now + sr.CHECK_DELAY)
        self.assertEqual(self.rescans, [])
        self.assertEqual(sr._pending, {})

    def test_waits_while_plex_is_scanning(self):
        self.scanning = True
        self._schedule()
        sr.run_due_rechecks(now=self.now + sr.CHECK_DELAY)
        self.assertEqual(self.lookups, [])
        self.scanning = False
        sr.run_due_rechecks(now=self.now + sr.CHECK_DELAY + sr.BUSY_DELAY)
        self.assertEqual(len(self.rescans), 1)

    def test_gives_up_after_the_rescan_limit(self):
        self._schedule()
        t = self.now
        for _ in range(sr.RESCANS + 1):
            t += sr.CHECK_DELAY
            sr.run_due_rechecks(now=t)
        self.assertEqual(len(self.rescans), sr.RESCANS)
        self.assertEqual(sr._pending, {})

    def test_plex_not_answering_is_retried_not_rescanned(self):
        self.plex_has = None
        self._schedule()
        sr.run_due_rechecks(now=self.now + sr.CHECK_DELAY)
        self.assertEqual(self.rescans, [])
        self.assertIn(os.path.abspath(self.folder), sr._pending)

    def test_plex_mode_is_left_alone(self):
        self.mode = 'Plex'
        self._schedule()
        self.assertEqual(sr._pending, {})

    def test_checks_the_newest_video_in_the_folder(self):
        newer = 'Movie (2026) - tt1 - 2160p.mkv'
        path = os.path.join(self.folder, newer)
        os.symlink(os.path.join(self.folder, 'target.bin'), path)
        old = os.lstat(os.path.join(self.folder, self.link)).st_mtime
        os.utime(path, (old + 100, old + 100), follow_symlinks=False)
        self._schedule()
        sr.run_due_rechecks(now=self.now + sr.CHECK_DELAY)
        self.assertEqual(self.lookups, [(newer, 'movie')])


class TestPlexUpdateItemSchedulesRecheck(unittest.TestCase):
    """plex_update_item remembers the folder after Plex accepts the scan, not for its own rescans."""

    def _run(self, item):
        section = mock.Mock(type='movie', key=1, locations=['/lib/movies/1080p'])
        section.title = 'Movies'
        server = mock.Mock()
        server.library.sections.return_value = [section]
        settings = {
            ('File Management', 'file_collection_management'): 'Symlinked/Local',
            ('File Management', 'plex_section_update_timeout'): 5,
        }
        scheduled = []
        with mock.patch.object(update, 'get_setting',
                               lambda s, k, default=None, *a, **kw: settings.get((s, k), default or '')), \
             mock.patch.object(update, 'plex_connection_settings', lambda: ('http://plex', 'tok')), \
             mock.patch.object(update, 'PlexServer', lambda *a, **k: server), \
             mock.patch.object(update.time, 'sleep', lambda s: None), \
             mock.patch.object(update, 'claim_plex_mode_scan', lambda path: True), \
             mock.patch('utilities.silo_functions.is_silo_mode', lambda: False), \
             mock.patch('utilities.jellyfin_direct.is_jellyfin_direct', lambda: False), \
             mock.patch('utilities.direct_mount.unconfigured_server', lambda: None), \
             mock.patch.object(sr, 'schedule_recheck', lambda d, t: scheduled.append((d, t))):
            self.assertTrue(update.plex_update_item(item))
        section.update.assert_called_once_with(path='/lib/movies/1080p/Movie (2026)')
        return scheduled

    def test_scan_schedules_a_recheck(self):
        scheduled = self._run({'full_path': '/lib/movies/1080p/Movie (2026)', 'type': 'movie'})
        self.assertEqual(scheduled, [('/lib/movies/1080p/Movie (2026)', 'movie')])

    def test_recheck_rescan_does_not_schedule_again(self):
        scheduled = self._run({'full_path': '/lib/movies/1080p/Movie (2026)', 'type': 'movie',
                               '_scan_recheck': True})
        self.assertEqual(scheduled, [])


if __name__ == '__main__':
    unittest.main()
