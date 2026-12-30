"""Curtain Call (database/library_cleanup.py): rules, source skipping, grace timer, backends, page."""
import os
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest import mock

import database  # noqa: F401  (app import order)
from database import library_cleanup as lc

NOW = datetime(2026, 11, 30, 12, 0, 0)


def ago(days):
    return (NOW - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')


def cfg(mode='owner', grace=14, cap=25, **rules):
    base = {r: {'enabled': False, 'days': m['default_days']} for r, m in lc.RULES.items()}
    for name, days in rules.items():
        base[name] = {'enabled': True, 'days': days}
    return {'enabled': True, 'viewer_mode': mode, 'grace_days': grace, 'max_deletes_per_run': cap, 'rules': base}


def movie(imdb='tt1', tmdb='1', added=400, title='Movie'):
    return {'key': lc.item_key('movie', imdb, tmdb), 'type': 'movie', 'imdb': imdb, 'tmdb': tmdb, 'title': title,
            'year': 2000, 'added': NOW - timedelta(days=added), 'leaf_count': 1, 'db_ids': [1]}


def show(imdb='tt2', tmdb='2', added=400, eps=10, title='Show'):
    return {'key': lc.item_key('show', imdb, tmdb), 'type': 'show', 'imdb': imdb, 'tmdb': tmdb, 'title': title,
            'year': 2000, 'added': NOW - timedelta(days=added), 'leaf_count': eps, 'db_ids': [2]}


def index(plays, viewers=('plex:1', 'plex:2'), owner='plex:1'):
    """plays: [(viewer, 'movie'|'show', imdb, last_days_ago|None, items)]"""
    idx = lc.PlayIndex(list(viewers), owner)
    for v, mt, imdb, d, items in plays:
        idx.add(v, mt, None, imdb, None if d is None else ago(d), items)
    return idx


def rules_hit(item, c, idx):
    return [r['rule'] for r in lc.evaluate_item(item, c, idx, NOW)]


class RuleTests(unittest.TestCase):
    def test_movie_watched_long_ago_owner(self):
        c = cfg(movie_watched_long_ago=365)
        self.assertEqual(rules_hit(movie(), c, index([('plex:1', 'movie', 'tt1', 400, 1)])), ['movie_watched_long_ago'])
        self.assertEqual(rules_hit(movie(), c, index([('plex:1', 'movie', 'tt1', 100, 1)])), [])
        # owner never played it: not this rule
        self.assertEqual(rules_hit(movie(), c, index([('plex:2', 'movie', 'tt1', 900, 1)])), [])

    def test_watched_long_ago_any_uses_most_recent_play_by_anyone(self):
        c = cfg('any', movie_watched_long_ago=365)
        old = [('plex:1', 'movie', 'tt1', 500, 1), ('plex:2', 'movie', 'tt1', 400, 1)]
        self.assertEqual(rules_hit(movie(), c, index(old)), ['movie_watched_long_ago'])
        recent = old + [('plex:2', 'movie', 'tt1', 10, 1)]
        self.assertEqual(rules_hit(movie(), c, index(recent)), [])

    def test_watched_long_ago_all_needs_every_viewer(self):
        c = cfg('all', movie_watched_long_ago=365)
        one = [('plex:1', 'movie', 'tt1', 500, 1)]
        self.assertEqual(rules_hit(movie(), c, index(one)), [])
        both = one + [('plex:2', 'movie', 'tt1', 450, 1)]
        self.assertEqual(rules_hit(movie(), c, index(both)), ['movie_watched_long_ago'])

    def test_play_with_unknown_date_is_not_old(self):
        c = cfg(movie_watched_long_ago=365)
        self.assertEqual(rules_hit(movie(), c, index([('plex:1', 'movie', 'tt1', None, 1)])), [])

    def test_never_watched(self):
        c = cfg(movie_never_watched=180)
        self.assertEqual(rules_hit(movie(added=200), c, index([])), ['movie_never_watched'])
        self.assertEqual(rules_hit(movie(added=100), c, index([])), [])
        # owner mode: someone else playing it doesn't matter; any mode: it does
        other = index([('plex:2', 'movie', 'tt1', 5, 1)])
        self.assertEqual(rules_hit(movie(added=200), c, other), ['movie_never_watched'])
        self.assertEqual(rules_hit(movie(added=200), cfg('any', movie_never_watched=180), other), [])
        self.assertEqual(rules_hit(movie(added=200), cfg('all', movie_never_watched=180), other), [])

    def test_never_watched_needs_known_added_date(self):
        m = movie(added=200)
        m['added'] = None
        self.assertEqual(rules_hit(m, cfg(movie_never_watched=180), index([])), [])

    def test_show_rules_do_not_hit_movies(self):
        c = cfg(show_never_watched=1, show_watched_long_ago=1, show_fully_watched=0)
        self.assertEqual(rules_hit(movie(), c, index([])), [])

    def test_show_fully_watched_modes(self):
        s = show(eps=10)
        owner = index([('plex:1', 'show', 'tt2', 5, 10)])
        self.assertEqual(rules_hit(s, cfg(show_fully_watched=0), owner), ['show_fully_watched'])
        partial = index([('plex:1', 'show', 'tt2', 5, 9)])
        self.assertEqual(rules_hit(s, cfg(show_fully_watched=0), partial), [])
        # any: one viewer finishing is enough; all: both must
        other = index([('plex:2', 'show', 'tt2', 5, 10)])
        self.assertEqual(rules_hit(s, cfg('any', show_fully_watched=0), other), ['show_fully_watched'])
        self.assertEqual(rules_hit(s, cfg('all', show_fully_watched=0), other), [])
        both = index([('plex:1', 'show', 'tt2', 5, 10), ('plex:2', 'show', 'tt2', 5, 12)])
        self.assertEqual(rules_hit(s, cfg('all', show_fully_watched=0), both), ['show_fully_watched'])

    def test_show_fully_watched_waits_n_days_after_last_play(self):
        s = show(eps=10)
        idx = index([('plex:1', 'show', 'tt2', 20, 10)])
        self.assertEqual(rules_hit(s, cfg(show_fully_watched=30), idx), [])
        self.assertEqual(rules_hit(s, cfg(show_fully_watched=10), idx), ['show_fully_watched'])

    def test_no_selected_viewer_matches_nothing(self):
        idx = index([], owner=None)
        self.assertEqual(rules_hit(movie(added=999), cfg(movie_never_watched=1), idx), [])

    def test_matches_by_tmdb_when_imdb_differs(self):
        idx = lc.PlayIndex(['plex:1'], 'plex:1')
        idx.add('plex:1', 'movie', '1', None, ago(500), 1)
        self.assertEqual(rules_hit(movie(imdb=''), cfg(movie_watched_long_ago=365), idx), ['movie_watched_long_ago'])


class CandidateTests(unittest.TestCase):
    def test_grouped_from_db_rows(self):
        rows = [
            {'id': 1, 'type': 'movie', 'imdb_id': 'tt1', 'tmdb_id': '1', 'title': 'M', 'year': 2001,
             'added': '2025-01-01 10:00:00'},
            {'id': 2, 'type': 'episode', 'imdb_id': 'tt9', 'tmdb_id': '9', 'title': 'S', 'year': 2010,
             'season_number': 1, 'episode_number': 1, 'added': '2025-03-01 10:00:00.123456'},
            {'id': 3, 'type': 'episode', 'imdb_id': 'tt9', 'tmdb_id': '9', 'title': 'S', 'year': 2010,
             'season_number': 1, 'episode_number': 1, 'added': '2025-02-01 10:00:00'},  # second version
            {'id': 4, 'type': 'episode', 'imdb_id': 'tt9', 'tmdb_id': '9', 'title': 'S', 'year': 2010,
             'season_number': 1, 'episode_number': 2, 'added': '2025-04-01 10:00:00'},
            {'id': 5, 'type': 'movie', 'imdb_id': None, 'tmdb_id': None, 'title': 'No ids'},
        ]
        got = {c['key']: c for c in lc.build_candidates(rows)}
        self.assertEqual(set(got), {'movie:tt1', 'show:tt9'})
        self.assertEqual(got['show:tt9']['leaf_count'], 2)       # versions count once
        self.assertEqual(got['show:tt9']['db_ids'], [2, 3, 4])
        self.assertEqual(got['show:tt9']['added'], datetime(2025, 2, 1, 10, 0, 0))  # earliest
        self.assertEqual(got['movie:tt1']['leaf_count'], 1)


class ExclusionTests(unittest.TestCase):
    def test_match_by_type_and_id(self):
        ex = [{'type': 'movie', 'imdb': 'tt1', 'tmdb': ''}]
        self.assertTrue(lc.is_excluded(movie(), ex))
        self.assertFalse(lc.is_excluded(show(imdb='tt1'), ex))
        self.assertTrue(lc.is_excluded(movie(imdb='x', tmdb='1'), [{'type': 'movie', 'imdb': '', 'tmdb': '1'}]))


class GraceTests(unittest.TestCase):
    def match(self, *items):
        return {i['key']: {'item': i, 'reasons': [{'rule': 'r', 'text': 'why'}]} for i in items}

    def test_flag_wait_then_delete_and_reset(self):
        m = movie()
        r = lc.plan_grace(self.match(m), {}, NOW, 14, 25)
        self.assertEqual(r['due'], [])
        flagged = r['flagged']
        r = lc.plan_grace(self.match(m), flagged, NOW + timedelta(days=13), 14, 25)
        self.assertEqual(r['due'], [])
        r = lc.plan_grace(self.match(m), flagged, NOW + timedelta(days=14), 14, 25)
        self.assertEqual(r['due'], [m['key']])
        # stops matching: dropped, and a later match starts a new timer
        r = lc.plan_grace({}, flagged, NOW + timedelta(days=10), 14, 25)
        self.assertEqual(r['flagged'], {})
        r = lc.plan_grace(self.match(m), r['flagged'], NOW + timedelta(days=20), 14, 25)
        self.assertEqual(r['due'], [])

    def test_cap_takes_oldest_first(self):
        items = [movie(imdb=f'tt{i}', tmdb=str(i)) for i in range(4)]
        prev = {}
        for n, it in enumerate(items):
            prev[it['key']] = {'first_flagged': (NOW - timedelta(days=30 - n)).strftime('%Y-%m-%dT%H:%M:%S')}
        r = lc.plan_grace(self.match(*items), prev, NOW, 14, 2)
        self.assertEqual(r['due'], [items[0]['key'], items[1]['key']])
        self.assertEqual(r['deferred'], [items[2]['key'], items[3]['key']])


class _Env(unittest.TestCase):
    """Run _run() with everything outside the module faked."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        p = mock.patch.object(lc, '_STATE_FILE', os.path.join(self.tmp, 'state.json'))
        p.start()
        self.addCleanup(p.stop)
        from database import manual_blacklist as mb
        self.mb = mb
        for p in (mock.patch.object(mb, 'BLACKLIST_FILE', os.path.join(self.tmp, 'manual_blacklist.json')),
                  mock.patch.object(mb, '_cached_blacklist', None), mock.patch.object(mb, '_cached_mtime', None)):
            p.start()
            self.addCleanup(p.stop)
        self.backend = mock.Mock(name='backend')
        self.manager = mock.Mock()
        self.manager.delete_multiple_items.return_value = {'success': True, 'deleted_count': 1, 'errors': []}
        self.rows = {}
        self.candidates = []
        self.idx = index([])
        self.server = 'plex'
        self.config = cfg(movie_never_watched=180)
        for target, kw in [
            ('load_config', {'side_effect': lambda overrides=None: self.config}),
            ('detect_server', {'side_effect': lambda: self.server}),
            ('get_backend', {'side_effect': lambda server=None: self.backend}),
            ('_load_candidates', {'side_effect': lambda: self.candidates}),
            ('_load_play_index', {'side_effect': lambda: self.idx}),
            ('_rows_for_item', {'side_effect': lambda item: self.rows.get(item['key'], [])}),
            ('_make_manager', {'side_effect': lambda: self.manager}),
            ('_queue_paused', {'side_effect': lambda reason: _noop()}),
        ]:
            p = mock.patch.object(lc, target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def run_at(self, days, dry=False):
        return lc._run(dry, NOW + timedelta(days=days))


@contextmanager
def _noop():
    yield


class RunTests(_Env):
    def setUp(self):
        super().setUp()
        self.m = movie(added=300)
        self.candidates = [self.m]
        self.rows = {self.m['key']: [11, 12]}

    def test_flag_then_grace_then_delete(self):
        out = self.run_at(0)
        self.assertEqual([f['action'] for f in out['flagged']], ['leaving'])
        self.manager.delete_multiple_items.assert_not_called()
        self.assertIn(self.m['key'], lc._load_state()['flagged'])
        self.backend.sync.assert_called_once()
        self.run_at(13)
        self.manager.delete_multiple_items.assert_not_called()
        out = self.run_at(14)
        self.assertEqual(len(out['deleted']), 1)
        kw = self.manager.delete_multiple_items.call_args.kwargs
        self.assertEqual(kw['item_ids'], [11, 12])
        self.assertEqual((kw['blacklist'], kw['remove_from_content_source'], kw['delete_from_media_server'],
                          kw['delete_files'], kw['delete_symlinks'], kw['clear_cache'],
                          kw['remove_original_files'], kw['remove_climount_entries'], kw['delete_from_debrid']),
                         (False, False, True, True, True, False, True, True, True))
        self.assertEqual(kw['plex_deletion_type'], 'movie')
        self.assertNotIn(self.m['key'], lc._load_state()['flagged'])

    def test_non_plex_servers_get_no_plex_title_params(self):
        for server in ('jellyfin', 'silo'):
            self.server = server
            lc._save_state({})
            self.run_at(0)
            self.manager.delete_multiple_items.reset_mock()
            self.run_at(15)
            kw = self.manager.delete_multiple_items.call_args.kwargs
            self.assertNotIn('plex_deletion_type', kw)

    def test_timer_resets_when_it_stops_matching(self):
        self.run_at(0)
        self.idx = index([('plex:1', 'movie', 'tt1', 1, 1)])   # watched again
        self.run_at(10)
        self.assertEqual(lc._load_state()['flagged'], {})
        self.idx = index([])
        self.run_at(20)    # matches again, 20 days after the first flag
        self.manager.delete_multiple_items.assert_not_called()
        self.assertEqual(lc._load_state()['flagged'][self.m['key']]['first_flagged'][:10],
                         (NOW + timedelta(days=20)).strftime('%Y-%m-%d'))

    def test_exclusion_made_during_a_run_survives_and_blocks_the_delete(self):
        self.run_at(0)
        real_index = self.idx

        def index_then_exclude():
            # the page excludes the title after this run already read the state file
            lc.add_exclusion('movie', imdb=self.m['imdb'], title='Kept')
            return real_index
        with mock.patch.object(lc, '_load_play_index', side_effect=index_then_exclude):
            out = self.run_at(14)
        self.manager.delete_multiple_items.assert_not_called()
        self.assertEqual(out['deleted'], [])
        self.assertEqual([f['action'] for f in out['flagged']], ['excluded'])
        state = lc._load_state()
        self.assertEqual([e['imdb'] for e in state['exclusions']], [self.m['imdb']])
        self.assertNotIn(self.m['key'], state['flagged'])

    def test_allow_again_during_a_run_is_not_overwritten(self):
        lc._save_state({'deleted': [{'key': 'movie:tt9', 'title': 'Old', 'blocked_id': 'tt9'}]})
        self.run_at(0)

        def delete_and_allow(**kw):
            lc.allow_again('movie:tt9')   # clicked on the page mid-run
            return {'success': True, 'deleted_count': 1, 'errors': []}
        self.manager.delete_multiple_items.side_effect = delete_and_allow
        self.run_at(14)
        deleted = lc._load_state()['deleted']
        self.assertEqual([d['key'] for d in deleted], [self.m['key'], 'movie:tt9'])
        old = deleted[1]
        self.assertIsNone(old['blocked_id'])
        self.assertIn('allowed_at', old)

    def test_deleted_title_is_blacklisted_so_sources_cannot_readd_it(self):
        self.run_at(0)
        out = self.run_at(14)
        self.assertTrue(out['deleted'][0]['blocked'])
        entry = self.mb.get_manual_blacklist()['tt1']
        self.assertEqual((entry['media_type'], entry['added_by']), ('movie', 'Curtain Call'))
        self.assertTrue(self.mb.is_blacklisted('tt1'))  # what content-source intake checks
        rec = lc.get_status()['deleted'][0]
        self.assertEqual((rec['title'], rec['blocked_id']), (self.m['title'], 'tt1'))
        res = lc.allow_again(rec['key'])
        self.assertTrue(res['success'])
        self.assertFalse(self.mb.is_blacklisted('tt1'))
        self.assertIsNone(lc.get_status()['deleted'][0]['blocked_id'])

    def test_deleted_show_is_blacklisted_for_every_season(self):
        sh = show(imdb='tt9', tmdb='9', added=300)
        self.candidates, self.rows = [sh], {sh['key']: [5]}
        self.config = cfg(show_never_watched=180)
        self.run_at(0)
        self.run_at(14)
        entry = self.mb.get_manual_blacklist()['tt9']
        self.assertEqual((entry['media_type'], entry['seasons']), ('episode', []))
        self.assertTrue(self.mb.is_blacklisted('tt9', 7))  # a future season is blocked too

    def test_allow_again_never_removes_your_own_blacklist_entry(self):
        self.mb.add_to_manual_blacklist('tt1', 'movie', 'Mine', '2000')
        self.run_at(0)
        out = self.run_at(14)
        self.assertEqual(out['errors'], [])
        rec = lc.get_status()['deleted'][0]
        self.assertTrue(rec['blocked_by_you'])
        lc.allow_again(rec['key'])
        self.assertTrue(self.mb.is_blacklisted('tt1'))
        self.assertNotIn('added_by', self.mb.get_manual_blacklist()['tt1'])

    def test_excluded_is_never_flagged(self):
        lc._save_state({'exclusions': [{'type': 'movie', 'imdb': 'tt1', 'tmdb': ''}]})
        out = self.run_at(0)
        self.assertEqual((out['flagged'], out['skipped']['excluded']), ([], 1))

    def test_blacklist_entry_carries_tmdb_id_for_seerr(self):
        self.run_at(0)
        self.run_at(14)
        entry = self.mb.get_manual_blacklist()['tt1']
        self.assertEqual(entry['tmdb_id'], '1')
        self.assertTrue(entry['added_at'])
        self.assertEqual(self.mb.find_by_tmdb('1', 'movie')[0], 'tt1')
        self.assertEqual(self.mb.find_by_tmdb('1', 'tv'), (None, None))  # TMDB ids repeat across types

    def test_no_db_rows_means_no_delete(self):
        self.rows = {}
        self.run_at(0)
        out = self.run_at(20)
        self.manager.delete_multiple_items.assert_not_called()
        self.assertTrue(any('no Clyde database rows' in e for e in out['errors']))

    def test_max_deletes_cap(self):
        items = [movie(imdb=f'tt{i}', tmdb=str(i), added=300) for i in range(1, 6)]
        self.candidates = items
        self.rows = {i['key']: [n] for n, i in enumerate(items, 1)}
        self.config = cfg(cap=2, movie_never_watched=180)
        self.run_at(0)
        out = self.run_at(15)
        self.assertEqual(len(out['deleted']), 2)
        self.assertEqual(self.manager.delete_multiple_items.call_count, 2)
        out = self.run_at(16)
        self.assertEqual(len(out['deleted']), 2)

    def test_failed_deletion_keeps_the_flag(self):
        self.manager.delete_multiple_items.return_value = {'success': False, 'errors': ['plex down']}
        self.run_at(0)
        out = self.run_at(15)
        self.assertEqual(out['deleted'], [])
        self.assertIn(self.m['key'], lc._load_state()['flagged'])

    def test_preview_writes_and_deletes_nothing(self):
        self.run_at(0)
        before = lc._load_state()
        out = self.run_at(20, dry=True)
        self.assertEqual(out['flagged'][0]['action'], 'delete')
        self.manager.delete_multiple_items.assert_not_called()
        self.backend.sync.assert_called_once()   # only the real run synced
        self.assertEqual(lc._load_state(), before)

    def test_disabled_is_a_noop_and_drops_the_collection(self):
        self.run_at(0)
        self.backend.reset_mock()
        lc._save_state(dict(lc._load_state(), managed={'1|Leaving Soon': {'rk': '5', 'adopted': False}}))
        self.config = dict(self.config, enabled=False)
        out = self.run_at(30)
        self.assertEqual(out['message'], 'Library cleanup is off')
        self.backend.drop.assert_called_once()
        self.manager.delete_multiple_items.assert_not_called()
        self.assertEqual(lc._load_state()['flagged'], {})

    def test_disabled_fresh_install_touches_nothing(self):
        self.config = dict(self.config, enabled=False)
        self.run_at(0)
        self.backend.drop.assert_not_called()
        self.assertFalse(os.path.exists(lc._STATE_FILE))

    def test_no_watch_history_changes_nothing(self):
        self.idx = None
        out = self.run_at(0)
        self.assertFalse(out['success'])
        self.assertFalse(os.path.exists(lc._STATE_FILE))

    def test_display_backend_failure_keeps_flags_and_still_deletes_on_time(self):
        self.backend.sync.side_effect = RuntimeError('collections api down')
        out = self.run_at(0)
        self.assertIn(self.m['key'], lc._load_state()['flagged'])
        self.assertTrue(any('Leaving Soon collection' in e for e in out['errors']))
        self.run_at(5)
        self.manager.delete_multiple_items.assert_not_called()   # grace not over
        out = self.run_at(14)
        self.assertEqual(len(out['deleted']), 1)

    def test_silo_tracks_flags_without_any_collection_call(self):
        self.server = 'silo'
        self.backend = lc._NoBackend()
        with mock.patch('utilities.jellyfin_direct._request') as jf, \
                mock.patch('database.plex_collections._get_plex_credentials') as plex:
            out = self.run_at(0)
            self.assertEqual(out['flagged'][0]['action'], 'leaving')
            self.assertIn(self.m['key'], lc._load_state()['flagged'])
            out = self.run_at(14)
            self.assertEqual(len(out['deleted']), 1)
            jf.assert_not_called()
            plex.assert_not_called()


class DetectServerTests(unittest.TestCase):
    def detect(self, settings, silo=False, dm_jellyfin=False):
        def get(section, key=None, default=None):
            return settings.get((section, key), default)
        with mock.patch.object(lc, 'get_setting', side_effect=get), \
                mock.patch('utilities.silo_functions.is_silo_selected', return_value=silo), \
                mock.patch('utilities.direct_mount.is_direct_mount_jellyfin', return_value=dm_jellyfin):
            return lc.detect_server()

    def test_servers(self):
        self.assertEqual(self.detect({}), 'plex')
        self.assertEqual(self.detect({}, silo=True), 'silo')
        self.assertEqual(self.detect({}, dm_jellyfin=True), 'jellyfin')
        self.assertEqual(self.detect({('File Management', 'file_collection_management'): 'Symlinked/Local',
                                      ('File Management', 'media_server_type'): 'jellyfin'}), 'jellyfin')
        self.assertEqual(self.detect({('File Management', 'file_collection_management'): 'Symlinked/Local',
                                      ('File Management', 'media_server_type'): 'plex'}), 'plex')


class _Resp:
    def __init__(self, data=None):
        self._d = data if data is not None else {}

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


class JellyfinBackendTests(unittest.TestCase):
    def backend_with(self, handler):
        calls = []

        def fake(method, path, **kw):
            calls.append((method, path, kw.get('params') or {}))
            return _Resp(handler(method, path, kw.get('params') or {}))
        p = mock.patch('utilities.jellyfin_direct._request', side_effect=fake)
        p.start()
        self.addCleanup(p.stop)
        return lc._JellyfinBackend(), calls

    @staticmethod
    def library(method, path, params):
        if method == 'GET' and path == '/Items' and params.get('IncludeItemTypes') == 'Movie':
            return {'Items': [{'Id': 'jf-m1', 'ProviderIds': {'Imdb': 'tt1', 'Tmdb': '1'}}], 'TotalRecordCount': 1}
        if method == 'GET' and path == '/Items' and params.get('IncludeItemTypes') == 'Series':
            return {'Items': [{'Id': 'jf-s2', 'ProviderIds': {'Tmdb': '2'}}], 'TotalRecordCount': 1}
        return {'Items': []}

    def test_creates_boxset_with_provider_id_matches(self):
        def handler(method, path, params):
            if method == 'POST' and path == '/Collections':
                return {'Id': 'coll1'}
            return self.library(method, path, params)
        b, calls = self.backend_with(handler)
        state = {}
        b.sync([movie(), show(imdb='', tmdb='2'), movie(imdb='tt404', tmdb='404')], state)
        create = [c for c in calls if c[0] == 'POST' and c[1] == '/Collections'][0]
        self.assertEqual(create[2]['Name'], 'Leaving Soon')
        self.assertEqual(sorted(create[2]['Ids'].split(',')), ['jf-m1', 'jf-s2'])
        self.assertEqual(state['jellyfin_collection_id'], 'coll1')

    def test_updates_existing_collection(self):
        def handler(method, path, params):
            if method == 'GET' and params.get('Ids') == 'coll1':
                return {'Items': [{'Id': 'coll1'}]}
            if method == 'GET' and params.get('ParentId') == 'coll1':
                return {'Items': [{'Id': 'jf-s2'}]}
            return self.library(method, path, params)
        b, calls = self.backend_with(handler)
        state = {'jellyfin_collection_id': 'coll1'}
        b.sync([movie()], state)
        self.assertIn(('POST', '/Collections/coll1/Items', {'Ids': 'jf-m1'}), calls)
        self.assertIn(('DELETE', '/Collections/coll1/Items', {'Ids': 'jf-s2'}), calls)

    def test_drop_deletes_the_boxset(self):
        def handler(method, path, params):
            if method == 'GET' and params.get('Ids') == 'coll1':
                return {'Items': [{'Id': 'coll1'}]}
            return {}
        b, calls = self.backend_with(handler)
        state = {'jellyfin_collection_id': 'coll1'}
        b.drop(state)
        self.assertIn(('DELETE', '/Items/coll1', {}), calls)
        self.assertNotIn('jellyfin_collection_id', state)


class PlexBackendTests(unittest.TestCase):
    def test_maps_db_items_to_rating_keys_and_reconciles_owned_collection(self):
        b = lc._PlexBackend()
        ctx = {'plex_url': 'http://p', 'token': 't', 'machine_id': 'm',
               'sections': {'1': {'type': 'movie', 'title': 'Movies'}, '2': {'type': 'show', 'title': 'TV'}},
               'collections': {}, 'summary': {'created': 0, 'added': 0, 'removed': 0, 'deleted': 0, 'errors': []}}
        id_map = {'tt1': '100', 'tmdb:2': '200'}
        with mock.patch.object(b, '_ctx', return_value=ctx), \
                mock.patch('database.plex_collections._get_section_id_map', side_effect=lambda u, t, k, ty: id_map), \
                mock.patch('database.plex_preset_collections._section_collections',
                           return_value={}), \
                mock.patch('database.plex_preset_collections._reconcile',
                           side_effect=lambda c, sk, *a: f'{sk}|Leaving Soon') as rec:
            state = {}
            b.sync([movie(), show(imdb='', tmdb='2')], state)
        calls = {c.args[1]: c.args for c in rec.call_args_list}
        self.assertEqual(calls['1'][4], ['100'])      # movie section: desired ratingKeys
        self.assertEqual(calls['2'][4], ['200'])
        self.assertEqual(ctx['summary']['deleted'], 0)

    def test_foreign_leaving_soon_is_never_touched(self):
        b = lc._PlexBackend()
        ctx = {'plex_url': 'http://p', 'token': 't', 'machine_id': 'm',
               'sections': {'1': {'type': 'movie', 'title': 'Movies'}},
               'collections': {}, 'summary': {'created': 0, 'added': 0, 'removed': 0, 'deleted': 0, 'errors': []}}
        with mock.patch.object(b, '_ctx', return_value=ctx), \
                mock.patch('database.plex_collections._get_section_id_map', return_value={'tt1': '100'}), \
                mock.patch('database.plex_preset_collections._section_collections',
                           return_value={'Leaving Soon': '77'}), \
                mock.patch('database.plex_preset_collections._reconcile') as rec, \
                mock.patch('database.plex_preset_collections._drop_collection') as drop:
            state = {}
            with self.assertRaises(RuntimeError):
                b.sync([movie()], state)
        rec.assert_not_called()
        drop.assert_not_called()
        self.assertEqual(state.get('managed'), {})


class PageTests(unittest.TestCase):
    def app(self):
        from flask import Flask
        from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
        from routes.curtain_call_routes import curtain_call_bp
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        app = Flask(__name__)
        app.jinja_loader = ChoiceLoader([
            DictLoader({'base.html': '{% block head %}{% endblock %}{% block content %}{% endblock %}'
                                     '{% block scripts %}{% endblock %}'}),
            FileSystemLoader(os.path.join(root, 'templates'))])
        app.register_blueprint(curtain_call_bp)
        return app

    def test_page_renders_for_admin(self):
        with mock.patch('routes.models.is_user_system_enabled', return_value=False):
            resp = self.app().test_client().get('/curtain-call')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'Curtain Call', resp.data)
        self.assertIn(b'Leaving Soon', resp.data)

    def test_non_admin_is_redirected(self):
        app = self.app()
        app.add_url_rule('/unauth', 'auth.unauthorized', lambda: 'no')
        user = mock.Mock(is_authenticated=True, role='user')
        with mock.patch('routes.models.is_user_system_enabled', return_value=True), \
                mock.patch('routes.models.current_user', user):
            resp = app.test_client().get('/curtain-call')
        self.assertEqual(resp.status_code, 302)

    def test_nav_links_exist(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        base = open(os.path.join(root, 'templates/base.html'), encoding='utf-8').read()
        self.assertEqual(base.count("url_for('curtain_call.page')"), 2)           # desktop + mobile
        self.assertIn("('curtain_call.page', 'Curtain Call')", base)               # settings sidebar
        self.assertIn("'Curtain Call': '<svg", base)                               # icon map
        self.assertIn('fa-masks-theater', base)
        tools = open(os.path.join(root, 'templates/tools.html'), encoding='utf-8').read()
        self.assertIn("url_for('curtain_call.page')", tools)
        self.assertEqual(self.app().test_request_context().app.url_map.bind('x').build('curtain_call.page'),
                         '/curtain-call')


if __name__ == '__main__':
    unittest.main()


class SafetyGuardTests(unittest.TestCase):
    def test_foreign_jellyfin_boxset_blocks_create_and_is_not_deleted(self):
        calls = []

        def fake(method, path, **kw):
            params = kw.get('params') or {}
            calls.append((method, path, params))
            if path == '/Items' and params.get('IncludeItemTypes') == 'Movie':
                body = {'Items': [{'Id': 'jf-m1', 'ProviderIds': {'Imdb': 'tt1'}}], 'TotalRecordCount': 1}
            elif path == '/Items' and params.get('IncludeItemTypes') == 'BoxSet':
                body = {'Items': [{'Id': 'theirs', 'Name': 'Leaving Soon'}]}
            else:
                body = {'Items': []}
            r = mock.Mock()
            r.json.return_value = body
            r.raise_for_status.return_value = None
            return r
        with mock.patch('utilities.jellyfin_direct._request', side_effect=fake):
            b = lc._JellyfinBackend()
            with self.assertRaises(RuntimeError):
                b.sync([movie()], {})
            b.drop({})
        self.assertFalse([c for c in calls if c[0] in ('POST', 'DELETE')])

    def test_stale_viewer_history_changes_nothing(self):
        import tempfile
        from datetime import datetime, timedelta
        with tempfile.NamedTemporaryFile(suffix='.db') as f:
            old = (datetime.now() - timedelta(days=5)).timestamp()
            os.utime(f.name, (old, old))
            with mock.patch('utilities.viewer_history._db_path', return_value=f.name):
                self.assertIsNotNone(lc._history_stale(datetime.now()))
            now_ts = datetime.now().timestamp()
            os.utime(f.name, (now_ts, now_ts))
            with mock.patch('utilities.viewer_history._db_path', return_value=f.name):
                self.assertIsNone(lc._history_stale(datetime.now()))


class ConfigTests(unittest.TestCase):
    def test_default_viewer_mode_is_everyone(self):
        with mock.patch.object(lc, 'get_setting', side_effect=lambda s, k, d=None: d):
            self.assertEqual(lc.load_config()['viewer_mode'], 'all')

    def test_preview_overrides_beat_saved_settings(self):
        saved = {'movie_never_watched_enabled': False, 'viewer_mode': 'owner', 'enabled': False}
        with mock.patch.object(lc, 'get_setting', side_effect=lambda s, k, d=None: saved.get(k, d)):
            cfg = lc.load_config({'movie_never_watched_enabled': True, 'movie_never_watched_days': 90})
            self.assertTrue(cfg['rules']['movie_never_watched']['enabled'])
            self.assertEqual(cfg['rules']['movie_never_watched']['days'], 90)
            self.assertEqual(cfg['viewer_mode'], 'owner')  # not overridden: saved value
            self.assertFalse(lc.load_config()['rules']['movie_never_watched']['enabled'])

    def test_overrides_ignored_outside_preview(self):
        with mock.patch.object(lc, '_run', return_value={'success': True}) as run:
            lc.run_library_cleanup(dry_run=False, overrides={'enabled': True})
        self.assertIsNone(run.call_args[1]['overrides'])


class SeerrReRequestTests(unittest.TestCase):
    """Intake: TMDB-only Seerr items hit Curtain Call's entries; a newer request lifts them."""

    def setUp(self):
        from database import manual_blacklist as mb
        self.mb = mb
        tmp = tempfile.mkdtemp()
        for p in (mock.patch.object(mb, 'BLACKLIST_FILE', os.path.join(tmp, 'bl.json')),
                  mock.patch.object(mb, '_cached_blacklist', None), mock.patch.object(mb, '_cached_mtime', None)):
            p.start()
            self.addCleanup(p.stop)
        from database import wanted_items as wi
        self.wi = wi
        mb.add_to_manual_blacklist('tt1', 'movie', 'Gone', '2000', added_by='Curtain Call', tmdb_id='55')
        self.added_at = datetime.fromisoformat(mb.get_manual_blacklist()['tt1']['added_at'])

    def key(self, **item):
        return self.wi._blacklist_key_for(item, None)

    def test_tmdb_only_item_is_blocked_by_type(self):
        self.assertEqual(self.key(tmdb_id='55', media_type='movie'), 'tt1')
        self.assertIsNone(self.key(tmdb_id='55', media_type='tv'))

    def test_old_request_stays_blocked(self):
        old = (self.added_at - timedelta(days=30)).isoformat()
        self.assertFalse(self.wi._lift_for_new_request('tt1', {'requested_at': old}))
        self.assertTrue(self.mb.is_blacklisted('tt1'))

    def test_new_request_lifts_curtain_call_entry(self):
        new = (self.added_at + timedelta(minutes=5)).astimezone().isoformat()
        self.assertTrue(self.wi._lift_for_new_request('tt1', {'requested_at': new}))
        self.assertFalse(self.mb.is_blacklisted('tt1'))

    def test_new_request_never_lifts_your_own_entry(self):
        self.mb.add_to_manual_blacklist('tt2', 'movie', 'Mine', '2000')
        self.assertFalse(self.wi._lift_for_new_request('tt2', {'requested_at': '2999-01-01T00:00:00Z'}))
        self.assertTrue(self.mb.is_blacklisted('tt2'))

    def test_items_without_request_date_stay_blocked(self):
        self.assertFalse(self.wi._lift_for_new_request('tt1', {}))


# ── Opt-in Plex watchlist protection ─────────────────────────────────────────

def wl_entry(imdb, mt='movie', days=0, tmdb=None):
    data = {'imdb_id': imdb, 'media_type': mt}
    if tmdb:
        data['tmdb_id'] = tmdb
    return {'timestamp': NOW - timedelta(days=days), 'data': data}


class WatchlistIndexTests(unittest.TestCase):
    def build(self, sources, caches):
        return lc.build_watchlist_index(sources, caches, NOW)

    def test_fresh_entry_protects_old_entry_does_not(self):
        idx = self.build({'My Plex Watchlist_1': {'enabled': True}},
                         {'My Plex Watchlist_1': {'a': wl_entry('tt1'), 'b': wl_entry('tt2', days=5)}})
        self.assertEqual(idx.sources_for(movie()), ['My Plex Watchlist_1'])
        self.assertEqual(idx.sources_for(movie(imdb='tt2', tmdb='2')), [])
        self.assertEqual(idx.warnings, [])

    def test_only_enabled_plex_watchlist_sources_count(self):
        caches = {sid: {'a': wl_entry('tt1')} for sid in
                  ('Overseerr_1', 'Trakt Watchlist_1', 'Plex Friends Watchlist_1', 'Other Plex Watchlist_2')}
        idx = self.build({'Overseerr_1': {'enabled': True}, 'Trakt Watchlist_1': {'enabled': True},
                          'Plex Friends Watchlist_1': {'enabled': 'false'},
                          'Other Plex Watchlist_2': {'enabled': 'True', 'display_name': 'Sam'}}, caches)
        self.assertEqual(idx.sources_for(movie()), ['Sam'])

    def test_media_type_must_match(self):
        idx = self.build({'My Plex Watchlist_1': {'enabled': True}},
                         {'My Plex Watchlist_1': {'a': wl_entry('tt1', mt='tv')}})
        self.assertEqual(idx.sources_for(movie()), [])
        self.assertEqual(idx.sources_for(show(imdb='tt1')), ['My Plex Watchlist_1'])

    def test_tmdb_only_and_key_fallback(self):
        idx = self.build({'My Plex Watchlist_1': {'enabled': True}},
                         {'My Plex Watchlist_1': {'tmdb_77_movie_My Plex Watchlist_1':
                                                  {'timestamp': NOW, 'data': {}}}})
        self.assertEqual(idx.sources_for(movie(imdb=None, tmdb='77')), ['My Plex Watchlist_1'])

    def test_stale_source_keeps_everything_it_listed(self):
        idx = self.build({'My Plex Watchlist_1': {'enabled': True}},
                         {'My Plex Watchlist_1': {'a': wl_entry('tt1', days=10), 'b': wl_entry('tt2', days=40)}})
        self.assertEqual(idx.sources_for(movie(imdb='tt2', tmdb='2')), ['My Plex Watchlist_1'])
        self.assertEqual(len(idx.warnings), 1)

    def test_never_checked_source_warns_and_protects_nothing(self):
        idx = self.build({'My Plex Watchlist_1': {'enabled': True}}, {'My Plex Watchlist_1': None})
        self.assertEqual(idx.sources_for(movie()), [])
        self.assertEqual(len(idx.warnings), 1)


class WatchlistRunTests(_Env):
    def setUp(self):
        super().setUp()
        self.m = movie(added=300)
        self.candidates = [self.m]
        self.rows = {self.m['key']: [11]}
        self.wl = lc.WatchlistIndex()
        p = mock.patch.object(lc, '_load_watchlist_index', side_effect=lambda now: self.wl)
        self.load_wl = p.start()
        self.addCleanup(p.stop)

    def test_off_by_default_ignores_watchlists(self):
        self.wl.add('movie', 'tt1', None, 'My Plex Watchlist_1')
        out = self.run_at(0)
        self.load_wl.assert_not_called()
        self.assertEqual([f['action'] for f in out['flagged']], ['leaving'])
        self.assertFalse(out['watchlist_protection'])

    def test_on_keeps_watchlisted_title_and_resets_its_timer(self):
        self.run_at(0)
        self.assertIn(self.m['key'], lc._load_state()['flagged'])
        self.config['protect_plex_watchlist'] = True
        self.wl.add('movie', 'tt1', None, 'My Plex Watchlist_1')
        out = self.run_at(20)
        self.manager.delete_multiple_items.assert_not_called()
        self.assertEqual(out['flagged'], [])
        self.assertEqual(out['skipped'], {'excluded': 0, 'watchlist': 1})
        self.assertEqual(out['on_watchlist'][0]['sources'], ['My Plex Watchlist_1'])
        self.assertEqual(lc._load_state()['flagged'], {})

    def test_on_still_deletes_titles_not_on_a_watchlist(self):
        self.config['protect_plex_watchlist'] = True
        self.wl.add('movie', 'tt999', None, 'My Plex Watchlist_1')
        self.wl.warnings.append('a warning')
        self.run_at(0)
        out = self.run_at(14)
        self.assertEqual(len(out['deleted']), 1)
        self.assertEqual(lc._load_state()['last_summary']['warnings'], ['a warning'])
