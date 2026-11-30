"""Clyde Recommends: engine, plex.tv filter merge/restore, Plex rows, Jellyfin playlists, rotation isolation."""
import os
import tempfile
import unittest
from xml.sax.saxutils import quoteattr
from datetime import datetime
from unittest import mock
from urllib.parse import urlparse

import database  # noqa: F401  (app import order)
from database import plex_clyde_recommends as pcr
from database import plex_preset_collections as ppc
from utilities import clyde_recommends as cr
from utilities import clyde_recommends_emby as cre
from tests.plex.test_preset_home_rotation import FakePlex, _managed, T0

NOW = datetime(2026, 12, 1, 8, 0, 0)


def lib(*specs):
    return [{'key': (mt, str(i)), 'title': f'{mt}{i}', 'collected_at': f'2026-01-{day:02d}', 'episodes': eps}
            for mt, i, day, eps in specs]


def seed(key, weight=1.0):
    return {'key': key, 'weight': weight, 'title': 'Seed', 'verb': 'watched'}


class EngineTests(unittest.TestCase):
    def test_only_library_titles(self):
        out = cr.rank_for_viewer(lib(('movie', 1, 1, 1)), {},
                                 [(seed(('movie', '9')), [{'id': 1}, {'id': 2}, {'id': 3}])])
        self.assertEqual([o['key'] for o in out], [('movie', '1')])

    def test_watched_movie_and_finished_show_drop_partial_stays(self):
        library = lib(('movie', 1, 1, 1), ('movie', 2, 2, 1), ('tv', 10, 3, 10), ('tv', 11, 4, 10))
        watched = {('movie', '1'): {'items': 1}, ('tv', '10'): {'items': 10}, ('tv', '11'): {'items': 3}}
        recs = [(seed(('movie', '9')), [{'id': 1}, {'id': 2}])]
        out = cr.rank_for_viewer(library, watched, recs)
        keys = [o['key'] for o in out]
        self.assertNotIn(('movie', '1'), keys)
        self.assertNotIn(('tv', '10'), keys)
        self.assertIn(('tv', '11'), keys)
        self.assertEqual(next(o for o in out if o['key'] == ('tv', '11'))['reason'], 'Continue tv11')

    def test_score_order_then_server_popularity_not_date_added(self):
        # 3 is the newest addition but nobody watched it; 4 was watched by two people, 5 by one
        library = lib(('movie', 1, 1, 1), ('movie', 2, 2, 1), ('movie', 3, 9, 1), ('movie', 4, 5, 1),
                      ('movie', 5, 6, 1))
        recs = [(seed(('movie', '9'), 2.0), [{'id': 2}, {'id': 1}])]
        popular = {('movie', '4'): (2, 3), ('movie', '5'): (1, 8)}
        out = cr.rank_for_viewer(library, {}, recs, popular=popular)
        self.assertEqual([o['key'][1] for o in out], ['2', '1', '4', '5', '3'])
        self.assertEqual([o['reason'] for o in out[2:]],
                         ['Popular on this server', 'Popular on this server', 'In your library'])

    def test_available_filter(self):
        out = cr.rank_for_viewer(lib(('movie', 1, 1, 1), ('movie', 2, 2, 1)), {}, [], available={('movie', '2')})
        self.assertEqual([o['key'] for o in out], [('movie', '2')])


class FilterMergeTests(unittest.TestCase):
    def test_merge_keeps_existing_filters(self):
        new, added = pcr.merge_filter('label!=mine%2Cother&contentRating=G%2CPG', [], ['clyde-rec-1', 'clyde-rec-3'])
        self.assertEqual(new, 'label!=mine%2Cother%2Cclyde-rec-1%2Cclyde-rec-3&contentRating=G%2CPG')
        f = pcr.parse_filter(new)
        self.assertEqual(f['contentRating'], ['G', 'PG'])
        self.assertEqual(f['label!'], ['mine', 'other', 'clyde-rec-1', 'clyde-rec-3'])
        self.assertEqual(added, ['clyde-rec-1', 'clyde-rec-3'])

    def test_restore_removes_only_clydes_labels(self):
        raw = 'label!=mine%2CClyde-rec-1%2Cclyde-rec-3&contentRating=G'
        new, added = pcr.merge_filter(raw, ['clyde-rec-1', 'clyde-rec-3'], [])
        self.assertEqual(new, 'label!=mine&contentRating=G')
        self.assertEqual(added, [])

    def test_untouched_filter_round_trips_byte_identical(self):
        for raw in ('label!=Music%20Archive', 'label!=Music%20Archive%2C4k', 'contentRating=G&label!=a,b', ''):
            self.assertEqual(pcr.merge_filter(raw, [], [])[0], raw)

    def test_encoded_value_gets_encoded_separator(self):
        self.assertEqual(pcr.merge_filter('label!=Music%20Archive', [], ['clyde-rec-1'])[0],
                         'label!=Music%20Archive%2Cclyde-rec-1')

    def test_new_exclusion_is_anded_never_ored(self):
        new, added = pcr.merge_filter('contentRating=G', [], ['clyde-rec-1'])
        self.assertEqual(new, 'contentRating=G&label!=clyde-rec-1')
        self.assertNotIn('|', new)

    def test_or_filter_is_refused(self):
        with self.assertRaises(pcr.UnsafeFilter):
            pcr.merge_filter('contentRating=G|label!=mine', [], ['clyde-rec-1'])
        # nothing to change: left alone, no error
        self.assertEqual(pcr.merge_filter('contentRating=G|label!=mine', [], [])[0], 'contentRating=G|label!=mine')

    def test_label_match_is_case_and_encoding_insensitive(self):
        new, added = pcr.merge_filter('label!=Clyde-rec-1', [], ['clyde-rec-1'])
        self.assertEqual((new, added), ('label!=Clyde-rec-1', []))

    def test_restore_to_empty_drops_key(self):
        new, _ = pcr.merge_filter('label!=clyde-rec-1', ['clyde-rec-1'], [])
        self.assertEqual(new, '')

    def test_users_own_identical_label_is_not_claimed(self):
        new, added = pcr.merge_filter('label!=clyde-rec-1', [], ['clyde-rec-1'])
        self.assertEqual(added, [])
        new2, _ = pcr.merge_filter(new, added, [])
        self.assertEqual(pcr.parse_filter(new2)['label!'], ['clyde-rec-1'])


class FakeTv:
    """plex.tv: /api/users (XML), /api/v2/home/users (JSON) and PUT /api/users/{id}."""

    def __init__(self, users):
        self.users = users   # id -> {'name', 'movies', 'tv', 'restricted'}
        self.puts = []
        self.fail = set()
        self.labels = {}     # (section, rk) -> [labels]  (Plex server side)

    profiles = {}

    def get(self, url, headers=None, timeout=None, params=None):
        if url.endswith('/api/v2/home/users'):
            r = mock.Mock(raise_for_status=lambda: None)
            r.json.return_value = [{'id': int(k), 'restrictionProfile': v} for k, v in self.profiles.items()]
            return r
        if url.endswith('/api/users'):
            body = '<MediaContainer>' + ''.join(
                f'<User id="{i}" title="{u["name"]}" restricted="{int(u.get("restricted", False))}" '
                f'filterMovies={quoteattr(u["movies"])} filterTelevision={quoteattr(u["tv"])}/>' for i, u in self.users.items()
            ) + '</MediaContainer>'
            return mock.Mock(content=body.encode(), raise_for_status=lambda: None)
        raise AssertionError(url)

    def put(self, url, headers=None, timeout=None, params=None):
        parsed = urlparse(url)
        if parsed.path.startswith('/api/users/'):
            uid = parsed.path.rsplit('/', 1)[1]
            self.puts.append(uid)
            r = mock.Mock()
            if uid in self.fail:
                r.raise_for_status.side_effect = RuntimeError('500')
                return r
            # plex.tv stores the (decoded) param values verbatim
            self.users[uid]['movies'] = params['filterMovies']
            self.users[uid]['tv'] = params['filterTelevision']
            return r
        # library label edit
        self.labels.setdefault(params['id'], []).append(params['label[0].tag.tag'])
        return mock.Mock(raise_for_status=lambda: None)


def two_friends():
    return FakeTv({'2': {'name': 'Ann', 'movies': 'contentRating=G', 'tv': ''},
                   '3': {'name': 'Bob', 'movies': 'label!=mine', 'tv': 'label!=mine'}})


class ApplyFiltersTests(unittest.TestCase):
    def setUp(self):
        self.tv = two_friends()
        p = mock.patch.object(pcr, 'requests', self.tv)
        p.start()
        self.addCleanup(p.stop)
        self.state, self.msgs = {}, []

    def run_filters(self, wanted):
        return pcr.apply_filters(self.state, 't', pcr.fetch_friends('t'), wanted, self.msgs)

    def test_each_friend_hides_everyone_elses_rows_and_keeps_own_filters(self):
        self.assertTrue(self.run_filters(['1', '2']))
        ann = pcr.parse_filter(self.tv.users['2']['movies'])
        self.assertEqual(ann['contentRating'], ['G'])
        self.assertEqual(ann['label!'], ['clyde-rec-1'])           # not her own row
        bob = pcr.parse_filter(self.tv.users['3']['movies'])
        self.assertEqual(bob['label!'], ['mine', 'clyde-rec-1', 'clyde-rec-2'])  # unticked friend hides all
        self.assertEqual(pcr.parse_filter(self.tv.users['3']['tv'])['label!'], ['mine', 'clyde-rec-1', 'clyde-rec-2'])

    def test_second_run_makes_no_writes(self):
        self.run_filters(['1', '2'])
        self.tv.puts.clear()
        self.run_filters(['1', '2'])
        self.assertEqual(self.tv.puts, [])

    def test_untick_user_removes_only_that_label(self):
        self.run_filters(['1', '2'])
        self.run_filters(['1'])
        self.assertEqual(pcr.parse_filter(self.tv.users['3']['movies'])['label!'], ['mine', 'clyde-rec-1'])

    def test_disable_restores_originals(self):
        self.run_filters(['1', '2'])
        self.run_filters([])
        self.assertEqual(pcr.parse_filter(self.tv.users['2']['movies']), {'contentRating': ['G']})
        self.assertEqual(pcr.parse_filter(self.tv.users['3']['movies']), {'label!': ['mine']})
        self.assertEqual(self.tv.users['2']['tv'], '')
        self.assertEqual(self.state['filters'], {})

    def test_managed_home_user_gets_label_filters_like_a_friend(self):
        self.tv.users['3']['restricted'] = True
        self.assertTrue(self.run_filters(['1']))
        self.assertIn('3', self.tv.puts)
        self.assertEqual(pcr.parse_filter(self.tv.users['3']['movies'])['label!'], ['mine', 'clyde-rec-1'])

    def test_write_failure_reports_unprotected(self):
        self.tv.fail.add('2')
        self.assertFalse(self.run_filters(['1']))
        self.assertTrue(self.msgs)
        self.assertEqual(pcr.parse_filter(self.tv.users['3']['movies'])['label!'], ['mine', 'clyde-rec-1'])


class PlexSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = {'clyde_recommends_enabled': True, 'home_recommended': True}
        self.tv = two_friends()
        self.plex = FakePlex()
        self.created, self.deleted, self.items, self.next = {}, [], {}, [500]
        for p in (
            mock.patch.object(cr, '_STATE_FILE', os.path.join(tmp.name, 'rec.json')),
            mock.patch.object(cr, 'get_setting', side_effect=lambda s, k, d=None: self.settings.get(k, d)),
            mock.patch.object(pcr, 'requests', self.tv),
            mock.patch.object(ppc, 'requests', self.plex),
            mock.patch('database.plex_collections._get_plex_credentials', return_value=('http://plex', 't')),
            mock.patch('database.plex_collections._get_library_sections',
                       return_value={'1': {'type': 'movie', 'title': 'Movies'}}),
            mock.patch('database.plex_collections._get_machine_id', return_value='m'),
            mock.patch('database.plex_collections._get_section_id_map',
                       return_value={f'tmdb:{i}': str(i) for i in range(1, 40)}),
            mock.patch('database.plex_collections._create_collection', side_effect=self._create),
            mock.patch('database.plex_collections._get_collection_items', side_effect=lambda u, t, rk: list(self.items[rk])),
            mock.patch('database.plex_collections._add_items_to_collection', side_effect=self._add),
            mock.patch('database.plex_collections._remove_item_from_collection',
                       side_effect=lambda u, t, rk, i: self.items[rk].remove(i)),
            mock.patch('database.plex_collections._arrange_items_in_order'),
            mock.patch.object(ppc, '_section_collections', return_value={}),
            mock.patch.object(ppc, '_delete_collection', side_effect=lambda u, t, rk: self.deleted.append(rk)),
            mock.patch.object(pcr, '_label_names', side_effect=lambda u, t, rk: list(self.tv.labels.get(rk, []))),
            mock.patch.object(cr, 'build_for_viewer', side_effect=self._build),
            mock.patch('utilities.viewer_history.get_viewers', side_effect=lambda: self.viewers),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.viewers = [{'id': 'plex:1', 'name': 'Owner', 'source': 'plex', 'is_main': True},
                        {'id': 'plex:2', 'name': 'Ann', 'source': 'plex', 'is_main': False},
                        {'id': 'plex:3', 'name': 'Bob', 'source': 'plex', 'is_main': False}]

    def _create(self, url, token, section, name, lib_type, sort_prefix=''):
        self.next[0] += 1
        rk = str(self.next[0])
        self.created[rk] = name
        self.items[rk] = []
        return rk

    def _add(self, url, token, machine, rk, keys):
        self.items[rk].extend(keys)

    def _build(self, viewer_id, available=None):
        base = {'plex:1': 1, 'plex:2': 10, 'plex:3': 20}[viewer_id]
        return [{'key': ('movie', str(base + i)), 'title': 't', 'score': 1, 'reason': ''} for i in range(25)]

    def tick(self, *ids):
        for v in self.viewers:
            self.settings[cr.user_setting_key(v['id'])] = v['id'] in ids

    def test_rows_labels_promotion_and_privacy(self):
        self.tick('plex:1', 'plex:2')
        cr.run(NOW)
        self.assertEqual(sorted(self.created.values()), ['Clyde Recommends', 'Clyde Recommends for Ann'])
        owner_rk = next(rk for rk, n in self.created.items() if n == 'Clyde Recommends')
        ann_rk = next(rk for rk, n in self.created.items() if n.endswith('Ann'))
        self.assertEqual(len(self.items[owner_rk]), 20)
        self.assertEqual(self.tv.labels[owner_rk], ['clyde-rec-1'])
        self.assertEqual(self.tv.labels[ann_rk], ['clyde-rec-2'])
        o, a = self.plex.hubs[owner_rk], self.plex.hubs[ann_rk]
        # Recommended tab only, for the owner and friends alike
        self.assertEqual((o['own'], o['shared'], o['recommended']), (0, 0, 1))
        self.assertEqual((a['own'], a['shared'], a['recommended']), (0, 0, 1))
        self.assertEqual(pcr.parse_filter(self.tv.users['2']['movies'])['label!'], ['clyde-rec-1'])
        self.assertEqual(pcr.parse_filter(self.tv.users['3']['movies'])['label!'], ['mine', 'clyde-rec-1', 'clyde-rec-2'])
        st = cr.get_status()
        self.assertEqual(st['users']['plex:2']['count'], 20)

    def test_second_run_is_stable_and_labels_not_duplicated(self):
        self.tick('plex:1', 'plex:2')
        cr.run(NOW)
        n = len(self.created)
        self.tv.puts.clear()
        cr.run(NOW)
        self.assertEqual(len(self.created), n)
        self.assertEqual(self.tv.puts, [])
        self.assertTrue(all(len(v) == 1 for v in self.tv.labels.values()))

    def test_untick_deletes_collection_and_removes_labels(self):
        self.tick('plex:1', 'plex:2')
        cr.run(NOW)
        ann_rk = next(rk for rk, n in self.created.items() if n.endswith('Ann'))
        self.tick('plex:1')
        cr.run(NOW)
        self.assertEqual(self.deleted, [ann_rk])
        self.assertEqual(pcr.parse_filter(self.tv.users['3']['movies'])['label!'], ['mine', 'clyde-rec-1'])
        self.assertEqual(pcr.parse_filter(self.tv.users['2']['movies']),
                         {'contentRating': ['G'], 'label!': ['clyde-rec-1']})  # owner row still hidden from Ann

    def test_disable_removes_everything_and_restores_filters(self):
        self.tick('plex:1', 'plex:2')
        cr.run(NOW)
        self.settings['clyde_recommends_enabled'] = False
        cr.run(NOW)
        self.assertEqual(len(self.deleted), 2)
        self.assertEqual(pcr.parse_filter(self.tv.users['3']['movies']), {'label!': ['mine']})
        self.assertEqual(self.tv.users['2']['movies'], 'contentRating=G')
        self.tv.puts.clear()
        cr.run(NOW)
        self.assertEqual(self.tv.puts, [])

    def test_filter_failure_builds_no_rows_not_even_the_owners(self):
        # Ann couldn't be filtered, so she would see the owner's row too
        self.tv.fail.add('2')
        self.tick('plex:1', 'plex:2')
        cr.run(NOW)
        self.assertEqual(list(self.created.values()), [])
        self.assertTrue(any('Ann' in m for m in cr.get_status()['messages']))

    def test_filter_failure_removes_rows_that_already_exist(self):
        self.tick('plex:1', 'plex:2')
        cr.run(NOW)
        self.assertEqual(len(self.created), 2)
        self.tv.users['3']['movies'] = 'contentRating=G|label!=x'   # Bob now uses OR: can't be filtered
        cr.run(NOW)
        self.assertEqual(sorted(self.deleted), sorted(self.created))

    def test_parental_preset_user_blocks_every_row(self):
        self.tv.profiles = {'3': 'little_kid'}
        self.addCleanup(setattr, self.tv, 'profiles', {})
        self.tick('plex:1')
        cr.run(NOW)
        self.assertEqual(list(self.created.values()), [])
        self.assertTrue(any('parental preset' in m for m in cr.get_status()['messages']))

    def test_plex_tv_down_leaves_existing_rows_alone(self):
        self.tick('plex:1', 'plex:2')
        cr.run(NOW)
        made = dict(self.created)
        with mock.patch.object(pcr, 'fetch_friends', side_effect=RuntimeError('plex.tv down')):
            cr.run(NOW)
        self.assertEqual(self.deleted, [])
        self.assertEqual(self.created, made)
        self.assertTrue(any('left as they were' in m for m in cr.get_status()['messages']))

    def test_new_row_is_labelled_before_any_item_goes_in(self):
        order = []
        real_add = self._add

        def add(url, token, machine, rk, keys):
            order.append(('items', rk, list(self.tv.labels.get(rk, []))))
            real_add(url, token, machine, rk, keys)
        with mock.patch('database.plex_collections._add_items_to_collection', side_effect=add):
            self.tick('plex:1')
            cr.run(NOW)
        self.assertTrue(order)
        self.assertTrue(all(labels == ['clyde-rec-1'] for _, _, labels in order))

    def test_row_failing_after_create_is_still_tracked(self):
        self.tick('plex:1')
        with mock.patch('database.plex_collections._add_items_to_collection', side_effect=RuntimeError('boom')):
            cr.run(NOW)
        with mock.patch.object(ppc, '_section_collections',
                               side_effect=lambda u, t, sec: {n: rk for rk, n in self.created.items()}):
            cr.run(NOW)   # must reuse it, not call it someone else's
        self.assertEqual(list(self.created.values()), ['Clyde Recommends'])
        self.assertFalse(any("isn't Clyde's" in m for m in cr.get_status()['messages']))

    def test_rotation_never_counts_or_demotes_recommends(self):
        self.tick('plex:1', 'plex:2')
        cr.run(NOW)
        rec_rks = set(self.created)
        before = {rk: dict(self.plex.hubs[rk]) for rk in rec_rks}
        # rotation with three slots still fills three, and disabling it leaves the rows promoted
        with mock.patch.object(ppc, 'get_setting', side_effect=lambda s, k, d=None: {'home_rotation_enabled': True}.get(k, d)):
            state = {'managed': _managed(*('blockbusters', 'pixar', 'ghibli', 'marvel', 'a24'))}
            ctx = {'plex_url': 'http://plex', 'token': 't', 'summary': {'errors': []}}
            ppc.rotate_home(ctx, state, T0)
            preset_on = self.plex.on() - rec_rks
            self.assertEqual(len(preset_on), 3)
        with mock.patch.object(ppc, 'get_setting', side_effect=lambda s, k, d=None: {}.get(k, d)):
            ppc.rotate_home(ctx, state, T0)
        self.assertEqual({rk: self.plex.hubs[rk] for rk in rec_rks}, before)
        self.assertTrue(rec_rks <= self.plex.on())
        self.assertFalse(self.plex.on() - rec_rks)


class FakeEmby(cre._Server):
    def __init__(self):
        self.playlists, self.calls = {}, []

    def req(self, method, path, **params):
        self.calls.append((method, path, params))
        if path.endswith('/Items') and path.startswith('/Users/'):
            return {'Items': [{'Id': f's{i}', 'Type': 'Movie', 'ProviderIds': {'Tmdb': str(i)}} for i in range(1, 6)]
                    + [{'Id': 'sh9', 'Type': 'Series', 'ProviderIds': {'Tmdb': '9'}}]}
        if path == '/Shows/NextUp':
            return {'Items': [{'Id': 'ep2'}]}
        if method == 'POST' and path == '/Playlists':
            self.playlists['p1'] = [self._entry(i) for i in params['Ids'].split(',')]
            return {'Id': 'p1'}
        if method == 'GET':
            return {'Items': list(self.playlists[path.split('/')[2]])}
        if method == 'DELETE' and '/Items' in path and path.startswith('/Playlists'):
            gone = set(params['EntryIds'].split(','))
            self.playlists['p1'] = [e for e in self.playlists['p1'] if e['PlaylistItemId'] not in gone]
            return {}
        if method == 'POST':
            self.playlists['p1'] += [self._entry(i) for i in params['Ids'].split(',')]
            return {}
        if method == 'DELETE' and path == '/Items/p1':
            self.playlists.pop('p1')
            return {}
        raise AssertionError((method, path))

    @staticmethod
    def _entry(item_id):
        # a Series id would be expanded into every episode by Jellyfin; Clyde must never send one
        assert not item_id.startswith('sh'), 'series id sent to a playlist'
        e = {'Id': item_id, 'PlaylistItemId': 'e' + item_id, 'Type': 'Movie'}
        if item_id.startswith('ep'):
            e.update(Type='Episode', SeriesId='sh9')
        return e


class EmbyTests(unittest.TestCase):
    def setUp(self):
        self.srv = FakeEmby()
        self.ranked = [{'key': ('movie', str(i))} for i in (1, 2, 3)]
        self.viewer = {'id': 'jellyfin:u1', 'name': 'Jo', 'source': 'jellyfin', 'is_main': False}
        for p in (mock.patch.object(cre, '_server', return_value=self.srv),
                  mock.patch.object(cr, 'build_for_viewer', side_effect=lambda v: self.ranked)):
            p.start()
            self.addCleanup(p.stop)
        self.state, self.users, self.msgs = {}, {}, []

    def sync(self, viewers):
        cre.sync(self.state, viewers, NOW, self.users, self.msgs)

    def ids(self):
        return [e['Id'] for e in self.srv.playlists['p1']]

    def test_create_reconcile_and_delete(self):
        self.sync([self.viewer])
        self.assertEqual(self.ids(), ['s1', 's2', 's3'])
        create = next(c for c in self.srv.calls if c[:2] == ('POST', '/Playlists'))
        self.assertEqual(create[2]['UserId'], 'u1')
        self.ranked = [{'key': ('movie', str(i))} for i in (3, 4)]
        self.sync([self.viewer])
        self.assertEqual(sorted(self.ids()), ['s3', 's4'])
        self.assertEqual(self.users['jellyfin:u1']['count'], 2)
        self.sync([])
        self.assertNotIn('p1', self.srv.playlists)
        self.assertEqual(self.state['emby'], {})

    def test_show_goes_in_as_one_next_up_episode_without_churn(self):
        self.ranked = [{'key': ('movie', '1')}, {'key': ('tv', '9')}]
        self.sync([self.viewer])
        self.assertEqual(self.ids(), ['s1', 'ep2'])
        posts = len([c for c in self.srv.calls if c[0] in ('POST', 'DELETE')])
        self.sync([self.viewer])  # the episode stands for the show: nothing to change
        self.assertEqual(len([c for c in self.srv.calls if c[0] in ('POST', 'DELETE')]), posts)
        self.ranked = [{'key': ('movie', '1')}]
        self.sync([self.viewer])
        self.assertEqual(self.ids(), ['s1'])

    def test_jellyfin_gets_the_authorization_header(self):
        h = cre._Server('http://jf', 'k').session.headers
        self.assertEqual(h['Authorization'], 'MediaBrowser Token="k"')
        self.assertEqual(h['X-Emby-Token'], 'k')  # Emby still reads this one


if __name__ == '__main__':
    unittest.main()


class CandidateViewerTests(unittest.TestCase):
    def setUp(self):
        cr._plex_users_cache.update(at=0.0, users=[])
        self.addCleanup(cr._plex_users_cache.update, at=0.0, users=[])

    def test_plex_users_without_history_are_offered(self):
        hist = [{'id': 'plex:1', 'name': 'owner', 'source': 'plex', 'is_main': True},
                {'id': 'plex:2', 'name': 'Ann', 'source': 'plex', 'is_main': False}]
        tv = [{'id': '2', 'name': 'Ann'}, {'id': '749', 'name': 'Ryan - Daily'}]
        with mock.patch('utilities.viewer_history.get_viewers', return_value=hist), \
                mock.patch('database.plex_collections._get_plex_credentials', return_value=('http://p', 't')), \
                mock.patch('database.plex_clyde_recommends.fetch_friends', return_value=tv):
            out = cr.candidate_viewers()
        self.assertEqual([(v['id'], v['history']) for v in out],
                         [('plex:1', True), ('plex:2', True), ('plex:749', False)])

    def test_plex_tv_failure_falls_back_to_history_viewers(self):
        hist = [{'id': 'plex:1', 'name': 'owner', 'source': 'plex', 'is_main': True}]
        with mock.patch('utilities.viewer_history.get_viewers', return_value=hist), \
                mock.patch('database.plex_collections._get_plex_credentials', side_effect=RuntimeError('no plex')):
            self.assertEqual([v['id'] for v in cr.candidate_viewers()], ['plex:1'])

    def test_viewer_without_history_gets_server_favourites(self):
        library = lib(('movie', 1, 1, 1), ('movie', 2, 2, 1))
        viewers = [{'id': 'plex:1'}, {'id': 'plex:2'}]
        plays = {'plex:1': [('movie', '1', None, 'a', None, 1, 1)],
                 'plex:2': [('movie', '1', None, 'a', None, 2, 1), ('tv', '7', None, 'b', None, 1, 1)]}
        with mock.patch('utilities.library_recommendations._resolve_viewer', return_value=None), \
                mock.patch.object(cr, '_library', return_value=library), \
                mock.patch('utilities.viewer_history.get_viewers', return_value=viewers), \
                mock.patch('utilities.viewer_history.get_plays', side_effect=lambda v: plays[v]):
            self.assertEqual(cr._server_popularity(), {('movie', '1'): (2, 3), ('tv', '7'): (1, 1)})
            out = cr.build_for_viewer('plex:749')
        self.assertEqual([(o['key'][1], o['reason']) for o in out],
                         [('1', 'Popular on this server'), ('2', 'In your library')])


class PlacementTests(unittest.TestCase):
    """The row is moved to sit right below "Recently Added in <library>" on the Recommended tab."""

    def _run(self, order, ident):
        ctx = {'plex_url': 'http://pms', 'token': 't'}
        hubs = {'Hub': [{'identifier': i} for i in order]}
        with mock.patch('database.plex_preset_collections._plex_get', return_value=hubs), \
                mock.patch.object(pcr.requests, 'put') as put:
            pcr._place_after_recently_added(ctx, '1', ident)
        return put

    def test_moves_below_recently_added(self):
        put = self._run(['movie.recentlyreleased', 'movie.recentlyadded', 'movie.genre', 'custom.collection.1.9'],
                        'custom.collection.1.9')
        put.assert_called_once()
        self.assertTrue(put.call_args[0][0].endswith('/hubs/sections/1/manage/custom.collection.1.9/move'))
        self.assertEqual(put.call_args[1]['params'], {'after': 'movie.recentlyadded'})

    def test_no_move_when_already_in_place_or_no_anchor(self):
        self.assertFalse(self._run(['tv.recentlyadded', 'custom.collection.2.5'], 'custom.collection.2.5').called)
        self.assertFalse(self._run(['music.recent', 'custom.collection.3.5'], 'custom.collection.3.5').called)


class WiringTests(unittest.TestCase):
    def test_own_settings_section_and_task(self):
        from queues.runner.task_registry import SPECS
        spec = SPECS['task_clyde_recommends']
        self.assertEqual(spec.setting, ('Clyde Recommends', 'clyde_recommends_enabled'))
        self.assertEqual(cr.SETTINGS_SECTION, 'Clyde Recommends')

    def test_preset_task_no_longer_runs_recommends(self):
        with mock.patch.object(ppc, '_run', return_value={'success': True}), \
                mock.patch.object(cr, 'run') as rec:
            ppc.run_preset_collections()
        rec.assert_not_called()

    def test_run_is_single_flight(self):
        with cr._run_lock:
            self.assertEqual(cr.run()['message'], 'Already running')
