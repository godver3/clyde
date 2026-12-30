"""A season pack without the version's preferred audio language no longer hides single
episodes that have it: scrape_with_fallback checks the single episodes too and puts
those with the language first, keeping the packs behind them."""
import unittest
from unittest import mock

import database  # noqa: F401 - app import order
from PTT import parse_title

import queues.scraping_queue as sq_mod
from queues.scraping_queue import ScrapingQueue
from scraper.functions.rank_results import release_has_audio_language


def _result(title):
    parsed = parse_title(title)
    seasons = parsed.get('seasons') or []
    episodes = parsed.get('episodes') or []
    parsed['season_episode_info'] = {'seasons': seasons, 'episodes': episodes,
                                     'season_pack': ','.join(map(str, seasons)) if not episodes else 'N/A'}
    return {'original_title': title, 'title': title, 'magnet': f'magnet:?xt=urn:btih:{"a" * 40}',
            'parsed_info': parsed}


ITEM = {'id': 1, 'imdb_id': 'tt0000001', 'tmdb_id': 1, 'title': 'Some Show', 'year': 2024,
        'type': 'episode', 'version': '1080p', 'season_number': 1, 'episode_number': 1, 'genres': []}

ENGLISH_PACK = 'Some.Show.S01.1080p.WEB-DL.x264'
HINDI_EPISODE = 'Some.Show.S01E01.1080p.WEB-DL.Hindi.x264'
ENGLISH_EPISODE = 'Some.Show.S01E01.1080p.WEB-DL.x264'


class PackPreferredLanguageTest(unittest.TestCase):
    def run_fallback(self, packs, singles, language='hi', penalty=30, original='en', **kwargs):
        qm = mock.Mock()
        qm.generate_identifier.return_value = 'episode_Some Show_S01E01_1080p'
        sq = ScrapingQueue.__new__(ScrapingQueue)
        scrape = mock.Mock(side_effect=lambda *a, **k: ([_result(t) for t in (packs if a[8] else singles)], []))
        versions = {'1080p': {'language_code': language, 'foreign_language_penalty': penalty}}
        with mock.patch.object(sq_mod, 'scrape', scrape), \
             mock.patch.object(sq_mod, 'get_setting', side_effect=lambda s, k, d=None: versions if k == 'versions' else d), \
             mock.patch('utilities.anime_detection.original_language', return_value=original), \
             mock.patch('database.get_media_item_by_id', return_value={}), \
             mock.patch.object(ScrapingQueue, '_note_season_episodes_seen', create=True), \
             mock.patch('scraper.functions.episode_order_mapping.order_mapping', return_value=None), \
             mock.patch('database.database_reading.get_all_season_episode_counts', return_value={}):
            results, _ = sq.scrape_with_fallback(dict(ITEM), True, qm, skip_filter=True, **kwargs)
        return [r['original_title'] for r in results], scrape.call_count

    def test_hindi_episode_goes_ahead_of_english_pack(self):
        got, calls = self.run_fallback([ENGLISH_PACK], [HINDI_EPISODE, ENGLISH_EPISODE])
        self.assertEqual(got, [HINDI_EPISODE, ENGLISH_PACK])
        self.assertEqual(calls, 2)

    def test_pack_kept_when_no_episode_has_the_language(self):
        got, calls = self.run_fallback([ENGLISH_PACK], [ENGLISH_EPISODE])
        self.assertEqual(got, [ENGLISH_PACK])
        self.assertEqual(calls, 2)

    def test_hindi_pack_needs_no_episode_scrape(self):
        pack = 'Some.Show.S01.1080p.WEB-DL.Hindi.x264'
        got, calls = self.run_fallback([pack], [HINDI_EPISODE])
        self.assertEqual(got, [pack])
        self.assertEqual(calls, 1)

    def test_english_version_unchanged(self):
        got, calls = self.run_fallback([ENGLISH_PACK], [HINDI_EPISODE], language='en')
        self.assertEqual((got, calls), ([ENGLISH_PACK], 1))

    def test_language_penalty_off_unchanged(self):
        got, calls = self.run_fallback([ENGLISH_PACK], [HINDI_EPISODE], penalty=0)
        self.assertEqual((got, calls), ([ENGLISH_PACK], 1))

    def test_show_already_in_the_language_unchanged(self):
        got, calls = self.run_fallback([ENGLISH_PACK], [HINDI_EPISODE], original='hi')
        self.assertEqual((got, calls), ([ENGLISH_PACK], 1))

    def test_forced_pack_fallback_skips_the_check(self):
        got, calls = self.run_fallback([ENGLISH_PACK], [HINDI_EPISODE], prefer_language_singles=False)
        self.assertEqual((got, calls), ([ENGLISH_PACK], 1))

    def test_no_pack_still_falls_back_to_episodes(self):
        got, calls = self.run_fallback([], [ENGLISH_EPISODE])
        self.assertEqual((got, calls), ([ENGLISH_EPISODE], 2))


class ReleaseHasAudioLanguageTest(unittest.TestCase):
    def test_tags(self):
        self.assertTrue(release_has_audio_language(_result('Show.S01.1080p.WEB-DL.Hindi-English.x264'), 'hi'))
        self.assertFalse(release_has_audio_language(_result(ENGLISH_PACK), 'hi'))
        # A subtitle tag isn't audio.
        self.assertFalse(release_has_audio_language(_result('Show.S01.1080p.WEB-DL.ESub.x264'), 'en'))
        self.assertFalse(release_has_audio_language(_result(HINDI_EPISODE), None))


if __name__ == '__main__':
    unittest.main()
