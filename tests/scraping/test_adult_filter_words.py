"""The adult filter matches whole words, not substrings.

'Hustlers' (hustler), 'Vivid', 'Fling' and 'Skinkicker' (kink) were rejected
as adult content because the terms were matched anywhere in the title.
"""
import unittest
from unittest import mock

from PTT import parse_title

import database  # noqa: F401  (app import order)

VERSION = {"similarity_threshold": 0.5, "max_resolution": "1080p", "resolution_wanted": "<=",
           "min_size_gb": 0.01, "max_size_gb": None}


def _passes(title, query):
    import importlib
    fr = importlib.import_module('scraper.functions.filter_results')
    r = {"title": title, "original_title": title, "size": 2.0, "parsed_info": parse_title(title),
         "scraper_type": "Torrentio", "scraper_instance": "Torrentio_1", "magnet": "magnet:?xt=urn:btih:" + "a" * 40}
    real_get = fr.get_setting

    def fake_get(section, key=None, default=None):
        if (section, key) == ('Scraping', 'disable_adult'):
            return True
        return real_get(section, key, default)

    with mock.patch.object(fr, 'get_setting', side_effect=fake_get):
        passed, _ = fr.filter_results([r], "1", query, 2019, "movie", None, None, False, VERSION, 110, 1, {},
                                      ["Drama"], imdb_id="tt1")
    return bool(passed), r.get('filter_reason')


class AdultFilterWords(unittest.TestCase):
    def test_normal_titles_containing_terms_pass(self):
        for title, query in (("Hustlers.2019.1080p.BluRay.x264-GRP", "Hustlers"),
                             ("Flinger.2019.1080p.WEB.x264-GRP", "Flinger"),
                             # a term that is a word of the searched title doesn't count
                             ("Vivid.Dreams.2019.1080p.WEB.x264-GRP", "Vivid Dreams"),
                             ("Fling.2019.1080p.WEB.x264-GRP", "Fling")):
            with self.subTest(title=title):
                ok, reason = _passes(title, query)
                self.assertNotEqual(reason, "Adult content filtered", title)

    def test_real_adult_releases_still_blocked(self):
        for title in ("Some.Movie.2019.Brazzers.1080p", "Some_Movie_2019_XXX_1080p", "Some.Movie.2019.Vivid.1080p"):
            with self.subTest(title=title):
                ok, reason = _passes(title, "Some Movie")
                self.assertFalse(ok)
                self.assertEqual(reason, "Adult content filtered")


if __name__ == '__main__':
    unittest.main()
