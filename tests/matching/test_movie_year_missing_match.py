"""A file or item without a year still title-matches in a multi-movie pack.

_is_acceptable_year_mismatch used to return False when either year was
missing, so a pack of year-less filenames never title-matched and
find_best_match_from_parsed fell back to the largest file (wrong film).
"""
import os
import unittest

import database  # noqa: F401  -- importing queues.media_matcher first is circular
from queues import media_matcher as mm


def _file(path, bytes_, title, year):
    return {
        'path': path,
        'bytes': bytes_,
        'parsed_info': {'title': title, 'year': year, 'original_filename': os.path.basename(path)},
    }


class TestMovieYearMissing(unittest.TestCase):
    def setUp(self):
        self.matcher = mm.MediaMatcher()

    def test_year_helper(self):
        ok = self.matcher._is_acceptable_year_mismatch
        self.assertTrue(ok({'year': 2018}, {'year': None}))
        self.assertTrue(ok({'year': None}, {'year': 2018}))
        self.assertTrue(ok({}, {}))
        self.assertTrue(ok({'year': 2018}, {'year': 2019}))
        self.assertTrue(ok({'year': '2018'}, {'year': '2017'}))
        self.assertFalse(ok({'year': 2018}, {'year': 2020}))

    def test_match_movie_without_file_year(self):
        item = {'type': 'movie', 'title': 'The Great Heist', 'year': 2018}
        parsed = {'title': 'The Great Heist', 'year': None}
        self.assertTrue(self.matcher.match_movie(parsed, item, 'The.Great.Heist.mkv'))

    def test_match_movie_still_rejects_wrong_title_or_far_year(self):
        item = {'type': 'movie', 'title': 'The Great Heist', 'year': 2018}
        self.assertFalse(self.matcher.match_movie({'title': 'Midnight Express'}, item, 'x.mkv'))
        self.assertFalse(self.matcher.match_movie({'title': 'The Great Heist', 'year': 2005}, item, 'x.mkv'))

    def test_two_movie_pack_without_years_picks_requested_not_largest(self):
        item = {'type': 'movie', 'title': 'The Great Heist', 'year': 2018}
        parsed_files = [
            _file('/pack/The.Great.Heist.1080p.mkv', 4_000_000_000, 'The Great Heist', None),
            _file('/pack/Midnight.Express.1080p.mkv', 9_000_000_000, 'Midnight Express', None),
        ]
        result = self.matcher.find_best_match_from_parsed(parsed_files, item)
        self.assertIsNotNone(result)
        self.assertEqual(result[0], 'The.Great.Heist.1080p.mkv')

    def test_item_without_year_still_title_matches(self):
        item = {'type': 'movie', 'title': 'The Great Heist'}
        parsed_files = [
            _file('/pack/Midnight.Express.2020.mkv', 9_000_000_000, 'Midnight Express', 2020),
            _file('/pack/The.Great.Heist.2018.mkv', 4_000_000_000, 'The Great Heist', 2018),
        ]
        result = self.matcher.find_best_match_from_parsed(parsed_files, item)
        self.assertEqual(result[0], 'The.Great.Heist.2018.mkv')


if __name__ == '__main__':
    unittest.main()
