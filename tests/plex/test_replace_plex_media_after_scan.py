"""remove_replaced_plex_media_after_scan waits for Plex to scan in the replacement before
removing the old version, so Plex keeps the item (addedAt, watch state) instead of
re-adding the replacement as a brand-new "recently added" item."""
import os
import sys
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


class RemoveReplacedPlexMediaTests(unittest.TestCase):
    def _run(self, section, timeout=30):
        pf = _plex_functions()
        pf.scan_cleanup._whole_scans.clear()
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

    def test_no_full_scan_in_direct_mount_mode(self):
        pf = _plex_functions()
        pf.scan_cleanup._whole_scans.clear()
        section = _FakeSection([_movie(OLD)], locations=['/sym/Movies'])
        plex = SimpleNamespace(library=SimpleNamespace(sections=lambda: [section]))
        with patch_in_package(pf.scan_cleanup, 'get_setting', lambda s, k, default=None: 'Plex'):
            self.assertEqual(pf.scan_whole_section(plex, '/sym/Movies/X (2020)'), '')
        self.assertEqual(section.full_scans, 0)


class VerificationFullScanTests(unittest.TestCase):
    def test_full_scan_for_a_file_uses_its_folder(self):
        _plex_functions()
        import importlib
        pv = importlib.import_module('utilities.plex_verification')
        seen = []
        with mock.patch('utilities.plex_functions.scan_cleanup._file_management_plex', return_value='plex'), \
             mock.patch('utilities.plex_functions.scan_cleanup.scan_whole_section',
                        side_effect=lambda plex, path: seen.append((plex, path)) or 'Movies'):
            self.assertTrue(pv._full_scan_for('/sym/Movies/X (2020)/X.mkv'))
        self.assertEqual(seen, [('plex', '/sym/Movies/X (2020)')])
        with mock.patch('utilities.plex_functions.scan_cleanup._file_management_plex', return_value=None):
            self.assertFalse(pv._full_scan_for('/sym/Movies/X (2020)/X.mkv'))  # no Plex: the folder scan as before


if __name__ == '__main__':
    unittest.main()
