"""Release corpus: real-style release names through the whole scrape pipeline.

Each tests/fixtures/release_corpus/*.json case is one search: the wanted item,
the show or movie metadata, the version, and the releases the scrapers return.
scrape() runs for real (parsing, filters, ranking, dedup); only the outside
world is faked: scraper sources, cli_battery metadata, debrid cache checks.

The version is the settings schema's default 1080p version, or a built-in
preset named by "version_preset" ("1080p BEST", ...), with "version" on top.

A case's "expect":
  accepted   release titles that must pass
  rejected   {title: reason substring} that must be rejected (reason may be "")
  best       the title that must rank first
  order      titles that must rank in this relative order

CORPUS_DUMP=1 pytest -s tests/scraping/test_release_corpus.py prints what each
case's search kept (in rank order) and rejected, to write a new case's expect.

Case files hold public release names only: well-known titles and the ones from
past bug reports. Add a case for every scraping bug fixed.
"""
import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import database  # noqa: F401  -- importing scraper.scraper first is circular

CORPUS = Path(__file__).resolve().parent.parent / 'fixtures' / 'release_corpus'
CASES = sorted(CORPUS.glob('*.json'))

# The settings schema's version defaults (a fresh install's 1080p version)
DEFAULT_VERSION = {
    'enabled': True,
    'max_resolution': '1080p',
    'resolution_wanted': '==',
    'enable_hdr': False,
    'hdr_weight': 1.0,
    'min_size_gb': 0.0,
    'max_size_gb': float('inf'),
    'min_bitrate_mbps': 0.01,
    'max_bitrate_mbps': float('inf'),
    'resolution_weight': 1.0,
    'similarity_weight': 1.0,
    'similarity_threshold': 0.85,
    'similarity_threshold_anime': 0.8,
    'size_weight': 1.0,
    'bitrate_weight': 1.0,
    'year_match_weight': 3,
    'foreign_language_penalty': 30,
    'audio_description_penalty': 10000,
    'wake_count': None,
    'fallback_version': 'None',
    'fallback_at_scrape_time': False,
    'fallback_after_attempts': 0,
    'anime_filter_mode': 'None',
    'filter_in': [],
    'filter_out': [],
    'preferred_filter_in': [],
    'preferred_filter_out': [],
    'require_physical_release': False,
    'language_code': 'en',
    'enable_scraper_priorities': False,
    'scraper_priorities': {},
    'enable_spanish_episode_parsing': False,
    'use_alternative_titles': False,
}


def _int_keys(seasons):
    return {int(s): {**data, 'episodes': {int(e): ep for e, ep in (data.get('episodes') or {}).items()}}
            for s, data in (seasons or {}).items()}


def _release(entry, index):
    entry = {'title': entry} if isinstance(entry, str) else dict(entry)
    entry.setdefault('original_title', entry['title'])
    entry.setdefault('size', 4.0)
    entry.setdefault('seeders', 50)
    entry.setdefault('source', 'Corpus')
    entry.setdefault('magnet', f"magnet:?xt=urn:btih:{index:040x}")
    return entry


def _load(path):
    case = json.loads(path.read_text(encoding='utf-8'))
    case['_file'] = path.name
    return case


@pytest.fixture
def run_case(monkeypatch):
    scraper = importlib.import_module('scraper.scraper')
    anime_utils = importlib.import_module('scraper.functions.anime_utils')
    monkeypatch.setattr(scraper, 'load_config', lambda: {})
    monkeypatch.setattr(scraper, 'get_preferred_alias', lambda *_: None)
    monkeypatch.setattr('scraper.functions.file_processing.get_media_info_for_bitrate', lambda _: None)
    monkeypatch.setattr('metadata.metadata.get_media_country_code', lambda *_, **__: None)
    monkeypatch.setattr(anime_utils, 'stored_absolute_episode', lambda *_: None)

    def run(case):
        item = case['item']
        meta = dict(case.get('metadata') or {})
        seasons = _int_keys(meta.get('seasons'))
        if seasons:
            meta['seasons'] = seasons
        releases = [_release(r, i + 1) for i, r in enumerate(case['releases'])]

        def scrape_all(*_args, **_kwargs):
            return [dict(r) for r in releases]

        monkeypatch.setattr(scraper, 'ScraperManager', lambda _: SimpleNamespace(scrape_all=scrape_all))
        api = 'cli_battery.app.direct_api.DirectAPI'
        aliases = (meta.get('aliases') or {}, 'battery')
        if item['type'] == 'movie':
            monkeypatch.setattr(f'{api}.get_movie_metadata', Mock(return_value=(meta, 'battery')))
            monkeypatch.setattr(f'{api}.get_movie_aliases', Mock(return_value=aliases))
        else:
            monkeypatch.setattr(f'{api}.get_show_metadata', Mock(return_value=(meta, 'battery')))
            monkeypatch.setattr(f'{api}.get_show_aliases', Mock(return_value=aliases))
            monkeypatch.setattr(f'{api}.get_show_seasons', Mock(return_value=(seasons, 'battery')))
        counts = {s: len(d['episodes']) for s, d in seasons.items() if s > 0}
        monkeypatch.setattr(scraper, 'get_all_season_episode_counts', lambda *_: dict(counts))

        base = DEFAULT_VERSION
        if case.get('version_preset'):
            from routes.settings_routes.default_versions import HARDCODED_DEFAULT_VERSIONS
            base = {**DEFAULT_VERSION, **HARDCODED_DEFAULT_VERSIONS['versions'][case['version_preset']]}
        version = {**base, **(case.get('version') or {})}
        kept, rejected = scraper.scrape(
            item.get('imdb_id', 'tt0000001'), item.get('tmdb_id', '1'), item['title'], item.get('year'),
            item['type'], 'Corpus', item.get('season'), item.get('episode'), item.get('multi', False),
            item.get('genres') or [], skip_cache_check=True, version_settings_override=version)
        return kept or [], rejected or []

    return run


def _titles(results):
    return [r.get('original_title') or r.get('title') for r in results]


@pytest.mark.parametrize('path', CASES, ids=[p.stem for p in CASES])
def test_release_corpus(run_case, path):
    case = _load(path)
    expect = case['expect']
    kept, rejected = run_case(case)
    kept_titles = _titles(kept)
    rejected_by_title = {(r.get('original_title') or r.get('title')): r.get('filter_reason') or '' for r in rejected}
    summary = (f"\n{case['_file']}: {case.get('why', '')}\nkept: {kept_titles}\n"
               f"rejected: {json.dumps(rejected_by_title, indent=1)}")

    if os.environ.get('CORPUS_DUMP'):
        print(summary)
    for title in expect.get('accepted', []):
        assert title in kept_titles, f"expected accepted: {title}{summary}"
    for title, reason in (expect.get('rejected') or {}).items():
        assert title in rejected_by_title, f"expected rejected: {title}{summary}"
        assert reason.lower() in rejected_by_title[title].lower(), \
            f"{title}: reason {rejected_by_title[title]!r} lacks {reason!r}{summary}"
    if expect.get('best'):
        assert kept_titles and kept_titles[0] == expect['best'], f"expected best: {expect['best']}{summary}"
    order = expect.get('order') or []
    positions = [kept_titles.index(t) for t in order if t in kept_titles]
    assert len(positions) == len(order) and positions == sorted(positions), f"expected order: {order}{summary}"


def test_corpus_is_not_empty():
    assert len(CASES) >= 10
