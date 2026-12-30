""""HD Pre" releases are rejected as trash.

"HD Pre" is a P2P tag for a pre-release cinema copy (CAM or telesync). The
parser flags "PreDVD" as trash but reads "HD Pre" as HDTV, so a copy of
The Further Mis-Adventures of Cliff Booth (2026) got through on a default
setup the day it reached cinemas.
"""
import importlib
import unittest
from unittest import mock

from PTT import parse_title

import database  # noqa: F401  (app import order)

VERSION = {"similarity_threshold": 0.5, "max_resolution": "1080p", "resolution_wanted": "<=",
           "min_size_gb": 0.01, "max_size_gb": None}

QUERY = "The Further Mis-Adventures of Cliff Booth"


def _filter(title, query=QUERY, trash_setting=True):
    fr = importlib.import_module('scraper.functions.filter_results')
    r = {"title": title, "original_title": title, "size": 4.0, "parsed_info": parse_title(title),
         "scraper_type": "Torrentio", "scraper_instance": "Torrentio_1", "magnet": "magnet:?xt=urn:btih:" + "a" * 40}
    real_get = fr.get_setting

    def fake_get(section, key=None, default=None):
        if (section, key) == ('Scraping', 'filter_trash_releases'):
            return trash_setting
        return real_get(section, key, default)

    with mock.patch.object(fr, 'get_setting', side_effect=fake_get):
        passed, _ = fr.filter_results([r], "1", query, 2026, "movie", None, None, False, VERSION, 160, 1, {},
                                      ["Comedy"], imdb_id="tt36408401")
    return bool(passed), r.get('filter_reason')


class HdPreTrash(unittest.TestCase):
    def test_hd_pre_releases_rejected(self):
        for title in ("The Further Mis-Adventures of Cliff Booth 2026.1080p.HD Pre.Multi.AAC 2.0.x264",
                      "The Further Mis-Adventures of Cliff Booth 2026 1080p HD Pre Multi AAC 2 0 x264",
                      "The.Further.Mis-Adventures.of.Cliff.Booth.2026.1080p.HDPre.x264",
                      "The.Further.Mis-Adventures.of.Cliff.Booth.2026.1080p.HD-Pre.x264",
                      "The_Further_Mis-Adventures_of_Cliff_Booth_2026_1080p_HD_Pre_x264"):
            with self.subTest(title=title):
                ok, reason = _filter(title)
                self.assertFalse(ok)
                self.assertEqual(reason, "Marked as trash (HD Pre)")

    def test_similar_words_pass(self):
        for title, query in (("Prey.2026.1080p.HD.WEB-DL.x264-GRP", "Prey"),
                             ("The.Premiere.2026.1080p.HD.WEB-DL.x264-GRP", "The Premiere"),
                             ("Pixar.Presents.2026.1080p.HDPresents.WEB-DL.x264-GRP", "Pixar Presents"),
                             ("The.Further.Mis-Adventures.of.Cliff.Booth.2026.1080p.WEB-DL.x264-GRP", QUERY)):
            with self.subTest(title=title):
                ok, reason = _filter(title, query)
                self.assertNotEqual(reason, "Marked as trash (HD Pre)")
                self.assertTrue(ok, reason)

    def test_trash_setting_off_lets_it_through(self):
        ok, reason = _filter("The Further Mis-Adventures of Cliff Booth 2026.1080p.HD Pre.Multi.AAC 2.0.x264")
        self.assertFalse(ok)
        ok, reason = _filter("The Further Mis-Adventures of Cliff Booth 2026.1080p.HD Pre.Multi.AAC 2.0.x264",
                             trash_setting=False)
        self.assertNotEqual(reason, "Marked as trash (HD Pre)")


if __name__ == '__main__':
    unittest.main()
