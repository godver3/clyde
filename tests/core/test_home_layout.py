"""Home page layout: registry, validation, per-user storage, /home/layout routes."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from flask import Flask

import database  # noqa: F401  (app import order)
from routes import statistics_routes
from utilities import home_layout


def _user(uid):
    return SimpleNamespace(is_authenticated=True, id=uid, role='user', onboarding_complete=True)


class HomeLayoutBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {'USER_CONFIG': self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.path = os.path.join(self.tmp.name, 'home_layouts.json')


class LayoutLogicTests(HomeLayoutBase):
    def test_default_when_nothing_saved(self):
        sections, customized = home_layout.load_layout('7')
        self.assertFalse(customized)
        self.assertEqual([s['id'] for s in sections], home_layout.DEFAULT_ORDER)
        self.assertTrue(all(not s['hidden'] for s in sections))

    def test_save_and_load_per_user(self):
        home_layout.save_layout('1', {'sections': [{'id': 'recently_upgraded', 'width': 6, 'hidden': True}]})
        a, ca = home_layout.load_layout('1')
        b, cb = home_layout.load_layout('2')
        self.assertTrue(ca)
        self.assertFalse(cb)
        self.assertIn({'id': 'recently_upgraded', 'width': 6, 'hidden': True}, a)
        self.assertEqual([s['id'] for s in b], home_layout.DEFAULT_ORDER)

    def test_missing_sections_merge_at_default_position(self):
        saved = [{'id': i, 'width': home_layout.SECTION_BY_ID[i]['width'], 'hidden': False}
                 for i in home_layout.DEFAULT_ORDER if i != 'airing_soon']
        saved.reverse()
        out = home_layout.resolve(saved)
        ids = [s['id'] for s in out]
        self.assertEqual(sorted(ids), sorted(home_layout.DEFAULT_ORDER))
        # airing_soon's default predecessor is recently_aired: lands right after it
        self.assertEqual(ids[ids.index('recently_aired') + 1], 'airing_soon')
        self.assertFalse(out[ids.index('airing_soon')]['hidden'])

    def test_resolve_drops_unknown_and_bad_widths(self):
        out = home_layout.resolve([
            {'id': 'nope', 'width': 4}, {'id': 'airing_soon', 'width': 5, 'hidden': 'yes'},
            {'id': 'airing_soon', 'width': 12}])
        soon = [s for s in out if s['id'] == 'airing_soon']
        self.assertEqual(len(soon), 1)
        self.assertEqual(soon[0]['width'], 4)       # bad width -> default
        self.assertFalse(soon[0]['hidden'])         # non-bool -> visible
        self.assertNotIn('nope', [s['id'] for s in out])

    def test_validation_rejects_junk(self):
        bad = [
            None, [], {'sections': 'x'}, {'sections': [1]},
            {'sections': [{'id': 'bogus'}]},
            {'sections': [{'id': 'airing_soon', 'width': 5}]},
            {'sections': [{'id': 'airing_soon', 'width': True}]},
            {'sections': [{'id': 'airing_soon', 'width': 4.0}]},
            {'sections': [{'id': 'airing_soon', 'width': 'auto'}]},
            {'sections': [{'id': 'collection_stats_tangerine', 'width': 4}]},
            {'sections': [{'id': 'airing_soon', 'hidden': 1}]},
            {'sections': [{'id': 'airing_soon'}, {'id': 'airing_soon'}]},
            {'sections': [{'id': 'airing_soon'}] * 50},
        ]
        for payload in bad:
            with self.assertRaises(home_layout.LayoutError, msg=repr(payload)):
                home_layout.validate_layout(payload)

    def test_validation_drops_unknown_keys_and_allows_auto(self):
        clean = home_layout.validate_layout({'x': 1, 'sections': [
            {'id': 'recently_added_movies', 'width': 'auto', 'hidden': False, 'evil': '<b>'}]})
        self.assertEqual(clean, [{'id': 'recently_added_movies', 'width': 'auto', 'hidden': False}])

    def test_atomic_write_leaves_valid_file_and_no_temp(self):
        home_layout.save_layout('1', {'sections': [{'id': 'airing_soon', 'width': 8, 'hidden': False}]})
        home_layout.save_layout('2', {'sections': [{'id': 'airing_soon', 'width': 6, 'hidden': False}]})
        with open(self.path) as f:
            data = json.load(f)
        self.assertEqual(set(data['layouts']), {'1', '2'})
        self.assertEqual([n for n in os.listdir(self.tmp.name) if '.tmp' in n], [])

    def test_failed_write_keeps_previous_file(self):
        home_layout.save_layout('1', {'sections': [{'id': 'airing_soon', 'width': 8, 'hidden': False}]})
        with mock.patch('os.replace', side_effect=OSError('boom')), \
                mock.patch('utilities.atomic_io.shutil.copymode'):
            # atomic_write_bytes falls back to an in-place write; the file must stay valid JSON
            home_layout.save_layout('1', {'sections': [{'id': 'airing_soon', 'width': 6, 'hidden': False}]})
        with open(self.path) as f:
            self.assertEqual(json.load(f)['layouts']['1']['sections'][0]['width'], 6)

    def test_corrupt_file_reads_as_default(self):
        with open(self.path, 'w') as f:
            f.write('{not json')
        sections, customized = home_layout.load_layout('1')
        self.assertFalse(customized)

    def test_reset(self):
        home_layout.save_layout('1', {'sections': [{'id': 'airing_soon', 'width': 8, 'hidden': True}]})
        home_layout.reset_layout('1')
        self.assertFalse(home_layout.load_layout('1')[1])

    def test_storage_key(self):
        self.assertEqual(home_layout.storage_key(False, None), '_shared')
        self.assertEqual(home_layout.storage_key(True, _user(5)), '5')
        self.assertIsNone(home_layout.storage_key(True, SimpleNamespace(is_authenticated=False)))


class LayoutRouteTests(HomeLayoutBase):
    def setUp(self):
        super().setUp()
        self.app = Flask(__name__)
        self.app.config['TESTING'] = True
        self.app.register_blueprint(statistics_routes.root_bp, url_prefix='/')
        self.client = self.app.test_client()

    def _patches(self, enabled, user=None):
        who = user if user is not None else SimpleNamespace(is_authenticated=False)
        return [
            mock.patch('routes.models.is_user_system_enabled', return_value=enabled),
            mock.patch('routes.utils.is_user_system_enabled', return_value=enabled),
            mock.patch('routes.models.current_user', who),
            mock.patch('flask_login.current_user', who),
            mock.patch('routes.models._check_api_token', return_value=False),
        ]

    def _run(self, enabled, user, fn):
        ps = self._patches(enabled, user)
        for p in ps:
            p.start()
        try:
            return fn()
        finally:
            for p in reversed(ps):
                p.stop()

    BODY = {'sections': [{'id': 'recently_upgraded', 'width': 12, 'hidden': False},
                         {'id': 'airing_soon', 'width': 8, 'hidden': True}]}

    def test_shared_key_when_user_system_off(self):
        def go():
            r = self.client.put('/home/layout', json=self.BODY)
            self.assertEqual(r.status_code, 200)
            g = self.client.get('/home/layout').get_json()
            self.assertTrue(g['customized'])
            self.assertIn({'id': 'recently_upgraded', 'width': 12, 'hidden': False}, g['sections'])
        self._run(False, None, go)
        with open(self.path) as f:
            self.assertEqual(list(json.load(f)['layouts']), ['_shared'])

    def test_per_user_and_reset(self):
        self._run(True, _user(1), lambda: self.assertEqual(
            self.client.put('/home/layout', json=self.BODY).status_code, 200))
        other = self._run(True, _user(2), lambda: self.client.get('/home/layout').get_json())
        self.assertFalse(other['customized'])
        mine = self._run(True, _user(1), lambda: self.client.get('/home/layout').get_json())
        self.assertTrue(mine['customized'])
        r = self._run(True, _user(1), lambda: self.client.delete('/home/layout'))
        self.assertFalse(r.get_json()['customized'])
        again = self._run(True, _user(1), lambda: self.client.get('/home/layout').get_json())
        self.assertFalse(again['customized'])

    def test_junk_rejected_and_nothing_written(self):
        def go():
            for body in ({'sections': [{'id': 'zzz'}]}, {'sections': [{'id': 'airing_soon', 'width': 99}]}, []):
                r = self.client.put('/home/layout', json=body)
                self.assertEqual(r.status_code, 400, body)
            r = self.client.put('/home/layout', data='{bad', content_type='application/json')
            self.assertEqual(r.status_code, 400)
            r = self.client.put('/home/layout', data='sections=1',
                                content_type='application/x-www-form-urlencoded')
            self.assertEqual(r.status_code, 400)
            r = self.client.put('/home/layout', json=self.BODY, headers={'Origin': 'https://evil.example'})
            self.assertEqual(r.status_code, 400)
            big = {'sections': [{'id': 'airing_soon', 'pad': 'x' * 9000}]}
            self.assertEqual(self.client.put('/home/layout', json=big).status_code, 413)
        self._run(False, None, go)
        self.assertFalse(os.path.exists(self.path))

    def test_unauthenticated_cannot_write(self):
        def go():
            with mock.patch('routes.models.url_for', return_value='/auth/login'):
                r = self.client.put('/home/layout', json=self.BODY)
            self.assertEqual(r.status_code, 302)  # sent to login by the same guard as the Home page
        self._run(True, None, go)
        self.assertFalse(os.path.exists(self.path))


if __name__ == '__main__':
    unittest.main()
