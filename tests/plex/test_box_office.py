"""Box Office stats (database/box_office.py) and its Curtain Call endpoint."""
import os
import unittest
from datetime import datetime, timedelta
from unittest import mock

import database  # noqa: F401  (app import order)
from database import box_office as bo
from database import library_cleanup as lc

NOW = datetime(2026, 11, 30, 12, 0, 0)


def ago(d):
    return (NOW - timedelta(days=d)).strftime('%Y-%m-%d %H:%M:%S')


def cand(kind, n, added, eps=1, title=None):
    imdb = f'tt{n}'
    return {'key': lc.item_key(kind, imdb, str(n)), 'type': kind, 'imdb': imdb, 'tmdb': str(n),
            'title': title or f'{kind}{n}', 'year': 2000,
            'added': None if added is None else NOW - timedelta(days=added), 'leaf_count': eps, 'db_ids': [n]}


VIEWERS = [{'id': 'plex:1', 'name': 'Owner', 'source': 'plex', 'is_main': True},
           {'id': 'plex:2', 'name': 'Kid', 'source': 'plex', 'is_main': False},
           {'id': 'jellyfin:x', 'name': 'Idle', 'source': 'jellyfin', 'is_main': False}]
CANDS = [cand('movie', 1, 500), cand('movie', 2, 300), cand('movie', 3, 900), cand('movie', 4, None),
         cand('show', 10, 200, eps=10), cand('show', 11, 100, eps=4)]
PLAYS = {
    'plex:1': [('movie', '1', 'tt1', 'm1', ago(10), 3, 1),
               ('movie', '2', 'tt2', 'm2', ago(200), 1, 1),
               ('tv', '10', 'tt10', 's10', ago(5), 12, 8),
               ('movie', '99', 'tt99', 'gone', ago(1), 1, 1)],     # not in the library
    'plex:2': [('movie', '1', 'tt1', 'm1', ago(40), 2, 1)],
    'jellyfin:x': [],
}


def run(viewer='all', days=None):
    return bo.compute(VIEWERS, PLAYS, CANDS, viewer, days, NOW)


class ComputeTests(unittest.TestCase):
    def test_headline_all_time(self):
        h = run()['headline']
        self.assertEqual(h['titles'], 6)
        self.assertEqual(h['watched'], 3)               # m1, m2, s10
        self.assertEqual(h['percent_watched'], 50.0)
        self.assertEqual(h['never_watched'], 3)         # m3, m4, s11
        self.assertEqual(h['active_viewers'], 2)

    def test_window_filter(self):
        r = run(days=30)
        self.assertEqual(r['headline']['watched'], 2)    # m1 (owner, 10d) and s10; kid's play is 40d
        self.assertEqual(r['headline']['never_watched'], 3)   # never-watched is lifetime, not windowed
        self.assertEqual(r['headline']['active_viewers'], 1)
        self.assertEqual({m['title'] for m in r['most_watched']}, {'movie1', 'show10'})
        self.assertEqual(run(days=90)['headline']['active_viewers'], 2)

    def test_viewer_filter_drives_sections_but_not_viewer_table(self):
        r = run(viewer='plex:2')
        self.assertEqual(r['headline']['watched'], 1)
        self.assertEqual(r['headline']['never_watched'], 5)
        self.assertEqual(r['headline']['active_viewers'], 1)
        self.assertEqual(len(r['viewer_activity']), 3)
        self.assertEqual(r['most_watched'][0]['plays'], 2)
        self.assertEqual(run(viewer='nobody')['viewer'], 'all')

    def test_most_watched_order_and_show_episodes(self):
        top = run()['most_watched']
        self.assertEqual([t['title'] for t in top], ['show10', 'movie1', 'movie2'])
        self.assertEqual(top[1]['plays'], 5)             # owner 3 + kid 2
        self.assertEqual((top[0]['episodes_watched'], top[0]['episodes_total']), (8, 10))
        self.assertNotIn('episodes_total', top[1])

    def test_most_watched_capped_at_20(self):
        cands = [cand('movie', n, 10) for n in range(1, 31)]
        plays = {'plex:1': [('movie', str(n), f'tt{n}', 'x', ago(1), n, 1) for n in range(1, 31)]}
        r = bo.compute(VIEWERS[:1], plays, cands, 'all', None, NOW)
        self.assertEqual(len(r['most_watched']), 20)
        self.assertEqual(r['most_watched'][0]['plays'], 30)

    def test_viewer_activity_rows(self):
        rows = {v['id']: v for v in run()['viewer_activity']}
        o = rows['plex:1']
        self.assertEqual((o['titles'], o['plays'], o['movies'], o['shows']), (4, 17, 3, 1))
        self.assertEqual(o['last_active'], ago(1))
        self.assertIsNone(rows['jellyfin:x']['last_active'])
        self.assertEqual(run()['viewer_activity'][0]['id'], 'plex:1')    # most plays first
        self.assertEqual(run(days=30)['viewer_activity'][1]['titles'], 0)

    def test_never_watched_oldest_first(self):
        nw = run()['never_watched']
        self.assertEqual([n['title'] for n in nw], ['movie3', 'show11', 'movie4'])   # unknown date last
        self.assertEqual(nw[0]['days_in_library'], 900)
        self.assertIsNone(nw[2]['days_in_library'])
        self.assertEqual((nw[0]['imdb'], nw[0]['tmdb'], nw[0]['type']), ('tt3', '3', 'movie'))

    def test_never_watched_capped_at_50(self):
        cands = [cand('movie', n, n) for n in range(1, 80)]
        r = bo.compute(VIEWERS[:1], {'plex:1': []}, cands, 'all', None, NOW)
        self.assertEqual(len(r['never_watched']), 50)
        self.assertEqual(r['never_watched'][0]['days_in_library'], 79)

    def test_usage_by_type(self):
        u = run()['usage']
        self.assertEqual(u['movie'], {'total': 4, 'watched': 2, 'unwatched': 2})
        self.assertEqual(u['show'], {'total': 2, 'watched': 1, 'unwatched': 1})

    def test_empty_library(self):
        r = bo.compute([], {}, [], 'all', None, NOW)
        self.assertEqual(r['headline'], {'titles': 0, 'watched': 0, 'percent_watched': 0.0,
                                         'never_watched': 0, 'active_viewers': 0})


class CacheTests(unittest.TestCase):
    def test_cached_for_ten_minutes(self):
        bo._cache.clear()
        with mock.patch.object(bo, '_load_inputs', return_value=(VIEWERS, PLAYS, CANDS)) as load:
            a = bo.get_box_office('all', '90')
            b = bo.get_box_office('all', '90')
            self.assertIs(a, b)
            self.assertEqual(load.call_count, 1)
            bo.get_box_office('all', '30')
            self.assertEqual(load.call_count, 2)
            bo.get_box_office('all', '90', force=True)
            self.assertEqual(load.call_count, 3)
            with mock.patch.object(bo.time, 'time', return_value=bo._cache[('all', '90')][0] + 601):
                bo.get_box_office('all', '90')
            self.assertEqual(load.call_count, 4)
        bo._cache.clear()


class EndpointTests(unittest.TestCase):
    def app(self):
        from flask import Flask
        from routes.curtain_call_routes import curtain_call_bp
        app = Flask(__name__)
        app.add_url_rule('/unauth', 'auth.unauthorized', lambda: 'no')
        app.register_blueprint(curtain_call_bp)
        return app

    def test_json_shape(self):
        bo._cache.clear()
        with mock.patch('routes.models.is_user_system_enabled', return_value=False), \
                mock.patch.object(bo, '_load_inputs', return_value=(VIEWERS, PLAYS, CANDS)):
            resp = self.app().test_client().get('/curtain-call/api/box-office?viewer=plex:1&days=all')
        bo._cache.clear()
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(data['success'])
        for key in ('headline', 'viewers', 'most_watched', 'viewer_activity', 'never_watched', 'usage',
                    'viewer', 'days', 'window'):
            self.assertIn(key, data)
        self.assertEqual((data['viewer'], data['window']), ('plex:1', 'all'))
        self.assertEqual(set(data['headline']), {'titles', 'watched', 'percent_watched', 'never_watched',
                                                 'active_viewers'})

    def test_bad_window_falls_back(self):
        bo._cache.clear()
        with mock.patch('routes.models.is_user_system_enabled', return_value=False), \
                mock.patch.object(bo, '_load_inputs', return_value=(VIEWERS, PLAYS, CANDS)):
            data = self.app().test_client().get('/curtain-call/api/box-office?days=7').get_json()
        bo._cache.clear()
        self.assertEqual(data['window'], '90')

    def test_admin_only(self):
        user = mock.Mock(is_authenticated=True, role='user')
        with mock.patch('routes.models.is_user_system_enabled', return_value=True), \
                mock.patch('routes.models.current_user', user), \
                mock.patch.object(bo, '_load_inputs') as load:
            resp = self.app().test_client().get('/curtain-call/api/box-office')
        self.assertEqual(resp.status_code, 302)
        load.assert_not_called()

    def test_page_has_tabs(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        html = open(os.path.join(root, 'templates/curtain_call.html'), encoding='utf-8').read()
        self.assertIn('#box-office', html)
        self.assertIn('id="tab-box"', html)


if __name__ == '__main__':
    unittest.main()
