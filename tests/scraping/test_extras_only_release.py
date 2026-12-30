"""A movie search must not pick a release that only holds the bonus features."""
import pytest

import database  # noqa: F401  (app import order)
from scraper.functions.filter_results import is_extras_only_release

EXTRAS = ['Harry.Potter.and.the.Deathly.Hallows.Part.2.2011.EXTRAS.1080p.BluRay.H264-RMXTRAS',
          'www.UIndex.org    -    Real.Steel.2011.EXTRAS.1080p.BluRay.H264-RMXTRAS',
          'Godzilla.2014.Extras.1080p.BluRay.REMUX.AVC.DD.2.0-Hoyts',
          'Whiplash (2014) Extras (1080p BluRay x265 HEVC 10bit AAC 7.1 afm72) [QxR]',
          'Thor 2011 Bonus BR OPUS VFF VFQ ENG 1080p x265 10Bits T0M (Thor 1)',
          'Avengers Infinity War (2018) Digital Extras HDRip - 720p - x264',
          'Forrest.Gump.1994.FULLSCREEN.BONUS.DISC2.Special.Features.NTSC.USA.DVD5-AndreMor']
MOVIES = ['Whiplash (2014) + EXTRAS [1080P DS4K Bluray DV HDR ENG ITA MULTISUB] - GEGE',
          'Iron Man trilogy 2008-2013 BDRip 1080p DTS extras-HighCode',
          'Movie.2011.1080p.BluRay.REMUX.Incl.Extras-GRP', 'Movie.2011.1080p.BluRay + Bonus Disc',
          'Movie.2011.with.Extras.1080p.BluRay.x264-GRP', 'Movie.2011.EXTENDED.1080p.BluRay.x264-GRP',
          'Extras.2001.1080p.WEB-DL.x264-GRP']


@pytest.mark.parametrize('release', EXTRAS)
def test_extras_only(release):
    assert is_extras_only_release(release, 'Movie')


@pytest.mark.parametrize('release', MOVIES)
def test_the_movie_itself(release):
    assert not is_extras_only_release(release, 'Movie')


def test_movie_named_after_the_word():
    assert not is_extras_only_release('Bonus.2020.Bonus.1080p.WEB-GRP', 'Bonus')
