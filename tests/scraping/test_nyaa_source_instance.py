"""Nyaa results carry their instance name as source, so scraper priorities apply.

nyaa.py labels every result 'Nyaa'. Ranking and dedup look the per-version
priority up by the source's instance name ('Nyaa_1'), so Nyaa's was always 0.
"""
import database  # noqa: F401  (app import order; avoids a circular import)
from scraper import scraper_manager as sm


def test_nyaa_results_get_instance_source(monkeypatch):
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
    from scraper.functions.common import version_scraper_priority
    vs = {'enable_scraper_priorities': True, 'Nyaa_1': 7}
    assert all(version_scraper_priority(r, vs) == 7 for r in nyaa)
    assert all('scraper_priority' not in r for r in nyaa)  # no global priority any more


def test_title_only_scrape_is_enriched(monkeypatch):
    """No IMDb/TMDB ID: the title-only path returned before enrichment (title
    clean-up, Nyaa instance source)."""
    config = {'Scrapers': {'Jackett_1': {'type': 'Jackett', 'enabled': True, 'priority': 4},
                           'Nyaa_1': {'type': 'Nyaa', 'enabled': True, 'priority': 7}}}
    monkeypatch.setattr(sm, 'get_setting', lambda section, key=None, default=None: config['Scrapers'] if section == 'Scrapers' else 0)
    manager = sm.ScraperManager(config)
    manager.config = config
    manager.scrapers = {
        'Jackett': lambda **_: [{'title': 'Movie 2020 1080p', 'size': 5.0, 'source': 'Jackett_1 - TPB'}],
        'Nyaa': lambda **_: [{'title': 'Show - 01', 'size': 1.0, 'source': 'Nyaa'}],
    }
    manager.scrapers['Jackett'] = lambda **_: [{'title': 'Movie 2020 1080p ┈➤ junk', 'size': 5.0, 'source': 'Jackett_1 - TPB'}]
    movie = manager.scrape_all(None, 'Movie', 2020, 'movie')
    assert [r['title'] for r in movie] == ['Movie 2020 1080p']  # _enrich_results ran
    anime = manager.scrape_all(None, 'Show', 2020, 'episode', 1, 1, genres=['anime'], is_anime=True)
    assert [r['source'] for r in anime] == ['Nyaa_1']
