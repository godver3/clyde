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


def _r(title, seasons=(), episodes=()):
    return {'title': title, 'parsed_info': {'seasons': list(seasons), 'episodes': list(episodes)}}


ABS7 = {'regular': 'S01E07', 'absolute': '7', 'combined': 'S01E7'}


def _packs_allowed(section, key, default=None):
    # NZB season packs on (they default to off), everything else as configured.
    return False if key == 'disable_nzb_season_packs' else default


class FallbackParamsTests(unittest.TestCase):
    """The extra searches run only when the normal ones found nothing of the kind."""

    def fb(self, *args):
        from scraper.newznab import _fallback_params
        return [p['q'] for p in _fallback_params('k', *args)]

    def test_pack_search_without_a_pack_asks_for_season_word(self):
        found = [_r('Saiki K Reawakened S01E01', [1], [1])]
        self.assertEqual(self.fb('The Disastrous Life of Saiki K.', 'episode', 1, None, True, None, found),
                         ['The Disastrous Life of Saiki K. Season 1'])

    def test_pack_found_no_extra_search(self):
        found = [_r('Show S01 1080p', [1], [])]
        self.assertEqual(self.fb('Show', 'episode', 1, None, True, None, found), [])

    def test_pack_of_another_season_does_not_count(self):
        found = [_r('Show S02 1080p', [2], [])]
        self.assertEqual(self.fb('Show', 'episode', 1, None, True, None, found), ['Show Season 1'])

    def test_anime_episode_without_results_asks_for_absolute(self):
        self.assertEqual(self.fb('Saiki Kusuo no Sainan', 'episode', 1, 7, False, ABS7, []),
                         ['Saiki Kusuo no Sainan 07'])
        self.assertEqual(self.fb('Show', 'episode', 3, 5, False, {'absolute': '125'}, []), ['Show 125'])

    def test_anime_episode_found_no_extra_search(self):
        self.assertEqual(self.fb('Show', 'episode', 1, 7, False, ABS7, [_r('Show S01E07', [1], [7])]), [])
        self.assertEqual(self.fb('Show', 'episode', 1, 7, False, ABS7, [_r('[Grp] Show - 07', [], [7])]), [])

    def test_other_episodes_do_not_count(self):
        self.assertEqual(self.fb('Show', 'episode', 1, 7, False, ABS7, [_r('Show S01E06', [1], [6])]),
                         ['Show 07'])

    def test_no_extra_search_otherwise(self):
        self.assertEqual(self.fb('Show', 'episode', 1, 7, False, None, []), [])          # not anime
        self.assertEqual(self.fb('Show', 'movie', None, None, False, ABS7, []), [])
        self.assertEqual(self.fb('Show', 'episode', 1, 7, False, {'absolute': ''}, []), [])

    def test_titles_without_parsed_info_are_parsed(self):
        from scraper.functions import fallback_queries as fq
        self.assertTrue(fq.has_season_pack([{'title': '[Arukoru] Show Season 1 [1080p BD]'}], 1))
        self.assertTrue(fq.has_episode([{'title': '[Moozzi2] Show-07 [BD 1080p]'}], 1, 7, 7))
        self.assertFalse(fq.has_episode([{'title': 'Show S01E06 1080p'}], 1, 7, 7))

    def test_pack_builder_unchanged(self):
        from scraper.newznab import _build_params_list
        params = _build_params_list('k', '6354518', 'Show', 2016, 'episode', 1, None, True)
        self.assertEqual(['Show S01'], [p['q'] for p in params if p.get('t') == 'search'])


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
        self.episode_hits = []

    def fake_get(self, url, params=None, timeout=None):
        params = params or {}
        self.calls.append(dict(params))
        q = params.get('q', '')
        if params.get('t') == 'tvsearch' and 'ep' not in params:
            return mock.Mock(status_code=200, text=_rss('Show.S01E01.1080p.WEB-GRP'))
        if q == 'Show 07':
            return mock.Mock(status_code=200, text=_rss('[Moozzi2] Show-07 [BD 1920x1080 x.264 Flac]'))
        if q == 'Show Season 1':
            return mock.Mock(status_code=200, text=_rss('[Arukoru] Show Season 1 [1080p BD]'))
        if q.endswith('S01'):
            return mock.Mock(status_code=200, text=_rss('Show S01E02 720p HDTV-OTH'))
        if q.endswith('S01E07'):
            return mock.Mock(status_code=200, text=_rss(*self.episode_hits))
        return mock.Mock(status_code=200, text=_rss())

    def _scrape(self, **kw):
        kw.setdefault('season', 1)
        kw.setdefault('episode', 7)
        with mock.patch.object(self.nz.api, 'get', side_effect=self.fake_get), \
             mock.patch.object(self.nz, '_get_retention_days', return_value=0), \
             mock.patch.object(self.nz, 'get_setting', side_effect=_packs_allowed):
            return self.nz.scrape_newznab_instance('Idx', self.settings, 'tt0000001', 'Show', 2016, 'episode', **kw)

    def queries(self):
        return [c.get('q') for c in self.calls if c.get('q')]

    def test_anime_episode_with_nothing_searches_its_absolute_number(self):
        out = self._scrape(episode_formats=ABS7)
        self.assertEqual(self.queries(), ['Show S01E07', 'Show 07'])
        self.assertIn('[Moozzi2] Show-07 [BD 1920x1080 x.264 Flac]', [r['title'] for r in out])

    def test_anime_episode_already_found_costs_nothing_extra(self):
        self.episode_hits = ['Show.S01E07.1080p.WEB-GRP']
        self._scrape(episode_formats=ABS7)
        self.assertEqual(self.queries(), ['Show S01E07'])

    def test_not_anime_no_extra_call(self):
        self._scrape()
        self.assertEqual(len(self.calls), 2)   # ID tvsearch + "Show S01E07"

    def test_pack_search_without_pack_asks_for_season_word(self):
        out = self._scrape(episode=None, multi=True)
        self.assertEqual(self.queries(), ['Show S01', 'Show Season 1'])
        self.assertIn('[Arukoru] Show Season 1 [1080p BD]', [r['title'] for r in out])

    def test_episode_served_from_prefetch_costs_nothing_extra(self):
        with mock.patch.object(self.nz.api, 'get', side_effect=self.fake_get), \
             mock.patch.object(self.nz, '_get_retention_days', return_value=0):
            self.nz.prefetch_season('Idx', self.settings, 'tt0000001', 'Show', 1)
            before = len(self.calls)
            self.nz.scrape_newznab_instance('Idx', self.settings, 'tt0000001', 'Show', 2016, 'episode',
                                            season=1, episode=1, episode_formats={'absolute': '1'})
        self.assertEqual(len(self.calls), before)


class ProwlarrTests(unittest.TestCase):
    def setUp(self):
        from scraper import prowlarr
        self.pr = prowlarr
        self.pr._NZB_CACHE.clear()
        self.calls = []
        self.episode_hits = []

    @staticmethod
    def _item(title):
        return {'title': title, 'guid': title, 'downloadUrl': 'http://x/' + title, 'protocol': 'nzb',
                'size': 1 << 30, 'indexer': 'Geek', 'seeders': 0}

    def fake_get(self, url, headers=None, params=None, timeout=None):
        params = params or {}
        self.calls.append(dict(params))
        q = params.get('query', '')
        data = []
        if q == 'Show 07':
            data = [self._item('[Moozzi2] Show-07 [BD 1920x1080 x.264 Flac]')]
        elif q == 'Show Season 1':
            data = [self._item('[Arukoru] Show Season 1 [1080p BD]')]
        elif q.endswith('S01E07'):
            data = [self._item(t) for t in self.episode_hits]
        return mock.Mock(status_code=200, json=lambda: data, text='[]')

    def _scrape(self, **kw):
        kw.setdefault('season', 1)
        kw.setdefault('episode', 7)
        with mock.patch.object(self.pr.api, 'get', side_effect=self.fake_get):
            return self.pr.scrape_prowlarr_instance('P', {'url': 'http://p', 'api_key': 'k'}, None, 'Show', 2016,
                                                    'episode', **kw)

    def text_calls(self):
        return [(c.get('type'), c.get('query'), c.get('season'), c.get('episode')) for c in self.calls]

    def test_anime_episode_with_nothing_searches_absolute_without_season(self):
        out = self._scrape(episode_formats=ABS7)
        self.assertEqual(self.text_calls(), [('tvsearch', 'Show S01E07', 1, 7), ('search', 'Show 07', None, None)])
        self.assertIn('[Moozzi2] Show-07 [BD 1920x1080 x.264 Flac]', [r['title'] for r in out])

    def test_anime_episode_found_costs_nothing_extra(self):
        self.episode_hits = ['Show.S01E07.1080p.WEB-GRP']
        self._scrape(episode_formats=ABS7)
        self.assertEqual(len(self.calls), 1)

    def test_pack_search_without_pack_asks_for_season_word(self):
        out = self._scrape(episode=None, multi=True)
        self.assertEqual(self.text_calls(), [('tvsearch', 'Show S01', 1, None), ('search', 'Show Season 1', None, None)])
        self.assertIn('[Arukoru] Show Season 1 [1080p BD]', [r['title'] for r in out])

    def test_not_anime_no_extra_call(self):
        self._scrape()
        self.assertEqual(len(self.calls), 1)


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
