"""Nyaa results carry their instance name as source, so scraper priorities apply.

nyaa.py labels every result 'Nyaa'. Ranking and dedup look the priority up by
the source's instance name ('Nyaa_1'), so the global and per-version Nyaa
priorities were always 0.
"""
import database  # noqa: F401  (app import order; avoids a circular import)
from scraper import scraper_manager as sm


def test_nyaa_results_get_instance_source_and_priority(monkeypatch):
    config = {'Scrapers': {'Nyaa_1': {'type': 'Nyaa', 'enabled': True, 'priority': 7}}}
    monkeypatch.setattr(sm, 'get_setting', lambda section, key=None, default=None: config['Scrapers'] if section == 'Scrapers' else 0)
    manager = sm.ScraperManager(config)
    manager.config = config
    manager.scrapers['Nyaa'] = lambda **_: [
        {'title': 'Show - 01 [1080p]', 'size': 1.0, 'source': 'Nyaa', 'magnet': 'magnet:?xt=urn:btih:' + 'a' * 40}]
    manager.scrapers = {'Nyaa': manager.scrapers['Nyaa']}
    results = manager.scrape_all('tt0000001', 'Show', 2020, 'episode', 1, 1, genres=['anime'], is_anime=True, tmdb_id='1',
                                 episode_formats={'regular': 'S01E01'})
    nyaa = [r for r in results if r.get('scraper_type') == 'Nyaa']
    assert nyaa and all(r['source'] == 'Nyaa_1' for r in nyaa)
    assert all(r['scraper_priority'] == 7 for r in nyaa)
