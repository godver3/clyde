"""remove_replaced_plex_media_after_scan waits for Plex to scan in the replacement before
removing the old version, so Plex keeps the item (addedAt, watch state) instead of
re-adding the replacement as a brand-new "recently added" item."""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from tests._patching import patch_in_package

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))



def _plex_functions():
    # Other test modules replace `utilities` (and submodules) with stubs in sys.modules.
    import importlib
    for name in ('utilities', 'utilities.settings', 'utilities.plex_functions', 'database'):
        mod = sys.modules.get(name)
        if mod is not None and not getattr(mod, '__file__', None):
            sys.modules.pop(name, None)
    # plex_functions -> database -> routes -> scraper -> plex_functions is circular unless
    # database is imported first, as the app does.
    importlib.import_module('database')
    return importlib.import_module('utilities.plex_functions')

OLD = '/sym/Movies/Spider-Man (2026)/Spider-Man (2026) - tt1 - 1080p - (TURG).mkv'
NEW = '/sym/Movies/Spider-Man (2026)/Spider-Man (2026) - tt1 - 1080p - (GL0P).mkv'


def _movie(*files):
    return SimpleNamespace(media=[SimpleNamespace(parts=[SimpleNamespace(file=f)]) for f in files])


class _FakeSection:
    type = 'movie'
    key, title, locations = 3, 'Movies', []

    def __init__(self, scans, locations=None, after_full_scan=None):
        self.scans = list(scans)  # what each successive search returns
        self.full_scans = 0
        self.locations = locations or []
        self.after_full_scan = after_full_scan

    def update(self, path=None):
        assert path is None  # only the full scan comes through here
        self.full_scans += 1
        if self.after_full_scan:
            self.scans = [self.after_full_scan]

    def search(self, title=None):
        return [self.scans.pop(0) if len(self.scans) > 1 else self.scans[0]]


class _FreshScanState(unittest.TestCase):
    """Each test gets empty full-scan limits saved in a temporary folder."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        env = mock.patch.dict(os.environ, {'USER_DB_CONTENT': self._tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.busy = mock.patch.object(_plex_functions().scan_recheck, 'plex_busy', return_value=False)
        self.busy.start()
        self.addCleanup(self.busy.stop)
        self._forget()

    def _forget(self):
        """What a restart does to the in-memory limits."""
        sc = _plex_functions().scan_cleanup
        sc._whole_scans.clear()
        sc._scanned_files.clear()
        sc._scan_state_loaded = False


class RemoveReplacedPlexMediaTests(_FreshScanState):
    def _run(self, section, timeout=30):
        pf = _plex_functions()
        plex = SimpleNamespace(library=SimpleNamespace(sections=lambda: [section]))
        settings = {('File Management', 'file_collection_management'): 'Symlinked/Local',
                    ('File Management', 'plex_url_for_symlink'): 'http://plex:32400',
                    ('File Management', 'plex_token_for_symlink'): 'tok'}
        clock = {'t': 0.0}
        with patch_in_package(pf, 'get_setting', lambda s, k, default=None: settings.get((s, k), default)), \
             mock.patch.object(pf.plexapi.server, 'PlexServer', return_value=plex), \
             patch_in_package(pf, 'remove_file_from_plex', return_value=True) as remove, \
             mock.patch.object(pf.time, 'time', lambda: clock['t']), \
             mock.patch.object(pf.time, 'sleep', lambda s: clock.__setitem__('t', clock['t'] + s)):
            ok = pf.remove_replaced_plex_media_after_scan('Spider-Man', NEW, [OLD], timeout=timeout, interval=10)
        return ok, remove, clock['t']

    def test_waits_for_replacement_then_removes_old_version(self):
        section = _FakeSection([_movie(OLD), _movie(OLD), _movie(OLD, NEW)])
        ok, remove, elapsed = self._run(section)
        self.assertTrue(ok)
        remove.assert_called_once_with('Spider-Man', OLD, None)
        self.assertEqual(elapsed, 20)  # removed only once the third lookup saw the new file

    def test_timeout_keeps_old_version(self):
        # The old file may be the item's only version in Plex; removing it before the new
        # one is in deleted the whole item (Plex "Report Issue" left users with nothing).
        ok, remove, elapsed = self._run(_FakeSection([_movie(OLD)]), timeout=30)
        self.assertFalse(ok)
        remove.assert_not_called()
        self.assertGreaterEqual(elapsed, 30)

    def test_ignored_folder_scan_gets_one_full_library_scan(self):
        # Stormy's Clayface: Plex ignored every folder scan; a full "Scan Library Files" found it at once.
        section = _FakeSection([_movie(OLD)], locations=['/sym/Movies'], after_full_scan=_movie(OLD, NEW))
        ok, remove, elapsed = self._run(section, timeout=30)
        self.assertTrue(ok)
        self.assertEqual(section.full_scans, 1)
        remove.assert_called_once_with('Spider-Man', OLD, None)

    def test_full_scan_once_an_hour_then_gives_up(self):
        section = _FakeSection([_movie(OLD)], locations=['/sym/Movies'])
        ok, remove, _ = self._run(section, timeout=30)
        self.assertFalse(ok)
        self.assertEqual(section.full_scans, 1)
        remove.assert_not_called()
        pf = _plex_functions()
        plex = SimpleNamespace(library=SimpleNamespace(sections=lambda: [section]))
        with patch_in_package(pf.scan_cleanup, 'get_setting', lambda s, k, default=None: 'Symlinked/Local'), \
             mock.patch.object(pf.time, 'time', lambda: 600):  # the run's clock, 10 minutes on
            self.assertEqual(pf.scan_whole_section(plex, '/sym/Movies/X (2020)'), 'Movies')  # within the hour: no scan
        self.assertEqual(section.full_scans, 1)

    def test_replace_waiting_on_its_folder_scan_gets_no_full_scan(self):
        # bugas: The Test S03's Replace asked for a full scan while its folder scan was still queued.
        pf = _plex_functions()
        section = _FakeSection([_movie(OLD)], locations=['/sym/Movies'])
        with mock.patch.object(pf.scan_recheck, 'is_following', return_value=True):
            ok, remove, _ = self._run(section, timeout=30)
        self.assertFalse(ok)
        self.assertEqual(section.full_scans, 0)
        remove.assert_not_called()

    def test_replace_waits_for_plex_then_finds_the_file(self):
        # Plex queues a folder scan it gets while busy: wait for it rather than give up or scan everything.
        pf = _plex_functions()
        section = _FakeSection([_movie(OLD)], locations=['/sym/Movies'])
        looks = {'n': 0}

        def still_on_it(folder, check_busy=True):
            looks['n'] += 1
            if looks['n'] >= 3:
                section.scans = [_movie(OLD, NEW)]  # Plex got to the queued scan
                return ''
            return 'Plex is scanning a library right now'
        with mock.patch.object(pf.scan_cleanup, '_plex_still_on_it', side_effect=still_on_it):
            ok, remove, _ = self._run(section, timeout=30)
        self.assertTrue(ok)
        self.assertEqual(section.full_scans, 0)
        remove.assert_called_once_with('Spider-Man', OLD, None)

    def test_no_full_scan_in_direct_mount_mode(self):
        pf = _plex_functions()
        section = _FakeSection([_movie(OLD)], locations=['/sym/Movies'])
        plex = SimpleNamespace(library=SimpleNamespace(sections=lambda: [section]))
        with patch_in_package(pf.scan_cleanup, 'get_setting', lambda s, k, default=None: 'Plex'):
            self.assertEqual(pf.scan_whole_section(plex, '/sym/Movies/X (2020)'), '')
        self.assertEqual(section.full_scans, 0)


class FullScanLimitTests(_FreshScanState):
    def _plex(self, section):
        return SimpleNamespace(library=SimpleNamespace(sections=lambda: [section]))

    def _symlinked(self, pf):
        return patch_in_package(pf.scan_cleanup, 'get_setting', lambda s, k, default=None: 'Symlinked/Local')

    def test_hourly_limit_survives_a_restart(self):
        # bugas: a restart cleared the limit, so a few minutes later Movies and Shows were both fully scanned again.
        pf = _plex_functions()
        section = _FakeSection([_movie(OLD)], locations=['/sym/Movies'])
        with self._symlinked(pf), mock.patch.object(pf.time, 'time', lambda: 1000):
            self.assertEqual(pf.scan_whole_section(self._plex(section), '/sym/Movies/X (2020)'), 'Movies')
        self._forget()
        with self._symlinked(pf), mock.patch.object(pf.time, 'time', lambda: 1600):
            self.assertEqual(pf.scan_whole_section(self._plex(section), '/sym/Movies/Y (2021)'), 'Movies')
        self.assertEqual(section.full_scans, 1)
        with self._symlinked(pf), mock.patch.object(pf.time, 'time', lambda: 1000 + 3601):
            pf.scan_whole_section(self._plex(section), '/sym/Movies/Y (2021)')
        self.assertEqual(section.full_scans, 2)

    def test_one_full_scan_per_file_even_after_a_restart(self):
        # bugas: files Plex never takes asked for a full scan on each of their 10 checks.
        pf = _plex_functions()
        section = _FakeSection([_movie(OLD)], locations=['/sym/Movies'])
        clock = {'t': 1000}
        with self._symlinked(pf), mock.patch.object(pf.time, 'time', lambda: clock['t']):
            self.assertEqual(pf.scan_whole_section_once_for_file(self._plex(section), OLD), 'Movies')
            clock['t'] += 2 * 3600
            self.assertEqual(pf.scan_whole_section_once_for_file(self._plex(section), OLD), '')  # folder scan instead
            self._forget()
            self.assertEqual(pf.scan_whole_section_once_for_file(self._plex(section), OLD), '')
            self.assertEqual(pf.scan_whole_section_once_for_file(self._plex(section), NEW), 'Movies')  # another file
        self.assertEqual(section.full_scans, 2)

    def test_no_full_scan_while_plex_is_busy_or_silent_or_on_the_folder(self):
        # bugas: Kojima's folder waited on a busy Plex for half an hour, then got a full scan; most "missing"
        # files of that check turned up on their own.
        pf = _plex_functions()
        section = _FakeSection([_movie(OLD)], locations=['/sym/Movies'])
        with self._symlinked(pf):
            for busy, following in ((True, False), (None, False), (False, True)):
                with mock.patch.object(pf.scan_recheck, 'plex_busy', return_value=busy), \
                     mock.patch.object(pf.scan_recheck, 'is_following', return_value=following):
                    self.assertEqual(pf.scan_whole_section(self._plex(section), '/sym/Movies/X (2020)'), '')
            self.assertEqual(section.full_scans, 0)
            self.assertEqual(pf.scan_whole_section(self._plex(section), '/sym/Movies/X (2020)'), 'Movies')
        self.assertEqual(section.full_scans, 1)  # the hourly slot wasn't used up while waiting

    def test_slot_taken_meanwhile_means_no_second_full_scan(self):
        pf = _plex_functions()
        section = _FakeSection([_movie(OLD)], locations=['/sym/Movies'])

        def other_caller_scans(folder, check_busy=True):
            pf.scan_cleanup._whole_scans[str(section.key)] = pf.time.time()
            return ''
        with self._symlinked(pf), \
             mock.patch.object(pf.scan_cleanup, '_plex_still_on_it', side_effect=other_caller_scans):
            self.assertEqual(pf.scan_whole_section(self._plex(section), '/sym/Movies/X (2020)'), 'Movies')
        self.assertEqual(section.full_scans, 0)

    def test_new_file_gets_folder_scans_first(self):
        pf = _plex_functions()
        folder = os.path.join(self._tmp.name, 'Movies', 'X (2020)')
        os.makedirs(folder)
        link = os.path.join(folder, 'X.mkv')
        os.symlink('/mnt/X.mkv', link)
        section = _FakeSection([_movie(OLD)], locations=[os.path.join(self._tmp.name, 'Movies')])
        linked = os.lstat(link).st_mtime
        with self._symlinked(pf):
            with mock.patch.object(pf.time, 'time', lambda: linked + 3600):
                self.assertEqual(pf.scan_whole_section_once_for_file(self._plex(section), link), '')
            with mock.patch.object(pf.time, 'time', lambda: linked + 6 * 3600 + 1):
                self.assertEqual(pf.scan_whole_section_once_for_file(self._plex(section), link), 'Movies')
        self.assertEqual(section.full_scans, 1)

    def test_file_inside_the_hour_is_not_marked_done(self):
        # The library's full scan under an hour old may predate the file: it can still get its own later.
        pf = _plex_functions()
        section = _FakeSection([_movie(OLD)], locations=['/sym/Movies'])
        clock = {'t': 1000}
        with self._symlinked(pf), mock.patch.object(pf.time, 'time', lambda: clock['t']):
            pf.scan_whole_section(self._plex(section), '/sym/Movies/X (2020)')
            self.assertEqual(pf.scan_whole_section_once_for_file(self._plex(section), OLD), 'Movies')  # covered
            clock['t'] += 3601
            self.assertEqual(pf.scan_whole_section_once_for_file(self._plex(section), OLD), 'Movies')
        self.assertEqual(section.full_scans, 2)


def _verification():
    _plex_functions()
    import importlib
    return importlib.import_module('utilities.plex_verification')


class VerificationFullScanTests(unittest.TestCase):
    def test_full_scan_for_a_file_uses_the_once_per_file_scan(self):
        pv = _verification()
        seen = []
        with mock.patch('utilities.plex_functions.scan_cleanup._file_management_plex', return_value='plex'), \
             mock.patch('utilities.plex_functions.scan_cleanup.scan_whole_section_once_for_file',
                        side_effect=lambda plex, path, check_busy=True: seen.append((plex, path, check_busy)) or 'Movies'):
            self.assertTrue(pv._full_scan_for('/sym/Movies/X (2020)/X.mkv'))
        self.assertEqual(seen, [('plex', '/sym/Movies/X (2020)/X.mkv', False)])  # busy already checked by the run
        with mock.patch('utilities.plex_functions.scan_cleanup._file_management_plex', return_value=None):
            self.assertFalse(pv._full_scan_for('/sym/Movies/X (2020)/X.mkv'))  # no Plex: the folder scan as before

    idle = True

    def _run_scan(self, recent_only, attempts=3):
        """One verification run where the file is missing from Plex; returns (full scans, folder scans)."""
        pv = _verification()
        path = '/sym/Shows/Ren Faire (2024)/Season 01/Ren Faire - S01E01.mkv'
        row = {'verification_id': 1, 'media_item_id': 7, 'full_path': path, 'verification_attempts': attempts,
               'type': 'episode', 'title': 'Ren Faire', 'season_number': 1, 'episode_number': 1}
        settings = {('File Management', 'plex_url_for_symlink'): 'http://plex:32400',
                    ('File Management', 'plex_token_for_symlink'): 'tok'}
        library = {'movies': [], 'episodes': []}
        with mock.patch.object(pv, 'get_setting', lambda s, k, default=None: settings.get((s, k), default)), \
             mock.patch('database.symlink_verification.get_recent_unverified_files', return_value=[row]), \
             mock.patch('database.symlink_verification.get_unverified_files', return_value=[row]), \
             mock.patch.object(pv, 'sync_run_get_recent_from_plex', return_value=library), \
             mock.patch.object(pv, 'sync_run_get_collected_from_plex', return_value=library), \
             mock.patch.object(pv, 'get_media_item_by_id', return_value={'location_on_disk': path, 'type': 'episode'}), \
             mock.patch.object(pv.os.path, 'exists', return_value=True), \
             mock.patch.object(pv, 'update_verification_attempt', return_value=True), \
             mock.patch.object(pv, 'get_verification_stats', side_effect=Exception('not needed')), \
             mock.patch.object(pv, '_plex_idle', return_value=self.idle), \
             mock.patch.object(pv, '_full_scan_for', return_value=True) as full, \
             mock.patch.object(pv, 'plex_update_item', return_value=True) as folder:
            pv._run_plex_verification_scan(10, recent_only, 10)
        return full.call_count, folder.call_count

    def test_same_file_as_a_link_plex_has(self):
        pv = _verification()
        with tempfile.TemporaryDirectory() as tmp:
            other = os.path.join(tmp, 'Ren Faire - S01E01 - Other - (DMCA).mkv')
            uhd = os.path.join(tmp, 'Ren Faire - S01E01 - 2160p - (DMCA).mkv')
            hd = os.path.join(tmp, 'Ren Faire - S01E01 - 1080p - (MeGusta).mkv')
            os.symlink('/cli_mnt/__all__/DMCA/e1.mkv', other)
            os.symlink('/cli_mnt/__all__/DMCA/e1.mkv', uhd)
            os.symlink('/cli_mnt/__all__/MeGusta/e1.mkv', hd)
            library = {'episodes_index': {os.path.splitext(os.path.basename(other))[0].lower(): ['x']}}
            self.assertEqual(pv._same_file_in_plex(uhd, 'episode', library), os.path.basename(other))
            self.assertIsNone(pv._same_file_in_plex(hd, 'episode', library))  # a different file
            self.assertIsNone(pv._same_file_in_plex(uhd, 'movie', library))  # wrong library
            self.assertIsNone(pv._same_file_in_plex(uhd, 'episode', {'episodes_index': {}}))

    def test_twin_link_counts_as_verified(self):
        pv = _verification()
        with mock.patch.object(pv, '_same_file_in_plex', return_value='twin.mkv'), \
             mock.patch.object(pv, 'mark_file_as_verified', return_value=True) as verified:
            self.assertEqual(self._run_scan(recent_only=False), (0, 0))
        verified.assert_called_once_with(1)

    def test_busy_plex_at_the_start_of_a_run_means_folder_scans_only(self):
        self.idle = False
        self.assertEqual(self._run_scan(recent_only=False), (0, 1))

    def test_recent_run_sends_only_the_folder_scan(self):
        # bugas: the recent run compares against ~100 recently added items per library, so files Plex has looked
        # missing, and every full scan in the log came from it.
        self.assertEqual(self._run_scan(recent_only=True), (0, 1))

    def test_full_run_asks_for_the_full_scan_from_the_second_failure(self):
        self.assertEqual(self._run_scan(recent_only=False), (1, 0))
        self.assertEqual(self._run_scan(recent_only=False, attempts=0), (0, 1))  # 1st failure: the folder scan


if __name__ == '__main__':
    unittest.main()
