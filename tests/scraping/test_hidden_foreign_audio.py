"""A release whose file names show an audio language its scraped name hid
(rank_results.hidden_foreign_audio, torrent_processor._skip_hidden_language)."""
from unittest import mock

import pytest

from scraper.functions.rank_results import hidden_foreign_audio

EN = {'language_code': 'en', 'foreign_language_penalty': 30}
EARL_ITA = [f'My.Name.Is.Earl.1x{n:02d}.Episodio.{n}.Web-Dl.1080p.AC3.ITA.mkv' for n in range(1, 25)]


def test_earl_italian_pack_listed_without_ita_is_caught():
    # LimeTorrents: 'My Name Is Earl S01 Web Dl 1080p AC3'; the files are all ITA
    assert hidden_foreign_audio(EARL_ITA, 'My Name Is Earl S01 Web Dl 1080p AC3', EN) == ['it']


@pytest.mark.parametrize('files, title, settings, original', [
    # English files, or untagged ones (English releases are normally untagged)
    ([f'Show.S01E{n:02d}.1080p.WEB-DL.mkv' for n in range(1, 9)], 'Show S01 1080p', EN, 'en'),
    # The name already said ITA: ranking penalised it, nothing hidden
    (EARL_ITA, 'My.Name.Is.Earl.S01.Web-Dl.1080p.AC3.ITA', EN, 'en'),
    # Dual-language files carry the preferred track
    ([f'Show.S01E{n:02d}.German.DL.1080p.mkv' for n in range(1, 9)], 'Show S01 1080p', EN, 'en'),
    ([f'Show.S01E{n:02d}.MULTi.1080p.mkv' for n in range(1, 9)], 'Show S01 1080p', EN, 'en'),
    # The title's own language is the original audio (anime in Japanese)
    ([f'[Grp] Show - {n:02d} [1080p][JAP].mkv' for n in range(1, 9)], 'Show S01 1080p', EN, 'ja'),
    # Only a few files tagged: not enough to say
    (EARL_ITA[:3] + [f'Show.S01E{n:02d}.mkv' for n in range(4, 25)], 'Show S01 1080p', EN, 'en'),
    # Penalty off, or no language preference
    (EARL_ITA, 'My Name Is Earl S01', {'language_code': 'en', 'foreign_language_penalty': 0}, 'en'),
    (EARL_ITA, 'My Name Is Earl S01', {'language_code': ''}, 'en'),
    # Italian is what this version wants
    (EARL_ITA, 'My Name Is Earl S01', {'language_code': 'it', 'foreign_language_penalty': 30}, 'en'),
])
def test_releases_ranking_would_not_penalise_are_kept(files, title, settings, original):
    assert hidden_foreign_audio(files, title, settings, original) == []


def test_language_the_name_gives_as_subtitles_is_not_audio_in_mangled_file_names():
    # Found replaying a live library: file names with junk glued to the tag
    files = ['Chicago.PD.S02E20.1080p.WEB-DL.NL-Subs69f7f9f4d06e0f0bc79db543ba52cb55']
    assert hidden_foreign_audio(files, 'Chicago.PD.S02E20.1080p.WEB-DL.NL-Subs', EN, 'en') == []


def test_czech_dub_listed_without_a_language_is_caught():
    files = [f'Carrie_S01E{n:02d} CZ dab.mkv' for n in range(1, 9)]
    assert hidden_foreign_audio(files, 'Carrie_S01', EN, 'en') == ['cs']


def test_subtitle_tags_are_not_audio():
    files = [f'Show.S01E{n:02d}.1080p.WEB-DL.Sub.ITA.mkv' for n in range(1, 9)]
    assert hidden_foreign_audio(files, 'Show S01 1080p', EN, 'en') == []


def test_adding_skips_the_release_and_drops_it():
    from queues.torrent_processor import TorrentProcessor
    tp = TorrentProcessor.__new__(TorrentProcessor)
    dropped = []
    tp._drop_added_release = lambda info, ident, prefix, reason: dropped.append((info['hash'], reason))
    info = {'hash': 'ABC', 'id': 'T1', 'files': [{'path': '/' + n} for n in EARL_ITA]}
    result = {'title': 'My Name Is Earl S01 Web Dl 1080p AC3'}
    item = {'version': '1080p', 'tmdb_id': '2710', 'type': 'episode'}
    versions = {'1080p': {'language_code': 'en', 'foreign_language_penalty': 30}}
    with mock.patch('queues.torrent_processor.get_setting', return_value=versions), \
            mock.patch('utilities.anime_detection.original_language', return_value='en'):
        assert tp._skip_hidden_language(info, result, item, 'Earl', '[Result 1/3]')
        assert dropped and dropped[0][0] == 'ABC' and 'it' in dropped[0][1]
        # A manual assign (not-wanted check off) is never second-guessed
        assert not tp._skip_hidden_language(info, result, dict(item, disable_not_wanted_check=True), 'Earl', '')


def test_huge_pack_is_judged_on_a_sample_quickly():
    import time
    files = [f'Show.S01E{n:04d}.1080p.FRENCH.WEB.mkv' for n in range(1, 4001)]
    start = time.time()
    assert hidden_foreign_audio(files, 'Show Complete 1080p', EN, 'en') == ['fr']
    assert time.time() - start < 2.5   # every name took ~5 s
