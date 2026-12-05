"""Scraping > search_debrid_account: torrents already in the account as results."""
from unittest import mock

import pytest

import database  # noqa: F401  (app import order; scraper first is circular)
from scraper import debrid_account as da

GB = 1024 ** 3


class FakeProvider:
    PROVIDER_NAME = 'DebridLink'

    def __init__(self, torrents):
        self.torrents = torrents
        self.calls = 0

    def list_active_torrents(self):
        self.calls += 1
        if isinstance(self.torrents, Exception):
            raise self.torrents
        return self.torrents


def _t(name, h, progress=100, status='downloaded', size=10):
    return {'filename': name, 'hash': h, 'progress': progress, 'status': status, 'bytes': size * GB}


@pytest.fixture
def account():
    da.clear_cache()
    providers = []
    with mock.patch.object(da, 'get_setting', side_effect=lambda s, k, d=None: True if k == 'search_debrid_account' else d), \
         mock.patch('debrid.get_grab_providers', side_effect=lambda: providers):
        yield providers
    da.clear_cache()


def test_off_returns_nothing_and_lists_nothing():
    da.clear_cache()
    p = FakeProvider([_t('Iron.Man.2008.1080p', 'a' * 40)])
    with mock.patch.object(da, 'get_setting', return_value=False), \
         mock.patch('debrid.get_grab_providers', return_value=[p]):
        assert da.search(['Iron Man']) == []
    assert p.calls == 0


def test_matching_torrent_becomes_a_result(account):
    account.append(FakeProvider([_t('Iron.Man.2008.1080p.BluRay.x264', 'AB' * 20, size=12)]))
    [r] = da.search(['Iron Man'])
    assert r['title'] == 'Iron.Man.2008.1080p.BluRay.x264'
    assert r['info_hash'] == 'ab' * 20
    assert r['magnet'] == 'magnet:?xt=urn:btih:' + 'ab' * 20
    assert r['size'] == 12.0
    assert r['source'] == 'Debrid account'


def test_leading_article_and_punctuation_do_not_block_a_match(account):
    account.append(FakeProvider([_t('Gilded.Age.S02.1080p.WEB', '1' * 40),
                                 _t("Grey's.Anatomy.S01.720p", '2' * 40),
                                 _t('Law.and.Order.S01.1080p', '3' * 40)]))
    assert [r['info_hash'] for r in da.search(['The Gilded Age'])] == ['1' * 40]
    assert [r['info_hash'] for r in da.search(["Grey's Anatomy"])] == ['2' * 40]
    assert [r['info_hash'] for r in da.search(['Law & Order'])] == ['3' * 40]


def test_title_must_be_whole_words(account):
    account.append(FakeProvider([_t('Dunes.2019.1080p', '1' * 40), _t('Ironman.Triathlon.2020', '2' * 40)]))
    assert da.search(['Dune']) == []
    assert da.search(['Iron Man']) == []


def test_incomplete_and_hashless_torrents_are_skipped(account):
    account.append(FakeProvider([_t('Dune.2021.1080p', '1' * 40, progress=40, status='downloading'),
                                 _t('Dune.2021.2160p', '', progress=100),
                                 _t('Dune.2021.720p', '3' * 40, progress=None, status='finished')]))
    assert [r['info_hash'] for r in da.search(['Dune'])] == ['3' * 40]


def test_same_hash_on_two_accounts_is_one_result(account):
    account.extend([FakeProvider([_t('Dune.2021.1080p', '1' * 40)]),
                    FakeProvider([_t('Dune.2021.1080p', '1' * 40)])])
    assert len(da.search(['Dune'])) == 1


def test_listing_is_cached(account):
    p = FakeProvider([_t('Dune.2021.1080p', '1' * 40)])
    account.append(p)
    da.search(['Dune'])
    da.search(['Dune'])
    assert p.calls == 1
    with mock.patch.object(da.time, 'time', return_value=da.time.time() + da.CACHE_SECONDS + 1):
        da.search(['Dune'])
    assert p.calls == 2


def test_listing_error_keeps_the_previous_listing(account):
    p = FakeProvider([_t('Dune.2021.1080p', '1' * 40)])
    account.append(p)
    assert da.search(['Dune'])
    p.torrents = RuntimeError('503')
    with mock.patch.object(da.time, 'time', return_value=da.time.time() + da.CACHE_SECONDS + 1):
        assert da.search(['Dune'])


def test_scrape_adds_account_results(monkeypatch):
    """_do_scrape appends account matches to the scraper results."""
    import database  # noqa: F401
    import importlib
    scraper = importlib.import_module('scraper.scraper')
    seen = {}
    monkeypatch.setattr('scraper.scraper_manager.ScraperManager.scrape_all', lambda self, **kw: [])
    monkeypatch.setattr(da, 'enabled', lambda: True)
    monkeypatch.setattr(da, 'search', lambda titles: seen.setdefault('titles', titles) and [])
    real_dedup = scraper.deduplicate_results

    def dedup(results, vs):
        seen['called'] = True
        return real_dedup(results, vs)
    monkeypatch.setattr(scraper, 'deduplicate_results', dedup)
    monkeypatch.setattr('cli_battery.app.direct_api.DirectAPI.get_movie_metadata',
                        lambda *a, **k: ({'title': 'Iron Man'}, 'battery'))
    monkeypatch.setattr('cli_battery.app.direct_api.DirectAPI.get_movie_aliases', lambda *a, **k: ({}, 'battery'))
    monkeypatch.setattr('metadata.metadata.get_media_country_code', lambda *_, **__: None)
    scraper.scrape('tt0371746', '1726', 'Iron Man', 2008, 'movie', '1080p', None, None, False, [])
    assert seen.get('called')
    assert seen['titles'] == ['Iron Man']


def test_empty_listing_keeps_the_previous_one_for_one_window(account):
    p = FakeProvider([_t('Dune.2021.1080p', '1' * 40)])
    account.append(p)
    assert da.search(['Dune'])
    p.torrents = []
    later = da.time.time() + da.CACHE_SECONDS + 1
    with mock.patch.object(da.time, 'time', return_value=later):
        assert da.search(['Dune']), 'a sudden empty listing reads as a failed call'
    with mock.patch.object(da.time, 'time', return_value=later + da.CACHE_SECONDS + 1):
        assert da.search(['Dune']) == [], 'empty twice running: the account really is empty'


@pytest.mark.parametrize('status', ['dead', 'magnet_error', 'virus', 'error'])
def test_dead_torrents_are_skipped_even_at_100_percent(account, status):
    account.append(FakeProvider([_t('Dune.2021.1080p', '1' * 40, progress=100, status=status)]))
    assert da.search(['Dune']) == []


def test_concurrent_scrapes_fetch_the_listing_once(account):
    import threading
    started = threading.Event()
    release = threading.Event()

    class Slow(FakeProvider):
        def list_active_torrents(self):
            self.calls += 1
            started.set()
            release.wait(5)
            return self.torrents

    p = Slow([_t('Dune.2021.1080p', '1' * 40)])
    account.append(p)
    out = []
    threads = [threading.Thread(target=lambda: out.append(da.search(['Dune']))) for _ in range(4)]
    threads[0].start()
    started.wait(5)
    for t in threads[1:]:
        t.start()
    release.set()
    for t in threads:
        t.join(5)
    assert p.calls == 1
    assert len(out) == 4 and all(out)
