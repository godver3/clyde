"""ID-only addons (Torrentio, Comet, AIOStreams, MediaFusion) are asked once
per identical request.

scraper.py runs scrape_all once per title variant, in parallel. These addons
never see the title, so every variant sent the same request: a movie with
three aliases asked a public Torrentio/Comet instance four times at once, and
public instances blocked the IP for scraping (two users, 2026-12-05).
"""
import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import database  # noqa: E402,F401  -- import order: debrid <-> database is circular
from scraper import scraper_manager as sm  # noqa: E402

ARGS = {'instance': 'Torrentio_1', 'settings': {'enabled': True, 'opts': ''},
        'imdb_id': 'tt0133093', 'title': 'The Matrix', 'year': 1999,
        'content_type': 'movie', 'season': None, 'episode': None, 'multi': False}


def _call(fn, **override):
    args = {**ARGS, **override}
    return sm.call_id_only_scraper(fn, args['instance'], 'Torrentio', args['settings'], args)


class IdAddonSharedRequestTests(unittest.TestCase):
    def setUp(self):
        sm._id_result_cache.clear()
        self.addCleanup(sm._id_result_cache.clear)
        # The guard keeps a finished answer for a 10s grace window.
        sm._id_inflight._results.clear()
        self.addCleanup(sm._id_inflight._results.clear)

    def test_title_variants_running_together_send_one_request(self):
        calls = []
        gate = threading.Event()

        def fake(**kwargs):
            calls.append(kwargs['title'])
            gate.wait(2)
            return [{'title': 'The.Matrix.1999.1080p', 'info_hash': 'a' * 40}]

        out = {}

        def run(title):
            out[title] = _call(fake, title=title)

        threads = [threading.Thread(target=run, args=(t,)) for t in ('The Matrix', 'Matrix', 'Matrix, The')]
        for t in threads:
            t.start()
        time.sleep(0.2)
        gate.set()
        for t in threads:
            t.join(5)

        self.assertEqual(len(calls), 1)
        self.assertEqual({len(v) for v in out.values()}, {1})
        # Each caller gets its own dicts: downstream code edits them in place.
        dicts = [v[0] for v in out.values()]
        self.assertEqual(len({id(d) for d in dicts}), 3)

    def test_waiter_that_times_out_does_not_ask_again(self):
        calls = []
        started = threading.Event()
        release = threading.Event()

        def slow(**kwargs):
            calls.append(kwargs['title'])
            started.set()
            release.wait(5)
            return [{'title': 'The.Matrix.1999.1080p', 'info_hash': 'a' * 40}]

        leader = threading.Thread(target=lambda: _call(slow))
        leader.start()
        self.assertTrue(started.wait(5))
        try:
            with mock.patch.object(sm, '_ID_WAIT_SECONDS', 0.05):
                self.assertEqual(_call(slow, title='Matrix'), [])
            self.assertEqual(calls, ['The Matrix'])
        finally:
            release.set()
            leader.join(5)
        # The leader's late answer still serves the next scrape.
        self.assertEqual(len(_call(slow, title='Matrix, The')), 1)
        self.assertEqual(calls, ['The Matrix'])

    def test_a_later_scrape_of_the_same_item_reuses_the_answer(self):
        fake = mock.Mock(return_value=[{'title': 'x', 'info_hash': 'b' * 40}])
        first = _call(fake)
        first[0]['title'] = 'edited downstream'
        second = _call(fake, title='Another alias')
        self.assertEqual(fake.call_count, 1)
        self.assertEqual(second[0]['title'], 'x')

    def test_different_requests_are_not_shared(self):
        fake = mock.Mock(return_value=[{'title': 'x', 'info_hash': 'c' * 40}])
        _call(fake)
        _call(fake, imdb_id='tt0234215')
        _call(fake, content_type='episode', season=1, episode=2)
        _call(fake, content_type='episode', season=1, episode=3)
        _call(fake, settings={'enabled': True, 'opts': 'providers=yts'})
        _call(fake, instance='Torrentio_2')
        self.assertEqual(fake.call_count, 6)

    def test_empty_answer_is_not_kept(self):
        fake = mock.Mock(return_value=[])
        _call(fake)
        _call(fake)
        self.assertEqual(fake.call_count, 2)

    def test_answer_expires(self):
        fake = mock.Mock(return_value=[{'title': 'x', 'info_hash': 'd' * 40}])
        _call(fake)
        key = next(iter(sm._id_result_cache))
        ts, res = sm._id_result_cache[key]
        sm._id_result_cache[key] = (ts - sm._ID_RESULT_TTL_SECONDS - 1, res)
        _call(fake)
        self.assertEqual(fake.call_count, 2)

    def test_no_id_goes_straight_through(self):
        fake = mock.Mock(return_value=[{'title': 'x'}])
        _call(fake, imdb_id=None)
        _call(fake, imdb_id=None)
        self.assertEqual(fake.call_count, 2)
        self.assertEqual(sm._id_result_cache, {})

    def test_scrape_all_per_title_variant_asks_torrentio_once(self):
        scrapers = {'Torrentio_1': {'type': 'Torrentio', 'enabled': True, 'opts': ''},
                    'Zilean_1': {'type': 'Zilean', 'enabled': True, 'url': 'http://z'}}
        torrentio = mock.Mock(return_value=[{'title': 'The.Matrix.1999.1080p', 'info_hash': 'e' * 40,
                                             'magnet': 'magnet:?xt=urn:btih:' + 'e' * 40}])
        zilean = mock.Mock(return_value=[])

        def setting(section, key=None, default=None):
            if section == 'Scrapers':
                return scrapers if key is None else scrapers.get(key, default)
            return default

        with mock.patch.object(sm, 'get_setting', side_effect=setting):
            mgr = sm.ScraperManager({'Scrapers': scrapers})
            mgr.scrapers['Torrentio'] = torrentio
            mgr.scrapers['Zilean'] = zilean
            for title in ('The Matrix', 'Matrix', 'Matrix, The'):
                mgr.scrape_all(imdb_id='tt0133093', title=title, year=1999, content_type='movie')

        self.assertEqual(torrentio.call_count, 1)
        # Title-based scrapers still search every variant.
        self.assertEqual(zilean.call_count, 3)

if __name__ == '__main__':
    unittest.main()
