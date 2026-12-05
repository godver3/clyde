"""Issue #632: anime season packs and absolute-numbered episodes on Newznab.

The Disastrous Life of Saiki K. S1 was blacklisted though full BD packs
("[Arukoru] ... Season 1 [1080p ...]") and absolute-numbered episodes
("[Moozzi2] Saiki Kusuo no Sainan-07 [BD ...]") were on the indexers: every
text search was "<title> S01" or "<title> S01E07", which matches neither.
"""
import unittest
from unittest import mock

import database  # noqa: F401  (app import order: avoids a debrid<->database import cycle)

_ITEM = ('<item><title>{title}</title><guid>{guid}</guid>'
         '<enclosure url="http://x/{guid}.nzb" length="1073741824"/></item>')
_RSS = ('<?xml version="1.0"?><rss xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">'
        '<channel>{items}</channel></rss>')


def _rss(*titles):
    return _RSS.format(items=''.join(_ITEM.format(title=t, guid=t) for t in titles))


class ParamsTests(unittest.TestCase):
    def test_pack_search_also_asks_for_season_word(self):
        from scraper.newznab import _build_params_list
        params = _build_params_list('k', '6354518', 'The Disastrous Life of Saiki K.', 2016, 'episode', 1, None, True)
        self.assertEqual(['The Disastrous Life of Saiki K. S01', 'The Disastrous Life of Saiki K. Season 1'],
                         [p['q'] for p in params if p.get('t') == 'search'])

    def test_episode_search_unchanged(self):
        from scraper.newznab import _build_params_list
        params = _build_params_list('k', '6354518', 'Show', 2016, 'episode', 1, 7, False)
        self.assertEqual(['Show S01E07'], [p['q'] for p in params if p.get('t') == 'search'])

    def test_absolute_query_only_for_anime_episodes(self):
        from scraper.newznab import _absolute_episode_params
        fmt = {'regular': 'S01E07', 'absolute': '7', 'combined': 'S01E7'}
        self.assertEqual([p['q'] for p in _absolute_episode_params('k', 'Saiki Kusuo no Sainan', 'episode', fmt, False)],
                         ['Saiki Kusuo no Sainan 07'])
        self.assertEqual(_absolute_episode_params('k', 'Show', 'episode', {'absolute': '125'}, False)[0]['q'],
                         'Show 125')
        self.assertEqual(_absolute_episode_params('k', 'Show', 'episode', None, False), [])     # not anime
        self.assertEqual(_absolute_episode_params('k', 'Show', 'episode', fmt, True), [])       # pack search
        self.assertEqual(_absolute_episode_params('k', 'Show', 'movie', fmt, False), [])
        self.assertEqual(_absolute_episode_params('k', 'Show', 'episode', {'absolute': ''}, False), [])


class ScrapeTests(unittest.TestCase):
    def setUp(self):
        from scraper import newznab
        self.nz = newznab
        self.nz._NZB_CACHE.clear()
        self.nz.clear_season_cache()
        self.nz.reset_search_cooldowns()
        self.addCleanup(self.nz.reset_search_cooldowns)
        self.calls = []
        self.settings = {'url': 'http://idx', 'api_key': 'k'}

    def fake_get(self, url, params=None, timeout=None):
        params = params or {}
        self.calls.append(dict(params))
        q = params.get('q', '')
        if params.get('t') == 'tvsearch' and 'ep' not in params:
            return mock.Mock(status_code=200, text=_rss('Show.S01E01.1080p.WEB-GRP'))
        if q == 'Show 07':
            return mock.Mock(status_code=200, text=_rss('[Moozzi2] Show-07 [BD 1920x1080 x.264 Flac]'))
        if q.endswith('S01'):
            return mock.Mock(status_code=200, text=_rss('Show S01E02 720p HDTV-OTH'))
        return mock.Mock(status_code=200, text=_rss())

    def _scrape(self, **kw):
        with mock.patch.object(self.nz.api, 'get', side_effect=self.fake_get), \
             mock.patch.object(self.nz, '_get_retention_days', return_value=0):
            return self.nz.scrape_newznab_instance('Idx', self.settings, 'tt0000001', 'Show', 2016,
                                                   'episode', season=1, episode=7, **kw)

    def test_anime_episode_searches_its_absolute_number(self):
        out = self._scrape(episode_formats={'regular': 'S01E07', 'absolute': '7', 'combined': 'S01E7'})
        self.assertIn('Show 07', [c.get('q') for c in self.calls])
        self.assertIn('[Moozzi2] Show-07 [BD 1920x1080 x.264 Flac]', [r['title'] for r in out])

    def test_not_anime_no_extra_call(self):
        self._scrape()
        self.assertEqual(len(self.calls), 2)   # ID tvsearch + "Show S01E07"

    def test_absolute_search_runs_when_episode_served_from_prefetch(self):
        with mock.patch.object(self.nz.api, 'get', side_effect=self.fake_get), \
             mock.patch.object(self.nz, '_get_retention_days', return_value=0):
            self.nz.prefetch_season('Idx', self.settings, 'tt0000001', 'Show', 1)
            before = len(self.calls)
            out = self.nz.scrape_newznab_instance('Idx', self.settings, 'tt0000001', 'Show', 2016, 'episode',
                                                  season=1, episode=1, episode_formats={'absolute': '7'})
        self.assertEqual([c.get('q') for c in self.calls[before:]], ['Show 07'])
        self.assertEqual(sorted(r['title'] for r in out),
                         ['Show.S01E01.1080p.WEB-GRP', '[Moozzi2] Show-07 [BD 1920x1080 x.264 Flac]'])


class GluedDashEpisodeTests(unittest.TestCase):
    def test_rewrites_fansub_glued_dash(self):
        from scraper.functions.ptt_parser import convert_glued_dash_episode as c
        self.assertEqual(c('[Moozzi2] Saiki Kusuo no Sainan-07 [BD 1920x1080 x.264 Flac]'),
                         '[Moozzi2] Saiki Kusuo no Sainan - 07 [BD 1920x1080 x.264 Flac]')
        self.assertEqual(c('[Grp] Re-Zero-12v2 (1080p)'), '[Grp] Re-Zero - 12v2 (1080p)')
        self.assertEqual(c('[Grp] Show-107'), '[Grp] Show - 107')

    def test_leaves_other_names_alone(self):
        from scraper.functions.ptt_parser import convert_glued_dash_episode as c
        for name in ('Show.S01E07.1080p.WEB-GRP',           # no [group] tag
                     'Show-07 [1080p]',                      # no [group] tag
                     '[Grp] Spider-Man-2 [1080p]',          # one digit
                     '[Grp] Show-2019 [1080p]',             # a year
                     '[Grp] Show - 07 [1080p]',             # already spaced
                     '[Grp] Show S01 [1080p x265-07]',      # inside the tags
                     '[CyC] R-15 (BD 1920x1080 x264 FLAC)',  # the show is "R-15"
                     '[MrManager] Metal Skin Panic MADOX-01 (1987) - BDRemux',  # an OVA title
                     '[FHD]IPZ-571',                         # a release code
                     '[Thz la]ast-056'):                     # no space after the tag
            self.assertEqual(c(name), name, name)

    def test_parser_reads_the_episode(self):
        from scraper.functions.ptt_parser import parse_with_ptt
        parsed = parse_with_ptt('[Moozzi2] Saiki Kusuo no Sainan-07 [BD 1920x1080 x.264 Flac]')
        self.assertEqual(parsed['episodes'], [7])
        self.assertEqual(parsed['title'], 'Saiki Kusuo no Sainan')


if __name__ == '__main__':
    unittest.main()


class MatcherFileNameTests(unittest.TestCase):
    def test_glued_dash_file_name_parses_its_episode(self):
        from queues.media_matcher import MediaMatcher
        info = MediaMatcher()._parse_file_info(
            {'path': '/[Moozzi2] Saiki Kusuo no Sainan-07 [BD 1920x1080 x.264 Flac].mkv', 'bytes': 900_000_000})
        self.assertEqual(info['parsed_info']['episodes'], [7])
