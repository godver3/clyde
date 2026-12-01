"""Episode releases that parse fine but have no SxxExx in the title must not get the
-500 content-type penalty (issue #623). Repro: with Spanish episode parsing on,
'Dexter Resurreccion [HDTV 720p][Cap.205]' was parsed as S02E05, but the content-type
check only read the original title, found no S/E indicator and scored it 75 against
~590 for normal WEB-DLs. "1x05", "Temporada 2 Capitulo 5" and "Saison 2" had the
same problem without any setting."""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from scraper.functions.ptt_parser import convert_spanish_cap_format, parse_title_unwrapped
from scraper.functions.rank_results import rank_result_key


def _score(title, content_type='episode', season=2, episode=5, **settings):
    version = {'max_resolution': '1080p', 'language_code': 'es'}
    version.update(settings)
    parse_input = convert_spanish_cap_format(title) if settings.get('enable_spanish_episode_parsing') else title
    parsed = parse_title_unwrapped(parse_input)
    parsed['resolution_rank'] = 2
    result = {'title': title, 'original_title': title, 'parsed_info': parsed, 'size': 1.2, 'bitrate': 3000}
    rank_result_key(result, [result], 'Dexter: Resurrection', 2025, season, episode, False, content_type,
                    version, preferred_language='es')
    return result['score_breakdown']


class ParsedEpisodeContentTypeTests(unittest.TestCase):
    def test_spanish_cap_not_penalized(self):
        for title in ('Dexter Resurreccion [HDTV 720p][Cap.205]',
                      'Dexter Resurreccion [HDTV 720p][Cap.201_210]'):
            with self.subTest(title=title):
                score = _score(title, enable_spanish_episode_parsing=True)
                self.assertEqual(score['content_type_score'], 0)

    def test_other_episode_notations_not_penalized(self):
        for title in ('Dexter Resurrection 2x05 720p HDTV',
                      'Dexter Resurreccion Temporada 2 Capitulo 5 720p',
                      'Dexter Resurrection Saison 2 FRENCH 720p',
                      'Dexter Resurrection Staffel 2 Folge 5 German 720p',
                      'Dexter Resurrection Stagione 2 Episodio 5 ITA 720p'):
            with self.subTest(title=title):
                self.assertEqual(_score(title)['content_type_score'], 0)

    def test_no_season_or_episode_still_penalized(self):
        self.assertEqual(_score('Dexter Resurrection 720p HDTV')['content_type_score'], -500)


if __name__ == '__main__':
    unittest.main()
