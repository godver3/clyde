"""Plex's title search doesn't fold dashes. Clyde had "Star Wars: Episode I – The Phantom Menace"
(en dash), Plex "Star Wars: Episode I - The Phantom Menace", so after a Replace the lookup never
found the new file and the old version stayed in Plex as unavailable, and played first."""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from tests.plex.test_replace_plex_media_after_scan import _plex_functions  # noqa: E402

EN_DASH = 'Star Wars: Episode I – The Phantom Menace'
HYPHEN = 'Star Wars: Episode I - The Phantom Menace'
NEW = '/sym/Movies/Star Wars (1999)/Star Wars (1999) - tt0120915 - 1080p - (SARVO).mkv'


class _Media:
    def __init__(self, file):
        self.parts = [SimpleNamespace(file=file)]
        self.deleted = False

    def delete(self):
        self.deleted = True


class _Movie:
    def __init__(self, title, *files):
        self.title = title
        self.media = [_Media(f) for f in files]
        self.guids = []
        self.deleted = False

    def delete(self):
        self.deleted = True


class _Section:
    """Like Plex: case-insensitive substring match on the title, dashes as they are."""
    type, title, key = 'movie', 'Movies', 1

    def __init__(self, *items):
        self.items = list(items)
        self.searches = []

    def search(self, title=None):
        self.searches.append(title)
        return [m for m in self.items if title.lower() in m.title.lower()]


def _plex(section):
    return SimpleNamespace(library=SimpleNamespace(sections=lambda: [section]))


class PlexTitleDashSearchTests(unittest.TestCase):
    def setUp(self):
        self.removal = _plex_functions().removal

    def test_en_dash_title_finds_hyphen_title_in_plex(self):
        movie = _Movie(HYPHEN, NEW)
        section = _Section(movie)
        owner, media = self.removal._find_plex_owner_of_file(_plex(section), EN_DASH, NEW)
        self.assertIs(owner, movie)
        self.assertEqual(section.searches, [EN_DASH, HYPHEN])

    def test_hyphen_title_finds_en_dash_title_in_plex(self):
        movie = _Movie(EN_DASH, NEW)
        owner, _ = self.removal._find_plex_owner_of_file(_plex(_Section(movie)), HYPHEN, NEW)
        self.assertIs(owner, movie)

    def test_file_lookup_still_needs_the_file_name(self):
        other = _Movie('Star Wars: Episode I – The Phantom Menace 3D', '/sym/other.mkv')
        owner, media = self.removal._find_plex_owner_of_file(_plex(_Section(other)), HYPHEN, NEW)
        self.assertIsNone(owner)
        self.assertIsNone(media)

    def test_exact_title_searches_once(self):
        section = _Section(_Movie(HYPHEN, NEW))
        self.removal._find_plex_owner_of_file(_plex(section), HYPHEN, NEW)
        self.assertEqual(section.searches, [HYPHEN])

    def test_whole_item_search_does_not_use_title_parts(self):
        # Without a file name to check, a part of the title ("The Phantom Menace") could hit
        # another movie; whole-item deletes only get the dash-folded retry.
        section = _Section(_Movie('The Phantom Menace', NEW))
        self.assertEqual(self.removal._search_title(section, HYPHEN), [])
        self.assertEqual(section.searches, [HYPHEN])

    def test_title_compare_ignores_dash_kind(self):
        f = self.removal._fold_dashes
        self.assertEqual(f(EN_DASH).lower(), f(HYPHEN).lower())


if __name__ == '__main__':
    unittest.main()
