"""German "Staffel" / Italian "Stagione" releases parse with their season (follow-up to
#623). PTT read none of them: "Show Staffel 2" had no season and kept "Staffel 2" in
the title, "Staffel 1-3" parsed as episodes 1-3, and the -500 no-season/episode ranking
penalty applied to all of them."""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from scraper.functions.file_processing import parse_torrent_info
from scraper.functions.ptt_parser import convert_season_words, parse_title_unwrapped


class SeasonWordTests(unittest.TestCase):
    def test_parsed(self):
        cases = [
            ('Show Staffel 2 GERMAN 720p', [2], []),
            ('Show.Staffel.2.Folge.5.German.720p.WEB', [2], [5]),
            ('Show Staffel 2 Episode 5 German', [2], [5]),
            ('Show Staffel 1-3 German 1080p', [1, 2, 3], []),
            ('Show Staffel 10 German 720p', [10], []),
            ('Show Stagione 2 ITA 720p', [2], []),
            ('Show.Stagione.02.Episodio.05.ITA.720p', [2], [5]),
            ('Show Stagione 1 - 4 ITA', [1, 2, 3, 4], []),
        ]
        for title, seasons, episodes in cases:
            with self.subTest(title=title):
                result = parse_title_unwrapped(title)
                self.assertEqual(result.get('seasons'), seasons)
                self.assertEqual(result.get('episodes'), episodes)
                self.assertEqual(result.get('title'), 'Show')

    def test_scrape_parse_path(self):
        info = parse_torrent_info('Show.Staffel.2.Folge.5.German.720p.WEB')
        self.assertEqual((info['seasons'], info['episodes'], info['title']), ([2], [5], 'Show'))

    def test_left_alone(self):
        for title in ('Star Wars Episodio 1 La minaccia fantasma 1999 1080p',
                      'Die Staffelei 2019 1080p',
                      'Show S02E05 German 720p',
                      'Show Staffel German 720p'):
            with self.subTest(title=title):
                self.assertEqual(convert_season_words(title), title)

    def test_movie_with_lone_episodio_unchanged(self):
        result = parse_title_unwrapped('Star Wars Episodio 1 La minaccia fantasma 1999 1080p')
        self.assertEqual(result.get('seasons'), [])


if __name__ == '__main__':
    unittest.main()
