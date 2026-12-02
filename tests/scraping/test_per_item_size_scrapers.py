"""Stremio-addon scrapers (Torrentio, MediaFusion, Comet, AIOStreams) report the
matched file's size, so a season pack's copy is already per episode.

Raw dedup can now keep Comet's copy of a pack (scraper priority, then seeders:
Zilean has none), so dividing its size by the episode count again made a 2 GB
episode look like 0.2 GB and failed the size limit.
"""
import importlib

import pytest
from PTT import parse_title

import database  # noqa: F401  (app import order)

TITLE = "Some.Show.S01.1080p.WEB-DL.x264-GRP"
VERSION = {"similarity_threshold": 0.5, "max_resolution": "1080p", "resolution_wanted": "<=",
           "min_size_gb": 1.0, "max_size_gb": None}


def _run(scraper_type):
    fr = importlib.import_module('scraper.functions.filter_results')
    r = {"title": TITLE, "original_title": TITLE, "size": 2.0, "parsed_info": parse_title(TITLE),
         "scraper_type": scraper_type, "scraper_instance": f"{scraper_type}_1",
         "magnet": "magnet:?xt=urn:btih:" + "a" * 40}
    passed, _ = fr.filter_results([r], "1", "Some Show", 2020, "episode", 1, 3, False,
                                  dict(VERSION), 45, 10, {1: 10}, ["Drama"], imdb_id="tt1")
    return passed, r


@pytest.mark.parametrize('scraper_type', ['Torrentio', 'Comet', 'AIOStreams', 'AIOStreams-API'])
def test_file_size_scrapers_are_not_divided_by_episode_count(scraper_type):
    passed, r = _run(scraper_type)
    assert passed, r.get('filter_reason')
    assert passed[0]['size'] == pytest.approx(2.0)


def test_whole_torrent_size_is_still_divided():
    passed, r = _run('Prowlarr')
    assert not passed
    assert 'small' in (r.get('filter_reason') or '').lower()
