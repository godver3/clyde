"""Home rotation for Plex preset collections (HTTP mocked)."""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import requests

import database  # noqa: F401  (app import order)
from database import plex_preset_collections as ppc

T0 = datetime(2026, 3, 3, 12, 0, 0, tzinfo=timezone.utc)  # no season active


class FakeResp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f'{self.status_code}', response=self)


class FakePlex:
    """hubs: {rk: {'identifier', 'recommended', 'own', 'shared'}} (ints)."""

    def __init__(self):
        self.hubs = {}
        self.calls = []
        self.fail_rk = set()

    def _flags(self, params):
        return {'recommended': int(params['promotedToRecommended']), 'own': int(params['promotedToOwnHome']),
                'shared': int(params['promotedToSharedHome'])}

    def get(self, url, headers=None, params=None, timeout=None):
        rk = params['metadataItemId']
        self.calls.append(('GET', url, rk))
        if rk in self.fail_rk:
            return FakeResp(500)
        h = self.hubs.get(rk)
        if not h:
            return FakeResp(200, {'MediaContainer': {}})
        return FakeResp(200, {'MediaContainer': {'Hub': [{
            'identifier': h['identifier'], 'promotedToRecommended': h['recommended'],
            'promotedToOwnHome': h['own'], 'promotedToSharedHome': h['shared']}]}})

    def post(self, url, headers=None, params=None, timeout=None):
        rk = params['metadataItemId']
        self.calls.append(('POST', url, rk))
        if rk in self.fail_rk:
            return FakeResp(500)
        sec = url.split('/sections/')[1].split('/')[0]
        self.hubs[rk] = {'identifier': f'custom.collection.{sec}.{rk}', **self._flags(params)}
        return FakeResp(200, {'MediaContainer': {'Hub': [{'identifier': self.hubs[rk]['identifier']}]}})

    def put(self, url, headers=None, params=None, timeout=None):
        ident = url.rsplit('/', 1)[1]
        rk = next(k for k, h in self.hubs.items() if h['identifier'] == ident)
        self.calls.append(('PUT', url, rk))
        if rk in self.fail_rk:
            return FakeResp(500)
        self.hubs[rk].update(self._flags(params))
        return FakeResp(200)

    def writes(self):
        return [c for c in self.calls if c[0] != 'GET']

    def on(self):
        return {rk for rk, h in self.hubs.items() if h['recommended'] or h['own'] or h['shared']}


def _managed(*presets, adopted=()):
    out = {}
    for i, key in enumerate(presets, start=100):
        name = ppc.PRESETS[key]['name'].format(kind='Movies')
        out[f'1|{name}'] = {'rk': str(i), 'adopted': key in adopted, 'preset': key, 'section': '1',
                            'name': name, 'type': 'movie'}
    return out


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.settings = {'home_rotation_enabled': True}
        p = mock.patch.object(ppc, 'get_setting', side_effect=lambda s, k, d=None: self.settings.get(k, d))
        p.start()
        self.addCleanup(p.stop)
        self.plex = FakePlex()
        r = mock.patch.object(ppc, 'requests')
        self.req = r.start()
        self.addCleanup(r.stop)
        self.req.HTTPError = requests.HTTPError
        self.req.get, self.req.post, self.req.put = self.plex.get, self.plex.post, self.plex.put
        self.ctx = {'plex_url': 'http://plex', 'token': 't', 'summary': {'errors': []}}
        self.state = {}

    def rotate(self, now, *presets, adopted=()):
        self.state['managed'] = _managed(*presets, adopted=adopted)
        ppc.rotate_home(self.ctx, self.state, now)

    def names(self):
        by_rk = {e['rk']: e['name'] for e in self.state['managed'].values()}
        return {by_rk[rk] for rk in self.plex.on()}

    POOL = ('blockbusters', 'pixar', 'ghibli', 'marvel', 'a24', 'dc')

    def test_picks_three_with_post_and_all_three_flags(self):
        self.rotate(T0, *self.POOL)
        self.assertEqual(len(self.plex.on()), 3)
        self.assertEqual({c[0] for c in self.plex.writes()}, {'POST'})
        h = self.plex.hubs['100']
        self.assertEqual((h['recommended'], h['own'], h['shared']), (1, 1, 1))

    def test_toggles_apply(self):
        self.settings.update(home_shared=False, home_recommended=False)
        self.rotate(T0, *self.POOL)
        h = self.plex.hubs['100']
        self.assertEqual((h['recommended'], h['own'], h['shared']), (0, 1, 0))

    def test_slots_setting(self):
        self.settings['home_slots'] = 2
        self.rotate(T0, *self.POOL)
        self.assertEqual(len(self.plex.on()), 2)

    def test_no_swap_before_rotation_days_and_no_http(self):
        self.rotate(T0, *self.POOL)
        before = set(self.plex.on())
        self.plex.calls.clear()
        self.rotate(T0 + timedelta(days=6), *self.POOL)
        self.assertEqual(self.plex.calls, [])
        self.assertEqual(self.plex.on(), before)

    def test_round_robin_fairness_across_weeks(self):
        seen = []
        for week in range(4):
            self.rotate(T0 + timedelta(days=7 * week), *self.POOL)
            seen.append(set(self.plex.on()))
            self.assertEqual(len(seen[-1]), 3)
        self.assertEqual(seen[0] | seen[1], {str(100 + i) for i in range(6)})
        self.assertTrue(seen[0].isdisjoint(seen[1]))
        self.assertEqual(seen[0], seen[2])  # full cycle repeats

    def test_swap_demotes_with_put_and_promotes_new(self):
        self.rotate(T0, *self.POOL)
        self.plex.calls.clear()
        self.rotate(T0 + timedelta(days=7), *self.POOL)
        kinds = [c[0] for c in self.plex.writes()]
        self.assertEqual(kinds.count('PUT'), 3 + 0)  # 3 demotes
        self.assertEqual(kinds.count('POST'), 3)

    def test_second_promotion_of_existing_hub_uses_put(self):
        self.rotate(T0, *self.POOL)
        self.rotate(T0 + timedelta(days=7), *self.POOL)
        self.plex.calls.clear()
        self.rotate(T0 + timedelta(days=14), *self.POOL)
        self.assertEqual({c[0] for c in self.plex.writes()}, {'PUT'})
        self.assertEqual(len(self.plex.on()), 3)

    def test_seasonal_in_season_wins(self):
        now = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
        self.rotate(now, 'halloween', 'christmas', *self.POOL)
        on = self.names()
        self.assertIn('Halloween Movies', on)
        self.assertNotIn('Christmas Movies', on)
        self.assertEqual(len(on), 3)

    def test_seasonal_out_of_season_never_picked(self):
        for week in range(4):
            self.rotate(T0 + timedelta(days=7 * week), 'halloween', *self.POOL)
            self.assertNotIn('Halloween Movies', self.names())

    def test_season_starting_mid_week_swaps_in_and_out(self):
        self.rotate(datetime(2026, 9, 28, 12, tzinfo=timezone.utc), 'halloween', *self.POOL)
        self.assertNotIn('Halloween Movies', self.names())
        self.rotate(datetime(2026, 10, 1, 12, tzinfo=timezone.utc), 'halloween', *self.POOL)
        self.assertIn('Halloween Movies', self.names())
        self.assertEqual(len(self.plex.on()), 3)
        self.rotate(datetime(2026, 11, 3, 12, tzinfo=timezone.utc), 'halloween', *self.POOL)
        self.assertNotIn('Halloween Movies', self.names())

    def test_season_windows(self):
        d = lambda m, day: datetime(2026, m, day).date()
        self.assertTrue(ppc.in_season('christmas', d(12, 26)))
        self.assertFalse(ppc.in_season('christmas', d(12, 27)))
        self.assertTrue(ppc.in_season('new_years', d(1, 1)))
        self.assertTrue(ppc.in_season('new_years', d(12, 31)))
        self.assertFalse(ppc.in_season('new_years', d(1, 3)))
        self.assertFalse(ppc.in_season('pixar', d(12, 1)))
        for key, p in ppc.PRESETS.items():
            if p['group'] == 'seasonal':
                self.assertIn(key, ppc.SEASON_WINDOWS)

    def test_adopted_never_rotated(self):
        self.rotate(T0, 'pixar', 'ghibli', 'marvel', 'a24', adopted=('pixar', 'ghibli'))
        self.assertTrue(self.plex.on().isdisjoint({'100', '101'}))
        self.assertFalse(any(c[2] in ('100', '101') for c in self.plex.calls))

    def test_user_promoted_hub_left_alone(self):
        self.plex.hubs['100'] = {'identifier': 'custom.collection.1.100', 'recommended': 1, 'own': 0, 'shared': 0}
        self.rotate(T0, *self.POOL)
        self.assertEqual(self.plex.hubs['100']['recommended'], 1)
        self.assertEqual(self.plex.hubs['100']['own'], 0)
        self.assertNotIn(('PUT', mock.ANY, '100'), self.plex.calls)
        self.assertTrue(self.state['home']['1|Box Office Blockbusters']['user_owned'])
        self.assertEqual(len(self.plex.on() - {'100'}), 3)  # slot goes to the next one
        # a later swap and then disabling still leave it alone
        self.rotate(T0 + timedelta(days=7), *self.POOL)
        self.settings['home_rotation_enabled'] = False
        self.rotate(T0 + timedelta(days=8), *self.POOL)
        self.assertEqual(self.plex.on(), {'100'})
        self.assertEqual(self.state['home'], {})

    def test_disabled_demotes_only_ours(self):
        self.plex.hubs['101'] = {'identifier': 'custom.collection.1.101', 'recommended': 0, 'own': 1, 'shared': 0}
        self.rotate(T0, *self.POOL)
        ours = set(self.plex.on()) - {'101'}
        self.assertTrue(ours)
        self.settings['home_rotation_enabled'] = False
        self.plex.calls.clear()
        self.rotate(T0 + timedelta(days=1), *self.POOL)
        self.assertEqual(self.plex.on(), {'101'})
        self.assertEqual({c[0] for c in self.plex.writes()}, {'PUT'})
        self.assertEqual(self.state['home'], {})

    def test_disabled_with_nothing_promoted_makes_no_calls(self):
        self.settings['home_rotation_enabled'] = False
        self.rotate(T0, *self.POOL)
        self.assertEqual(self.plex.calls, [])

    def test_demote_rereads_and_skips_hub_already_off(self):
        self.rotate(T0, *self.POOL)
        for h in self.plex.hubs.values():
            h.update(recommended=0, own=0, shared=0)
        self.settings['home_rotation_enabled'] = False
        self.plex.calls.clear()
        self.rotate(T0 + timedelta(days=1), *self.POOL)
        self.assertEqual(self.plex.writes(), [])

    def test_error_on_one_hub_does_not_break_others(self):
        self.plex.fail_rk.add('100')
        self.rotate(T0, *self.POOL)
        self.assertEqual(len(self.plex.on()), 3)
        self.assertNotIn('100', self.plex.on())
        self.assertTrue(self.ctx['summary']['errors'])

    def test_toggle_change_updates_with_put(self):
        self.rotate(T0, *self.POOL)
        self.settings['home_shared'] = False
        self.plex.calls.clear()
        self.rotate(T0 + timedelta(days=1), *self.POOL)
        self.assertEqual({c[0] for c in self.plex.writes()}, {'PUT'})
        self.assertTrue(all(self.plex.hubs[rk]['shared'] == 0 for rk in self.plex.on()))

    def test_sections_rotate_independently(self):
        m = _managed(*self.POOL)
        m.update({f'2|{k.split("|")[1]}': dict(v, section='2', rk=str(int(v['rk']) + 50)) for k, v in m.items()})
        self.state['managed'] = m
        ppc.rotate_home(self.ctx, self.state, T0)
        self.assertEqual(len(self.plex.on()), 6)

    def test_status(self):
        self.rotate(T0, *self.POOL)
        st = ppc._home_status(self.state)
        self.assertEqual(len(st['on_home']), 3)
        self.assertEqual(st['next_swap'], '2026-03-10')


class RunIntegrationTests(unittest.TestCase):
    def test_rotation_error_does_not_fail_collection_sync(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = {'pixar': True, 'home_rotation_enabled': True}
        with mock.patch.object(ppc, '_STATE_FILE', os.path.join(tmp.name, 's.json')), \
             mock.patch.object(ppc, 'get_setting', side_effect=lambda s, k, d=None: settings.get(k, d)), \
             mock.patch('database.plex_collections._get_plex_credentials', return_value=('http://plex', 't')), \
             mock.patch('database.plex_collections._get_library_sections',
                        return_value={'1': {'type': 'movie', 'title': 'Movies'}}), \
             mock.patch('database.plex_collections._get_machine_id', return_value='m'), \
             mock.patch('database.plex_collections._create_collection', return_value='55'), \
             mock.patch('database.plex_collections._set_collection_sort_mode'), \
             mock.patch('database.plex_collections._get_collection_items', return_value=[]), \
             mock.patch('database.plex_collections._add_items_to_collection'), \
             mock.patch.object(ppc, '_section_collections', return_value={}), \
             mock.patch.object(ppc, '_desired_for_preset',
                               return_value=[('1', 'movie', 'Pixar', ['1', '2', '3'], False)]), \
             mock.patch.object(ppc, '_hub_read', side_effect=RuntimeError('plex down')):
            res = ppc.run_preset_collections()
            state = ppc._load_state()
        self.assertTrue(res['success'])
        self.assertEqual(res['created'], 1)
        self.assertIn('1|Pixar', state['managed'])
        self.assertTrue(res['errors'])


if __name__ == '__main__':
    unittest.main()
