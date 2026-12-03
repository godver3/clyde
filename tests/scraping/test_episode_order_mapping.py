"""Shows set to another episode order read release names in aired numbering.

Releases use TVDB's aired S/E. One Piece's DVD S15E01 is aired S13E41, and a
release named "S15E01" is aired S15E01, a different episode, so it must not
be taken for DVD S15E01. scraper/functions/episode_order_mapping.py joins the
two numberings by episode ID (then absolute); the scraper searches and filters
single episodes by the aired S/E, and the filter and matcher read aired season
packs and files through the mapping.

Here aired order has two seasons of 4 (absolute 1-8) and the show's "DVD"
order has seasons of 3, 3 and 2.
"""
import gzip
import importlib
import json
import os
import sys
import unittest
from unittest import mock
from unittest.mock import Mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import database  # noqa: F401  -- importing queues.media_matcher first is circular
from queues import media_matcher as mm
from scraper.functions import episode_order_mapping as eom
from scraper.functions.common import detect_season_episode_info
from scraper.functions.filter_results import filter_results

AIRED_COUNTS = {1: 4, 2: 4}
ORDER_COUNTS = {1: 3, 2: 3, 3: 2}


def _seasons(counts, with_ids=True):
    out, n = {0: {'episodes': {1: {'tvdb_id': 'sp1'}}}}, 0
    for s in sorted(counts):
        eps = {}
        for e in range(1, counts[s] + 1):
            n += 1
            eps[e] = {'absolute': n, **({'tvdb_id': f'ep{n}'} if with_ids else {})}
        out[s] = {'episodes': eps}
    return out


MAPPING = eom.OrderMapping(_seasons(ORDER_COUNTS), _seasons(AIRED_COUNTS))


def _real_parse_title():
    # Other tests may leave a stub PTT in sys.modules; this test needs the real parser.
    saved = sys.modules.pop('PTT', None)
    try:
        return importlib.import_module('PTT').parse_title
    finally:
        if saved is not None:
            sys.modules['PTT'] = saved


class OrderMappingTests(unittest.TestCase):
    def test_positions(self):
        self.assertEqual(MAPPING.aired_of(2, 1), (1, 4))
        self.assertEqual(MAPPING.aired_of(3, 2), (2, 4))
        self.assertEqual(MAPPING.order_of(1, 4), (2, 1))
        self.assertIsNone(MAPPING.order_of(3, 1))      # aired has no S03
        self.assertIsNone(MAPPING.order_of(1, 422))

    def test_joined_by_absolute_without_ids(self):
        mapping = eom.OrderMapping(_seasons(ORDER_COUNTS, with_ids=False), _seasons(AIRED_COUNTS, with_ids=False))
        self.assertEqual(mapping.aired_of(2, 1), (1, 4))

    def test_seasons_held(self):
        self.assertEqual(MAPPING.order_seasons_held(MAPPING.aired_positions([1])), [1])
        self.assertEqual(MAPPING.order_seasons_held(MAPPING.aired_positions([1, 2])), [1, 2, 3])
        self.assertEqual(MAPPING.order_seasons_held(MAPPING.aired_positions([2])), [3])
        self.assertEqual(MAPPING.aired_positions([1], [2, 3]), {(1, 2), (1, 3)})

    def test_default_order_has_no_mapping(self):
        eom.clear_order_mapping_cache()
        with mock.patch('cli_battery.app.episode_order.show_episode_order', return_value=None):
            self.assertIsNone(eom.order_mapping('tt0000002'))
        eom.clear_order_mapping_cache()

    def test_order_read_once_per_minute(self):
        eom.clear_order_mapping_cache()
        with mock.patch('cli_battery.app.episode_order.show_episode_order', return_value='tvdb:dvd') as order, \
                mock.patch('cli_battery.app.episode_order.fetch_seasons_for_order',
                           side_effect=lambda imdb, o: _seasons(AIRED_COUNTS if o == 'default' else ORDER_COUNTS)) as fetch:
            for _ in range(3):
                self.assertEqual(eom.order_mapping('tt0000003').aired_of(2, 1), (1, 4))
        self.assertEqual(order.call_count, 1)
        self.assertEqual(fetch.call_count, 2)
        eom.clear_order_mapping_cache()


class FilterSeasonPackTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(eom, 'order_mapping', return_value=MAPPING)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, title, season, genres=('drama',)):
        ptt = _real_parse_title()(title)
        parsed = {'seasons': ptt.get('seasons', []), 'episodes': ptt.get('episodes', [])}
        result = {
            'title': title, 'original_title': title, 'size': 10.0,
            'scraper_type': 'Generic', 'scraper_instance': 'test',
            'additional_metadata': {'filename': title, 'bingeGroup': None},
            'parsed_info': dict(ptt, title='Show', original_title=title,
                                season_episode_info=detect_season_episode_info(parsed)),
        }
        direct_api = Mock()
        direct_api.get_show_aliases.return_value = ({}, None)
        direct_api.get_show_metadata.return_value = ({}, None)
        direct_api.get_show_seasons.return_value = ({s: {'episode_count': c} for s, c in ORDER_COUNTS.items()}, None)
        version = {
            'resolution_wanted': '<=', 'max_resolution': '1080p', 'min_size_gb': 0.0,
            'max_size_gb': 100.0, 'filter_in': [], 'filter_out': [], 'enable_hdr': False,
            'similarity_threshold': 0.8, 'min_bitrate_mbps': 0.0, 'max_bitrate_mbps': 1000.0,
        }
        kept, _ = filter_results(
            results=[result], tmdb_id='1', title='Show', year=2004, content_type='episode',
            season=season, episode=None, multi=True, version_settings=version, runtime=24,
            episode_count=ORDER_COUNTS[season], season_episode_counts=dict(ORDER_COUNTS), genres=list(genres),
            matching_aliases=['Show'], imdb_id='tt0000001', direct_api=direct_api)
        return kept, result.get('filter_reason')

    def test_aired_pack_holding_the_season_kept(self):
        kept, _ = self._run('Show S01 1080p WEB-DL', 1)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]['num_episodes_in_pack_calculated'], 4)

    def test_same_season_number_but_other_episodes_rejected(self):
        # Aired S02 is absolute 5-8; the show's season 2 is 4-6
        kept, reason = self._run('Show S02 1080p WEB-DL', 2)
        self.assertEqual(kept, [])
        self.assertIn("don't hold all of season 2", reason)

    def test_multi_season_pack_holding_the_season(self):
        kept, _ = self._run('Show S01-S02 1080p WEB-DL', 2)
        self.assertEqual(len(kept), 1)


class MatcherTests(unittest.TestCase):
    FILES = [f'/Show.Pack/Show.S{s:02d}E{e:02d}.1080p.WEB.mkv' for s in (1, 2) for e in range(1, 5)]

    def setUp(self):
        for p in (mock.patch.object(eom, 'order_mapping', return_value=MAPPING),
                  mock.patch.object(mm, 'parse_title', _real_parse_title())):
            p.start()
            self.addCleanup(p.stop)
        self.m = mm.MediaMatcher()
        self.parsed = [p for p in (self.m._parse_file_info({'path': f, 'bytes': 1}) for f in self.FILES) if p]

    def _item(self, season, episode, item_id=None):
        return {'id': item_id, 'type': 'episode', 'title': 'Show', 'series_title': 'Show', 'imdb_id': 'tt0000001',
                'season_number': season, 'episode_number': episode, 'genres': '["drama"]', 'tmdb_id': '1',
                'version': '1080p'}

    def test_files_read_in_aired_numbering(self):
        with mock.patch('utilities.settings.get_setting', return_value='Symlinked/Local'):
            self.assertIn('S01E04', self.m.find_best_match_from_parsed(self.parsed, self._item(2, 1))[0])
            self.assertIn('S02E04', self.m.find_best_match_from_parsed(self.parsed, self._item(3, 2))[0])
            self.assertIn('S01E01', self.m.find_best_match_from_parsed(self.parsed, self._item(1, 1))[0])

    def test_related_items(self):
        wanted = [self._item(s, e, s * 10 + e) for s, n in ORDER_COUNTS.items() for e in range(1, n + 1)]
        with mock.patch('utilities.settings.get_setting', return_value=True):
            related = self.m.find_related_items(self.parsed, [], wanted, self._item(1, 1, 0),
                                                torrent_title='Show S01-S02 1080p')
        got = {(i['season_number'], i['episode_number']): f for i, f in related}
        # S02E01-03 are other episodes in the show's own order, and untitled
        self.assertEqual(sorted(got), [(1, 1), (1, 2), (1, 3), (2, 1), (3, 2)])
        for (s, e), filename in got.items():
            aired = MAPPING.aired_of(s, e)
            self.assertIn(f'S{aired[0]:02d}E{aired[1]:02d}', filename)


def _titled(counts):
    seasons = _seasons(counts)
    for s_data in (v for k, v in seasons.items() if k):
        for ep in s_data['episodes'].values():
            ep['title'] = f"Adventure Number {'One Two Three Four Five Six Seven Eight'.split()[ep['absolute'] - 1]}"
    return seasons


class ConflictTests(unittest.TestCase):
    """Aired S02E01 is the show's S02E02; a DVD-numbered "S02E01" is S02E01."""

    def setUp(self):
        self.m = eom.OrderMapping(_titled(ORDER_COUNTS), _titled(AIRED_COUNTS))

    def test_untitled_ambiguous_numbers_rejected(self):
        self.assertIn('different episode', self.m.conflict('Show.S02E01.1080p.WEB', [2], [1], (2, 2)))

    def test_title_decides(self):
        self.assertIsNone(self.m.conflict('Show.S02E01.Adventure.Number.Five.1080p', [2], [1], (2, 2)))
        self.assertIn('title', self.m.conflict('Show.S02E01.Adventure.Number.Four.1080p', [2], [1], (2, 2)))

    def test_numbers_only_one_numbering_has_kept(self):
        self.assertIsNone(self.m.conflict('Show.S01E04.1080p.WEB', [1], [4], (2, 1)))
        self.assertIsNone(self.m.conflict('Show.S01E02.1080p.WEB', [1], [2], (1, 2)))

    def test_packs(self):
        self.assertIn('Season(s) [2]', self.m.conflict('Show.S02.1080p', [2], [], (3, None)))
        self.assertIsNone(self.m.conflict('Show.S01-S02.1080p', [1, 2], [], (2, None)))
        self.assertIsNone(self.m.conflict('Show.Complete', [], [], (3, None)))

    def test_joined_by_unique_title(self):
        order, aired = _titled(ORDER_COUNTS), _titled(AIRED_COUNTS)
        for seasons in (order, aired):
            for s_data in seasons.values():
                for ep in s_data['episodes'].values():
                    ep.pop('tvdb_id', None)
                    ep.pop('absolute', None)
        self.assertEqual(eom.OrderMapping(order, aired).aired_of(2, 1), (1, 4))

    def test_split_conflicting(self):
        def result(name, seasons, episodes):
            return {'original_title': name, 'parsed_info': {'seasons': seasons, 'episodes': episodes}}
        kept, rejected = self.m.split_conflicting([
            result('Show.S02E01.1080p', [2], [1]), result('[Group] Show - 05', [], [5]),
            result('Show S02E01 (05) 1080p', [2], [1])], (2, 2))
        self.assertEqual([r['original_title'] for r in kept], ['[Group] Show - 05', 'Show S02E01 (05) 1080p'])
        self.assertIn('different episode', rejected[0]['filter_reason'])


class EpisodeTitleTests(unittest.TestCase):
    """Firefly's releases are DVD-numbered; TVDB's aired S01E06 is "Shindig"."""

    TITLES = eom.EpisodeTitles([((1, 3), 'Our Mrs. Reynolds'), ((1, 5), 'Out of Gas'), ((1, 6), 'Shindig'),
                                ((1, 8), 'Winter Falls'), ((1, 9), 'Winter Falls (2)'), ((1, 10), 'Firefly Serenity')],
                               ['Firefly Serenity Show'])

    @staticmethod
    def _result(name, episodes):
        return {'original_title': name, 'parsed_info': {'seasons': [1], 'episodes': episodes}}

    def test_other_episodes_title_rejected(self):
        names = [('Firefly.S01E06.Our.Mrs.Reynolds.1080p', [6]), ('Firefly.S01E06.Shindig.1080p', [6]),
                 ('Firefly.S01E06.1080p.BluRay', [6]), ('Firefly.S01.Our.Mrs.Reynolds.1080p', []),
                 ('Firefly S01E06 Firefly Serenity 1080p', [6])]
        kept, rejected = eom.split_by_title([self._result(*n) for n in names], self.TITLES, (1, 6))
        self.assertEqual([r['original_title'] for r in rejected], [names[0][0]])
        self.assertIn('S1E3', rejected[0]['filter_reason'])
        self.assertEqual(len(kept), 4)

    def test_two_parters_not_rejected(self):
        for name, wanted in (('Show.S01E09.Winter.Falls.Part.2.1080p', (1, 9)), ('Show.S01E08.Winter.Falls.2.1080p', (1, 8))):
            self.assertIsNone(self.TITLES.other_episode(name, wanted))

    def test_wanted_title_first_without_touching_the_rest(self):
        names = ['Show.S01E05.2160p', 'Show.S01E05.1080p', 'Show.S01E05.Out.of.Gas.1080p', 'Show.S01E05.Out.of.Gas.720p']
        got = eom.titled_first([self._result(n, [5]) for n in names], self.TITLES, (1, 5))
        self.assertEqual([r['original_title'] for r in got], [names[2], names[3], names[0], names[1]])

    def test_wanted_title_that_says_the_other_one_in_full(self):
        for wanted, other, name, rejected in (
            ('Day 6: 5:00 P.M. - 6:00 P.M.', '5:00 P.M. - 6:00 P.M.', '24_S06E12_5_00_P_M-6_00_P_M_1080p_WEB-DL', False),
            ('China Reunion', 'The Reunion', 'Survivor.S06E12.The.Reunion.x264', False),
            ('Lyle Lovett & His Large Band', 'Lyle Lovett and His Large Band',
             'Austin.City.Limits.S06E12.Lyle.Lovett.and.His.Large.Band.1080p', False),
            # The same words in another order are another episode
            ('Stewie Kills Lois', 'Lois Kills Stewie', 'Family.Guy.S06E12.Lois.Kills.Stewie.1080p', True),
        ):
            with self.subTest(name):
                titles = eom.EpisodeTitles([((6, 12), wanted), ((1, 18), other)])
                self.assertEqual(titles.other_episode(name, (6, 12)), (1, 18) if rejected else None)

    def test_short_titles_count_only_on_their_own(self):
        titles = eom.EpisodeTitles([((1, 6), 'Shindig'), ((1, 7), 'Jaynestown'), ((1, 8), 'Final'), ((2, 4), 'Nominations')])
        for name, expected in (('Firefly.S01E06.Jaynestown.1080p.BluRay', (1, 7)),
                               ('Firefly.S01E06.Jaynestown', (1, 7)),
                               ('Firefly.S01E06.Shindig.1080p', None),
                               ('Firefly.S01E06.The.Road.to.Jaynestown.1080p', None),   # part of a longer title
                               ('Firefly.S01E06.Final.1080p', None),                    # a release tag too
                               ('Firefly.S01E06.Nominations.1080p', None)):             # another season's
            with self.subTest(name):
                self.assertEqual(titles.other_episode(name, (1, 6)), expected)

    def test_wanted_title_spelled_differently_and_one_word_titles(self):
        titles = eom.EpisodeTitles([((1, 14), 'The Reunion'), ((2, 15), 'The Most Deserving'), ((2, 14), 'Enough Is Enough'),
                                    ((8, 16), 'The Sole Surviving All-Star'), ((8, 17), 'All-Stars Reunion'),
                                    ((11, 13), 'Lois Kills Stewie'), ((11, 14), 'Thunder Storms & Sacrifice'),
                                    ((11, 15), 'Stewie Kills Lois')])
        for name, wanted, expected in (
                ('S02E15-The Reunion.avi', (2, 15), None),                        # one real word, another season's
                ('S11E14-Thunder Storm & Sacrifice + The Reunion.avi', (11, 14), None),
                ('Survivor.S08E17.the.sole.surviving.all-star.and.reunion.DVDRIP', (8, 17), None),
                ('S11E15-Lois Kills Stewie.avi', (11, 15), (11, 13)),             # same words, other order
                ('S02E15-Enough Is Enough.avi', (2, 15), (2, 14))):
            with self.subTest(name):
                self.assertEqual(titles.other_episode(name, wanted), expected)


class RealReleaseTests(unittest.TestCase):
    """Real release names whose episode is known (12-03): how many the aired
    reading gets wrong, and how many of those the check lets through. Most are
    known by their title, so the honest number is the one with titles hidden."""

    # imdb: (wrong by aired numbers alone, wrong kept with titles hidden)
    EXPECTED = {'tt1409055': (14, 1), 'tt0168366': (37, 0), 'tt0303461': (87, 0), 'tt0149460': (16, 1)}

    def test_wrong_episodes_rejected(self):
        fixtures = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                'fixtures', 'release_numbering')
        for imdb, (aired_wrong, hidden_wrong) in self.EXPECTED.items():
            with self.subTest(imdb), gzip.open(os.path.join(fixtures, f'{imdb}.json.gz'), 'rt') as f:
                fx = json.load(f)
                m = eom.OrderMapping(fx['numberings'][fx['order']], fx['numberings']['tvdb:official'])
                wrong = []
                for r in fx['releases']:
                    seasons, episodes = r['parsed'].get('seasons') or [], r['parsed'].get('episodes') or []
                    if 'truth' not in r or not r.get('truth_own') or len(seasons) != 1 or len(episodes) != 1:
                        continue
                    got = m.order_of(seasons[0], episodes[0])
                    if got and got != tuple(r['truth_own']):
                        wrong.append((r['name'], seasons, episodes, got))
                self.assertEqual(len(wrong), aired_wrong)
                self.assertEqual([w for w in wrong if m.conflict(*w) is None], [])
                with mock.patch.object(m, 'episodes_titled', return_value=set()):
                    self.assertLessEqual(len([w for w in wrong if m.conflict(*w) is None]), hidden_wrong)


if __name__ == '__main__':
    unittest.main()
