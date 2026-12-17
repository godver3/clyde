"""'Terrace House: Tokyo 2019–2020' (TMDB title with an en dash): the dash was
dropped by normalize_title, so the query read 'tokyo.20192020', a title number
no release has, and every release scored 0.45 (poison_dagger47, 12-16)."""
import unittest
from unittest import mock
from unittest.mock import Mock

from PTT import parse_title

from scraper.functions.common import detect_season_episode_info
from scraper.functions.filter_results import filter_results
from scraper.functions.similarity_checks import normalize_title


def _run(query, release, threshold=0.85):
    p = parse_title(release)
    se = {'seasons': p.get('seasons', []), 'episodes': p.get('episodes', [])}
    result = {
        'title': release, 'original_title': release, 'size': 1.2, 'scraper_type': 'Generic', 'scraper_instance': 't',
        'additional_metadata': {'filename': release, 'bingeGroup': None},
        'parsed_info': {'title': p.get('title'), 'original_title': release, 'year': p.get('year'),
                        'resolution': '1080p', **se, 'season_episode_info': detect_season_episode_info(se)},
    }
    direct_api = Mock()
    direct_api.get_show_aliases.return_value = ({}, None)
    direct_api.get_show_metadata.return_value = ({}, None)
    version = {'resolution_wanted': '<=', 'max_resolution': '1080p', 'min_size_gb': 0.0, 'max_size_gb': 100.0,
               'filter_in': [], 'filter_out': [], 'enable_hdr': False, 'similarity_threshold': threshold,
               'min_bitrate_mbps': 0.0, 'max_bitrate_mbps': 1000.0}
    with mock.patch('database.database_reading.get_season_year', return_value=2019):
        kept, _ = filter_results(
            results=[result], tmdb_id='1', title=query, year=2019, content_type='episode', season=1, episode=1,
            multi=False, version_settings=version, runtime=40, episode_count=46, season_episode_counts={1: 46},
            genres=['reality'], matching_aliases=[], imdb_id='tt1', direct_api=direct_api)
    return kept


class YearRangeTitleTests(unittest.TestCase):
    def test_unicode_dashes_normalize_like_a_hyphen(self):
        for dash in '‐‑‒–—―−':
            self.assertEqual(normalize_title(f'Tokyo 2019{dash}2020'), normalize_title('Tokyo 2019-2020'))
        self.assertEqual(normalize_title('Spider–Man'), 'spider-man')

    def test_en_dash_title_keeps_releases_from_the_log(self):
        for release in ('Terrace.House.Tokyo.2019-2020.S01E01.1080p.WEB.x264-WEBTUBE.mkv',
                        'Terrace House Tokyo 2019-2020 S01E01 WEB x264-WEBTUBE'):
            self.assertEqual(len(_run('Terrace House: Tokyo 2019–2020', release)), 1, release)

    def test_release_without_the_year_range_kept(self):
        self.assertEqual(len(_run('Terrace House: Tokyo 2019–2020',
                                  'Terrace.House.Tokyo.S01E01.1080p.NF.WEB-DL.DDP2.0.x264-GRP')), 1)

    def test_other_show_still_rejected(self):
        self.assertEqual(_run('Terrace House: Tokyo 2019–2020',
                              'Terrace.House.Opening.New.Doors.S01E01.1080p.NF.WEB-DL.x264-GRP'), [])


class SearchQueryDashTests(unittest.TestCase):
    """Text searches sent the en dash; indexers that match words literally
    found nothing for 'Terrace House Tokyo 2019–2020'."""

    def test_newznab_text_search_uses_a_hyphen(self):
        from scraper.newznab import _text_search_title
        self.assertEqual(_text_search_title('Terrace House: Tokyo 2019\u20132020'), 'Terrace House: Tokyo 2019-2020')

    def test_jackett_query_uses_a_hyphen(self):
        from scraper.jackett import rename_special_characters
        self.assertNotIn('\u2013', rename_special_characters('Terrace House: Tokyo 2019\u20132020'))
        self.assertIn('2019-2020', rename_special_characters('Terrace House: Tokyo 2019\u20132020'))


if __name__ == '__main__':
    unittest.main()
