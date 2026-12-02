"""Regression tests for 1.0 security & role audit fixes (P0 #1, P1 #7-#10)."""
import copy
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from tests._patching import patch_in_package

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

_FRESH_PREFIXES = (
    'flask', 'werkzeug', 'routes', 'database', 'content_checkers', 'cli_battery',
    'utilities', 'scraper', 'queues', 'metadata', 'debrid', 'PTT', 'usenet', 'overlays',
)


def _fresh_app_modules():
    patcher = mock.patch.dict(sys.modules)
    patcher.start()
    for name in [n for n in sys.modules if n.split('.')[0] in _FRESH_PREFIXES]:
        del sys.modules[name]
    import database  # noqa: F401
    return patcher


SAMPLE_FULL_CONFIG = {
    'Plex': {'url': 'http://plex.local:32400', 'token': 'plex-secret-token-123'},
    'File Management': {
        'file_collection_management': 'Plex',
        'plex_token_for_symlink': 'symlink-plex-secret',
    },
    'Debrid Provider': {
        'provider': 'Real-Debrid',
        'api_key': 'rd-main-secret-key',
        'fallback_providers': [{'provider': 'Torbox', 'api_key': 'tb-fallback-secret'}],
    },
    'Usenet Provider': {'enabled': True, 'api_token': 'climount-secret-tok'},
    'Built-in Mount': {
        'api_token': 'engine-secret-tok',
        'webdav_password': 'webdav-secret-pass',
        'debrid_proxy': 'http://proxyuser:proxypass@proxy.example:8080',
        'debrid_download_api_keys': ['dl-key-1', 'dl-key-2'],
        'servers': json.dumps([{'host': 'news.example.com', 'username': 'nntp_u', 'password': 'nntp_p'}]),
    },
    'Trakt': {'client_id': 'trakt-cid', 'client_secret': 'trakt-csecret'},
    'MCP': {'enabled': True, 'token': 'mcp-bearer-secret-xyz'},
    'SSO': {'enabled': True, 'client_id': 'sso-cid', 'client_secret': 'sso-csecret'},
    'Scrapers': {
        'Jackett_1': {'type': 'Jackett', 'url': 'http://jackett:9117', 'api': 'jackett-api-secret'},
        'Comet_1': {'type': 'Comet', 'url': 'https://comet.example/eyJkZWJyaWQiOiJzZWNyZXQifQ/manifest.json', 'config': 'comet-b64-secret'},
        'Torrentio_1': {'type': 'Torrentio', 'opts': 'sort=qualitysize|realdebrid=rd-embedded-secret'},
    },
    'Content Sources': {
        'Overseerr_1': {'type': 'Overseerr', 'url': 'http://user:overseerrpass@overseerr:5055?token=qsecret', 'api_key': 'overseerr-api-secret'},
    },
    'Notifications': {
        'Discord_1': {'type': 'Discord', 'enabled': True, 'webhook_url': 'https://discord.com/api/webhooks/1/disc-secret'},
        'Telegram_1': {'type': 'Telegram', 'enabled': True, 'bot_token': 'tg-bot-secret'},
        'Email_1': {'type': 'Email', 'enabled': True, 'smtp_password': 'smtp-secret-pass'},
        'NTFY_1': {'type': 'NTFY', 'enabled': True, 'host': 'https://ntfy.sh', 'topic': 'private-topic-secret', 'api_key': 'ntfy-key-secret'},
    },
    'AI Assistant': {'openclaw_token': 'openclaw-secret-tok'},
    'Tags': {'tags_list': ['kids', '4k']},
    'Discover Settings': {'hide_no_rating': True, 'only_show_missing': False},
    'Library Manager': {'hide_season_zero': False, 'ghostlist_mode': True},
}

ALL_SECRET_STRINGS = (
    'plex-secret-token-123',
    'symlink-plex-secret',
    'rd-main-secret-key',
    'tb-fallback-secret',
    'climount-secret-tok',
    'engine-secret-tok',
    'webdav-secret-pass',
    'proxypass',
    'dl-key-1',
    'nntp_p',
    'trakt-csecret',
    'mcp-bearer-secret-xyz',
    'sso-csecret',
    'jackett-api-secret',
    'eyJkZWJyaWQiOiJzZWNyZXQifQ',
    'comet-b64-secret',
    'rd-embedded-secret',
    'overseerrpass',
    'qsecret',
    'overseerr-api-secret',
    'disc-secret',
    'tg-bot-secret',
    'smtp-secret-pass',
    'private-topic-secret',
    'ntfy-key-secret',
    'openclaw-secret-tok',
)


class SettingsConfigRedactionTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(_fresh_app_modules().stop)
        import routes.models as models
        import routes.settings_routes as settings_routes
        from flask import Blueprint, Flask

        self.models = models
        self.settings_routes = settings_routes
        app = Flask(__name__)
        auth = Blueprint('auth', __name__)
        auth.add_url_rule('/login', 'login', lambda: 'login')
        auth.add_url_rule('/unauthorized', 'unauthorized', lambda: 'no')
        app.register_blueprint(auth, url_prefix='/auth')
        app.register_blueprint(settings_routes.settings_bp, url_prefix='/settings')
        self.client = app.test_client()

    def _request_config(self, *, user_system=True, role=None, token_role=None, query=''):
        raw = copy.deepcopy(SAMPLE_FULL_CONFIG)
        cu = mock.Mock(is_authenticated=role is not None, role=role)
        tok_user = SimpleNamespace(role=token_role) if token_role else None
        with (
            mock.patch('routes.utils.is_user_system_enabled', return_value=user_system),
            mock.patch.object(self.models, 'is_user_system_enabled', return_value=user_system),
            mock.patch.object(self.models, 'current_user', cu),
            mock.patch('flask_login.current_user', cu),
            mock.patch.object(self.models, '_get_api_token_user', return_value=tok_user),
            mock.patch('routes.auth_routes.User') as user_cls,
            patch_in_package(self.settings_routes, 'load_config', return_value=raw),
        ):
            user_cls.query.filter_by.return_value.first.return_value = tok_user
            resp = self.client.get(f'/settings/api/config{query}')
        return resp, raw

    def test_admin_gets_unredacted_config(self):
        resp, _ = self._request_config(role='admin')
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body['Plex']['token'], 'plex-secret-token-123')
        self.assertEqual(body['MCP']['token'], 'mcp-bearer-secret-xyz')

    def test_user_system_disabled_gets_unredacted_config(self):
        resp, _ = self._request_config(user_system=False, role=None)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['Debrid Provider']['api_key'], 'rd-main-secret-key')

    def test_requester_and_user_roles_get_redacted_config_without_breaking_ui_fields(self):
        for role in ('requester', 'user'):
            with self.subTest(role=role):
                resp, raw_before = self._request_config(role=role)
                self.assertEqual(resp.status_code, 200)
                text = resp.get_data(as_text=True)
                for secret in ALL_SECRET_STRINGS:
                    self.assertNotIn(secret, text)
                body = resp.get_json()
                self.assertEqual(body['Tags']['tags_list'], ['kids', '4k'])
                self.assertEqual(body['File Management']['file_collection_management'], 'Plex')
                self.assertEqual(body['Discover Settings']['hide_no_rating'], True)
                self.assertEqual(body['Library Manager']['ghostlist_mode'], True)
                self.assertEqual(body['Scrapers']['Torrentio_1']['opts'], 'sort=qualitysize')
                # Ensure source dict was not mutated in place
                self.assertEqual(raw_before['Plex']['token'], 'plex-secret-token-123')

    def test_requester_api_token_gets_redacted_config(self):
        resp, _ = self._request_config(role=None, token_role='requester', query='?token=req-tok')
        self.assertEqual(resp.status_code, 200)
        text = resp.get_data(as_text=True)
        for secret in ALL_SECRET_STRINGS:
            self.assertNotIn(secret, text)

    def test_admin_api_token_gets_full_config(self):
        resp, _ = self._request_config(role=None, token_role='admin', query='?token=adm-tok')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['MCP']['token'], 'mcp-bearer-secret-xyz')

    def test_schema_walk_masks_all_sensitive_and_credential_fields(self):
        from utilities.settings_schema import SETTINGS_SCHEMA

        dummy_cfg = {}
        expected_masked_sentinels = set()

        for sec, sdef in SETTINGS_SCHEMA.items():
            if not isinstance(sdef, dict):
                continue
            if 'schema' in sdef and isinstance(sdef['schema'], dict):
                dummy_cfg[sec] = {}
                for stype, fields in sdef['schema'].items():
                    if not isinstance(fields, dict):
                        continue
                    inst = {'type': stype}
                    for fk, fdef in fields.items():
                        if not isinstance(fdef, dict):
                            continue
                        sentinel = f'DUMMY_VAL__{sec}__{stype}__{fk}'
                        ftype = fdef.get('type', 'string')
                        if ftype == 'list':
                            inst[fk] = [sentinel]
                        elif ftype == 'string':
                            inst[fk] = sentinel
                        else:
                            inst[fk] = fdef.get('default')
                        if fdef.get('sensitive'):
                            expected_masked_sentinels.add(sentinel)
                    dummy_cfg[sec][f'{stype}_1'] = inst
            else:
                dummy_cfg[sec] = {}
                for fk, fdef in sdef.items():
                    if fk == 'tab' or not isinstance(fdef, dict):
                        continue
                    sentinel = f'DUMMY_VAL__{sec}__{fk}'
                    ftype = fdef.get('type', 'string')
                    if ftype == 'list':
                        dummy_cfg[sec][fk] = [sentinel]
                    elif ftype == 'string':
                        dummy_cfg[sec][fk] = sentinel
                    else:
                        dummy_cfg[sec][fk] = fdef.get('default')
                    if fdef.get('sensitive'):
                        expected_masked_sentinels.add(sentinel)

        # Explicit non-schema-flagged credential/account fields that must also be masked
        must_not_leak_paths = (
            ('Content Sources', 'My Plex RSS Watchlist', 'url'),
            ('Content Sources', 'My Friends Plex RSS Watchlist', 'url'),
            ('Content Sources', 'Overseerr', 'url'),
            ('Content Sources', 'MDBList', 'urls'),
            ('Content Sources', 'MDBList', 'list_id'),
            ('Content Sources', 'Friends Trakt Watchlist', 'auth_id'),
            ('Notifications', 'Telegram', 'chat_id'),
            ('Notifications', 'Email', 'smtp_username'),
            ('Scrapers', 'Zilean', 'db_username'),
            ('Subtitle Settings', None, 'opensubtitles_username'),
            ('Subtitle Settings', None, 'opensubtitles_org_username'),
            ('Built-in Mount', None, 'webdav_username'),
            ('AI Assistant', None, 'openclaw_url'),
            ('AI Assistant', None, 'agent_id'),
        )
        for sec, stype, fk in must_not_leak_paths:
            if stype is not None:
                expected_masked_sentinels.add(f'DUMMY_VAL__{sec}__{stype}__{fk}')
            else:
                expected_masked_sentinels.add(f'DUMMY_VAL__{sec}__{fk}')

        cu = mock.Mock(is_authenticated=True, role='requester')
        with (
            mock.patch('routes.utils.is_user_system_enabled', return_value=True),
            mock.patch.object(self.models, 'is_user_system_enabled', return_value=True),
            mock.patch.object(self.models, 'current_user', cu),
            mock.patch('flask_login.current_user', cu),
            patch_in_package(self.settings_routes, 'load_config', return_value=dummy_cfg),
        ):
            resp = self.client.get('/settings/api/config')

        self.assertEqual(resp.status_code, 200)
        text = resp.get_data(as_text=True)
        for sentinel in sorted(expected_masked_sentinels):
            self.assertNotIn(sentinel, text, f'Leaked sensitive schema value: {sentinel}')

        # Non-secret infra and UI keys stay visible
        body = resp.get_json()
        self.assertEqual(body['Plex']['url'], 'DUMMY_VAL__Plex__url')
        self.assertEqual(body['File Management']['file_collection_management'], 'DUMMY_VAL__File Management__file_collection_management')
        self.assertEqual(body['Tags']['tags_list'], ['DUMMY_VAL__Tags__tags_list'])


class RepairRoutesAdminRequiredTests(unittest.TestCase):
    POST_PATHS = (
        '/debrid_manager/api/usenet/repair/activity/clear',
        '/debrid_manager/api/repair/scan/control',
        '/debrid_manager/api/usenet/repair/health_scan',
        '/debrid_manager/api/usenet/repair/stop',
        '/debrid_manager/api/usenet/repair/fix_single',
        '/debrid_manager/api/usenet/repair/retry_exhausted',
        '/debrid_manager/api/usenet/repair/cancel',
        '/debrid_manager/api/usenet/repair/run',
        '/debrid_manager/api/usenet/repair/delete_all_broken',
        '/debrid_manager/api/usenet/repair/settings',
        '/debrid_manager/api/debrid/repair/activity/clear',
        '/debrid_manager/api/debrid/repair/health_scan',
        '/debrid_manager/api/debrid/repair/stop',
        '/debrid_manager/api/debrid/repair/fix_single',
        '/debrid_manager/api/debrid/repair/run',
        '/debrid_manager/api/debrid/repair/clear_bad_flags',
        '/debrid_manager/api/debrid/repair/delete_ghost_entries',
        '/debrid_manager/api/debrid/repair/delete_ghost_single',
        '/debrid_manager/api/debrid/repair/delete_all_broken',
    )

    def setUp(self):
        self.addCleanup(_fresh_app_modules().stop)
        import routes.models as models
        from routes.debrid_manager_routes import debrid_manager_bp
        from flask import Blueprint, Flask

        self.models = models
        app = Flask(__name__)
        auth = Blueprint('auth', __name__)
        auth.add_url_rule('/unauthorized', 'unauthorized', lambda: 'no')
        app.register_blueprint(auth, url_prefix='/auth')
        app.register_blueprint(debrid_manager_bp, url_prefix='/debrid_manager')
        self.client = app.test_client()

    def test_all_19_repair_post_routes_reject_non_admins(self):
        self.assertEqual(len(self.POST_PATHS), 19)
        for role in ('requester', 'user'):
            cu = mock.Mock(is_authenticated=True, role=role)
            with (
                mock.patch.object(self.models, 'is_user_system_enabled', return_value=True),
                mock.patch.object(self.models, 'current_user', cu),
            ):
                for path in self.POST_PATHS:
                    with self.subTest(role=role, path=path):
                        resp = self.client.post(path, json={})
                        self.assertEqual(resp.status_code, 302)
                        self.assertTrue(resp.headers['Location'].endswith('/auth/unauthorized'))

    def test_repair_post_routes_take_an_admin_api_token_only(self):
        # Scripts used to call these with any API token; an admin's token still works,
        # a regular user's or requester's token does not.
        anon = mock.Mock(is_authenticated=False, role=None)
        for token_role, allowed in (('admin', True), ('user', False), ('requester', False), (None, False)):
            tok_user = SimpleNamespace(role=token_role) if token_role else None
            with (
                mock.patch.object(self.models, 'is_user_system_enabled', return_value=True),
                mock.patch.object(self.models, 'current_user', anon),
                mock.patch.object(self.models, '_get_api_token_user', return_value=tok_user),
            ):
                # Allowed: one harmless route only (no action -> 400), so the test never
                # starts a repair run or deletes anything. Denied: every route.
                paths = ('/debrid_manager/api/repair/scan/control',) if allowed else self.POST_PATHS
                for path in paths:
                    with self.subTest(token_role=token_role, path=path):
                        resp = self.client.post(path, json={})
                        redirected = (resp.status_code == 302
                                      and resp.headers['Location'].endswith('/auth/unauthorized'))
                        self.assertEqual(redirected, not allowed)

    def test_repair_get_progress_stays_accessible_to_logged_in_users(self):
        cu = mock.Mock(is_authenticated=True, role='requester')
        with (
            mock.patch.object(self.models, 'is_user_system_enabled', return_value=True),
            mock.patch.object(self.models, 'current_user', cu),
        ):
            resp = self.client.get('/debrid_manager/api/usenet/repair/progress')
            self.assertEqual(resp.status_code, 200)


class PlexImageProxyAllowlistTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(_fresh_app_modules().stop)
        import routes.models as models
        import routes.library_routes.posters as posters
        from flask import Flask

        self.models = models
        self.posters = posters
        app = Flask(__name__)
        app.register_blueprint(posters.library_bp, url_prefix='/library')
        self.client = app.test_client()

    def _fake_settings(self, section, key, default=None):
        if section == 'Plex' and key == 'url':
            return 'http://plex.local:32400'
        if section == 'Plex' and key == 'token':
            return 'secret-plex-token'
        return default

    def test_allows_artwork_and_safe_transcode_paths(self):
        fake_resp = mock.Mock(status_code=200, content=b'JPEGDATA', headers={'Content-Type': 'image/jpeg'})
        allowed_paths = (
            '/library/plex_image/library/metadata/12345/thumb/1700000000',
            '/library/plex_image/library/metadata/12345/art',
            '/library/plex_image/library/metadata/12345/banner/1700000000',
            '/library/plex_image/library/collections/99/thumb/1700000000',
            '/library/plex_image/library/collections/99/composite/1700000000',
            '/library/plex_image/photo/:/transcode?url=/library/metadata/12345/thumb/1700000000&width=300&height=450',
        )
        with (
            mock.patch.object(self.models, 'is_user_system_enabled', return_value=False),
            mock.patch.object(self.posters, 'get_setting', side_effect=self._fake_settings),
            mock.patch.object(self.posters._plex_image_session, 'get', return_value=fake_resp) as mock_get,
        ):
            for path in allowed_paths:
                with self.subTest(path=path):
                    resp = self.client.get(path)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.data, b'JPEGDATA')
            self.assertEqual(mock_get.call_count, len(allowed_paths))

    def test_rejects_arbitrary_plex_endpoints_and_ssrf_with_404(self):
        blocked_paths = (
            '/library/plex_image/:/prefs',
            '/library/plex_image/library/sections',
            '/library/plex_image/library/metadata/12345',
            '/library/plex_image/library/metadata/12345/children',
            '/library/plex_image/library/collections/99/children',
            '/library/plex_image/library/metadata/12345/thumb/../../:/prefs',
            '/library/plex_image/clients',
            '/library/plex_image/photo/:/transcode?url=http://127.0.0.1:8080/secret',
            '/library/plex_image/photo/:/transcode?url=/:/prefs',
            '/library/plex_image/photo/:/transcode?url=/library/metadata/123/thumb&width=300x',
        )
        with (
            mock.patch.object(self.models, 'is_user_system_enabled', return_value=False),
            mock.patch.object(self.posters, 'get_setting', side_effect=self._fake_settings),
            mock.patch.object(self.posters._plex_image_session, 'get') as mock_get,
        ):
            for path in blocked_paths:
                with self.subTest(path=path):
                    resp = self.client.get(path)
                    self.assertEqual(resp.status_code, 404)
            mock_get.assert_not_called()


class CorsSameOriginTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(_fresh_app_modules().stop)
        from routes.extensions import app
        if not any(r.rule == '/_cors_probe' for r in app.url_map.iter_rules()):
            app.add_url_rule('/_cors_probe', '_cors_probe', lambda: 'ok', methods=['GET', 'OPTIONS'])
        self.client = app.test_client()

    def test_cross_origin_and_spoofed_host_origins_are_not_reflected(self):
        hostile_origins = (
            ('http://localhost:40000', 'https://evil.example.com'),
            ('http://localhost:40000', 'http://evillocalhost:40000'),
            ('https://clyde.duckdns.org', 'https://attacker.duckdns.org'),
            ('http://localhost:40000', 'http://evil.com@localhost:40000'),
            ('http://localhost:40000', 'null'),
        )
        for base_url, origin in hostile_origins:
            for method in ('get', 'options'):
                with self.subTest(method=method, base_url=base_url, origin=origin):
                    resp = getattr(self.client, method)('/_cors_probe', base_url=base_url, headers={'Origin': origin})
                    self.assertNotIn('Access-Control-Allow-Origin', resp.headers)
                    self.assertNotIn('Access-Control-Allow-Credentials', resp.headers)
                    self.assertNotIn('Access-Control-Allow-Methods', resp.headers)

    def test_exact_same_origin_is_allowed(self):
        resp = self.client.options(
            '/_cors_probe',
            base_url='http://localhost:40000',
            headers={'Origin': 'http://localhost:40000'},
        )
        self.assertEqual(resp.headers.get('Access-Control-Allow-Origin'), 'http://localhost:40000')
        self.assertEqual(resp.headers.get('Access-Control-Allow-Credentials'), 'true')
        self.assertIn('POST', resp.headers.get('Access-Control-Allow-Methods', ''))


class RequesterRoleGuardTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(_fresh_app_modules().stop)
        import routes.models as models
        import routes.discover_routes as discover_routes
        import routes.queues_routes as queues_routes
        import routes.library_routes as library_routes
        import routes.statistics_routes as statistics_routes
        import routes.database_routes as database_routes
        from flask import Blueprint, Flask

        self.models = models
        self.library_routes = library_routes
        app = Flask(__name__)
        auth = Blueprint('auth', __name__)
        auth.add_url_rule('/login', 'login', lambda: 'login')
        auth.add_url_rule('/unauthorized', 'unauthorized', lambda: 'no')
        app.register_blueprint(auth, url_prefix='/auth')
        app.register_blueprint(discover_routes.discover_bp, url_prefix='/discover')
        app.register_blueprint(queues_routes.queues_bp, url_prefix='/queues')
        app.register_blueprint(library_routes.library_bp, url_prefix='/library')
        app.register_blueprint(statistics_routes.statistics_bp, url_prefix='/statistics')
        app.register_blueprint(database_routes.database_bp, url_prefix='/database')
        self.client = app.test_client()

    def _denied(self, resp):
        return resp.status_code == 302 and resp.headers['Location'].endswith('/auth/unauthorized')

    def test_requester_is_blocked_from_all_mutating_routes(self):
        cu = mock.Mock(is_authenticated=True, role='requester', onboarding_complete=True)
        calls = (
            ('post', '/discover/api/adaptive-lists', {'name': 'x', 'filters': {'genres': [28]}}),
            ('put', '/discover/api/adaptive-lists/Adaptive%20List_1', {'name': 'x'}),
            ('delete', '/discover/api/adaptive-lists/Adaptive%20List_1', None),
            ('post', '/queues/api/queue_workers', {'workers': 3}),
            ('post', '/library/download_subtitles/item/1', None),
            ('post', '/library/download_subtitles/season', {'imdb_id': 'tt1', 'season_number': 1}),
            ('post', '/library/download_subtitles/show', {'imdb_id': 'tt1'}),
            ('post', '/statistics/move_to_wanted', {'imdb_id': 'tt1'}),
            ('post', '/database/rescrape_item', {'item_id': 1}),
            ('post', '/library/check_broken_files', None),
            ('post', '/library/move_missing_to_wanted', {'imdb_id': 'tt1'}),
        )
        with (
            mock.patch.object(self.models, 'is_user_system_enabled', return_value=True),
            mock.patch.object(self.models, 'current_user', cu),
        ):
            for method, path, payload in calls:
                with self.subTest(method=method, path=path):
                    resp = getattr(self.client, method)(path, json=payload) if payload is not None else getattr(self.client, method)(path)
                    self.assertTrue(self._denied(resp), f'Expected redirect to unauthorized for {method} {path}, got {resp.status_code}')

    def test_requester_api_token_is_also_blocked_on_non_requester_routes(self):
        cu = mock.Mock(is_authenticated=False, role=None)
        tok_user = SimpleNamespace(role='requester')
        with (
            mock.patch.object(self.models, 'is_user_system_enabled', return_value=True),
            mock.patch.object(self.models, 'current_user', cu),
            mock.patch.object(self.models, '_get_api_token_user', return_value=tok_user),
        ):
            resp = self.client.post('/database/rescrape_item?token=req-tok', json={'item_id': 1})
            self.assertTrue(self._denied(resp))

    def test_user_role_denied_admin_config_routes_but_keeps_library_actions(self):
        cu = mock.Mock(is_authenticated=True, role='user', onboarding_complete=True)
        with (
            mock.patch.object(self.models, 'is_user_system_enabled', return_value=True),
            mock.patch.object(self.models, 'current_user', cu),
            mock.patch('routes.library_routes.show_detail.get_setting', return_value=''),
        ):
            # Admin-only config mutators still deny regular 'user'
            for method, path, payload in (
                ('post', '/discover/api/adaptive-lists', {'name': 'x', 'filters': {'genres': [28]}}),
                ('put', '/discover/api/adaptive-lists/Adaptive%20List_1', {'name': 'x'}),
                ('delete', '/discover/api/adaptive-lists/Adaptive%20List_1', None),
                ('post', '/queues/api/queue_workers', {'workers': 3}),
            ):
                with self.subTest(path=path):
                    resp = getattr(self.client, method)(path, json=payload) if payload is not None else getattr(self.client, method)(path)
                    self.assertTrue(self._denied(resp))

            # Library actions remain accessible to regular 'user' role
            ok_resp = self.client.post('/library/check_broken_files')
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.get_json(), {'success': True, 'broken_files': []})

            # Validation 400 proves decorator let 'user' into route handler
            sub_resp = self.client.post('/library/download_subtitles/show', json={})
            self.assertEqual(sub_resp.status_code, 400)
            wanted_resp = self.client.post('/statistics/move_to_wanted', json={})
            self.assertEqual(wanted_resp.status_code, 400)
            rescrape_resp = self.client.post('/database/rescrape_item', json={})
            self.assertEqual(rescrape_resp.status_code, 400)


if __name__ == '__main__':
    unittest.main()
