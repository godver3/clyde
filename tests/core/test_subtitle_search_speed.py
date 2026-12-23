"""Subtitle search speed: OpenSubtitles.com results filed under another
IMDb ID are dropped before scoring, and get_matches (guessit) runs once per
subtitle and video."""
import pytest

downsub = pytest.importorskip('utilities.downsub')
if not downsub.SUBLIMINAL_AVAILABLE:
    pytest.skip('subliminal not installed', allow_module_level=True)

from babelfish import Language  # noqa: E402
from subliminal.providers.opensubtitlescom import OpenSubtitlesComSubtitle  # noqa: E402
from subliminal.video import Episode, Movie  # noqa: E402

RELEASE = 'Rogue.One.A.Star.Wars.Story.2016.1080p.UHD.BluRay.DDP.7.1.x264-SPiRiT'


def _movie():
    video = Movie(RELEASE + '.mkv', 'Rogue One: A Star Wars Story', year=2016,
                  source='Ultra HD Blu-ray', release_group='SPiRiT')
    video.external_ids['imdb_id'] = 'tt3748528'
    return video


def _sub(sid, imdb, *, title='Rogue One: A Star Wars Story', year=2016,
         hash_match=False, imdb_match=False, kind='movie', series_imdb=None):
    return OpenSubtitlesComSubtitle(
        Language('eng'), sid, movie_kind=kind, release=RELEASE, movie_title=title,
        movie_year=year, movie_imdb_id=imdb, series_imdb_id=series_imdb,
        imdb_match=imdb_match, moviehash_match=hash_match, file_id=int(sid),
        file_name=RELEASE + '.srt', download_count=10)


def test_other_imdb_dropped_same_and_unknown_kept():
    video = _movie()
    same = _sub('1', 'tt3748528', imdb_match=True)
    other = _sub('2', 'tt0076759', title='Star Wars', year=1977)
    unknown = _sub('3', None)
    out = downsub._prepare_found([same, other, unknown], video)
    assert out == [same, unknown]


def test_hash_match_kept_even_under_other_imdb():
    # The hash names this exact file, whatever title OpenSubtitles filed it under.
    sub = _sub('4', 'tt0000001', hash_match=True)
    assert downsub._prepare_found([sub], _movie()) == [sub]


def test_episode_compares_series_imdb():
    video = Episode('Andor.S01E03.mkv', 'Andor', 1, 3)
    video.external_ids['series_imdb_id'] = 'tt9253284'
    mine = _sub('5', 'tt1111111', kind='episode', series_imdb='tt9253284')
    other = _sub('6', 'tt2222222', kind='episode', series_imdb='tt8111088')
    assert downsub._prepare_found([mine, other], video) == [mine]


def test_imdb_ids_compare_across_formats():
    assert downsub._ids('tt0076759') == downsub._ids(76759) == downsub._ids('0076759')
    assert downsub._ids(None) is None and downsub._ids('') is None


def test_get_matches_runs_once_per_video(monkeypatch):
    video = _movie()
    sub = _sub('7', 'tt3748528', imdb_match=True)
    calls = []
    orig = OpenSubtitlesComSubtitle.get_matches

    def counting(self, v):
        calls.append(v)
        return orig(self, v)
    monkeypatch.setattr(OpenSubtitlesComSubtitle, 'get_matches', counting)
    [sub] = downsub._prepare_found([sub], video)
    from subliminal.score import compute_score
    first = compute_score(sub, video)
    assert downsub.identity_ok(sub, video)
    assert compute_score(sub, video) == first
    assert len(calls) == 1
    # A different video is matched afresh.
    sub.get_matches(_movie())
    assert len(calls) == 2


def test_cached_matches_are_copies():
    # compute_score adds imdb equivalents to the set it gets: that must not
    # leak into the next caller's set.
    video = _movie()
    [sub] = downsub._prepare_found([_sub('8', 'tt3748528')], video)
    m = sub.get_matches(video)
    m.add('hash')
    assert 'hash' not in sub.get_matches(video)


def test_ranker_pick_unchanged_by_cache():
    video = _movie()
    subs = [_sub('9', 'tt3748528', imdb_match=True), _sub('10', None, title='Rogue One')]
    rank = downsub._ranker(RELEASE)
    before = [rank(s, video) for s in subs]
    cached = downsub._prepare_found(list(subs), video)
    assert [rank(s, video) for s in cached] == before


def test_pool_applies_filter(monkeypatch):
    """The provider wrapper runs it on every provider's results."""
    video = _movie()
    same, other = _sub('11', 'tt3748528', imdb_match=True), _sub('12', 'tt0076759')

    class FakeProv:
        def list_subtitles(self, v, langs):
            return [same, other]

    from subliminal.core import ProviderPool
    monkeypatch.setattr(ProviderPool, '__getitem__', lambda self, name: FakeProv())
    pool = downsub._pool_class()(providers=['opensubtitlescom'])
    assert pool['opensubtitlescom'].list_subtitles(video, {Language('eng')}) == [same]
