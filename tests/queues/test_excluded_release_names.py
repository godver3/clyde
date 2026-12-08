"""Matching a release by name across indexers (utilities/release_names.py) and the
one-shot exclusion of the release an item was moved away from."""
import json

import database  # noqa: F401  (loads first: scraping_queue sits in an import cycle with it)
from utilities.release_names import same_release, release_key
from queues.scraping_queue import _is_excluded_release

FILE = 'Pizza.Movies.2026.1080p.AMZN.WEB-DL.DD+5.1.H.264-playWEB.mkv'
JOB = 'Pizza Movie (2026) - {imdb-tt37209937} - 1080p - (1080p.AMZN.WEB-DL.DD+5.1.H.264-playWEB)'


def test_same_release_by_file_and_by_cli_mount_job_name():
    copy = 'Pizza.Movies.2026.1080p.AMZN.WEB-DL.DD+5.1.H.264-playWEB'
    assert same_release(FILE, copy)
    assert same_release(JOB, copy)
    assert same_release(JOB, 'Pizza Movies 2026 1080p AMZN WEB-DL DD+5 1 H 264-playWEB')  # spaced NZB title
    assert same_release(copy, JOB)


def test_other_releases_are_different():
    for other in ('Pizza.Movie.2026.1080p.HULU.WEB-DL.DDP5.1.H.264--English-ZINKMOVIES',
                  'Pizza.Movies.2026.2160p.AMZN.WEB-DL.DD+5.1.H.265-playWEB',
                  'Pizza Movie (2026) - {imdb-tt37209937} - 1080p - (1080p.HULU.WEB-DL.DDP5.1.H.264-FLUX)',
                  ''):
        assert not same_release(FILE, other)
        assert not same_release(JOB, other)
    assert not same_release('', 'x')
    assert release_key('A.B-C.mkv') == 'abc'


def test_excluded_release_skips_every_indexers_copy():
    """Jayshai's Pizza Movie: the report excluded one NZB link, and the same release
    came back from another indexer."""
    item = {'excluded_release_id': 'https://indexer-a/getnzb/181f330e.nzb',
            'excluded_release_names': json.dumps([FILE, JOB])}
    other_indexer = {'original_title': 'Pizza.Movies.2026.1080p.AMZN.WEB-DL.DD+5.1.H.264-playWEB',
                     'title': 'Pizza Movies 2026 1080p', 'nzb_url': 'https://indexer-b/api?t=get&id=99'}
    assert _is_excluded_release(item, other_indexer)
    different = {'original_title': 'Pizza.Movie.2026.1080p.DSNP.WEB-DL.DDP5.1.H.264-HHWEB',
                 'nzb_url': 'https://indexer-b/api?t=get&id=100'}
    assert not _is_excluded_release(item, different)
    assert not _is_excluded_release({}, other_indexer)
