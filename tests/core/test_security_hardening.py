"""Security hardening: session fixation, login throttle, secret_key mode, SSRF guard,
MCP body cap, webhook token, POST-only reset_rate_limits."""
import io
import os
import stat
import sys
from unittest import mock

import pytest

pytest.importorskip('flask')
import database  # noqa: F401  (import order: routes first is circular)


# ---- sessions -------------------------------------------------------------

@pytest.fixture
def session_app():
    from flask import Flask, jsonify, session
    from routes import extensions as ext

    app = Flask(__name__)
    app.secret_key = 'test'
    app.config['PERMANENT_SESSION_LIFETIME'] = __import__('datetime').timedelta(days=1)
    iface = ext.InMemorySessionInterface()
    iface.session_store = {}  # isolated store
    app.session_interface = iface

    @app.route('/set')
    def set_():
        session['user_id'] = '1'
        return 'ok'

    @app.route('/login')
    def login():
        session.clear()
        ext.rotate_session_id()
        session['user_id'] = '1'
        return 'ok'

    @app.route('/logout')
    def logout():
        session.clear()
        return 'ok'

    @app.route('/whoami')
    def whoami():
        return jsonify(user=session.get('user_id'))

    with mock.patch.object(ext, 'is_user_system_enabled', return_value=True):
        yield app, iface


def _sid(client):
    c = client.get_cookie('session')
    return c.value if c else None


def test_unknown_client_sid_is_not_adopted(session_app):
    app, iface = session_app
    client = app.test_client()
    client.set_cookie('session', 'attacker-chosen-sid')
    client.get('/set')
    assert _sid(client) != 'attacker-chosen-sid'
    assert 'attacker-chosen-sid' not in iface.session_store


def test_login_rotates_session_id(session_app):
    app, iface = session_app
    client = app.test_client()
    client.get('/set')
    before = _sid(client)
    assert before in iface.session_store
    client.get('/login')
    after = _sid(client)
    assert after and after != before
    assert before not in iface.session_store  # the old id no longer works
    assert client.get('/whoami').get_json()['user'] == '1'

    stale = app.test_client()
    stale.set_cookie('session', before)
    assert stale.get('/whoami').get_json()['user'] is None


def test_logout_drops_server_side_session(session_app):
    app, iface = session_app
    client = app.test_client()
    client.get('/login')
    sid = _sid(client)
    assert sid in iface.session_store
    client.get('/logout')
    assert sid not in iface.session_store


def test_cookie_attrs_do_not_mutate_app_config(session_app):
    app, iface = session_app
    app.config['SESSION_COOKIE_DOMAIN'] = None
    app.config['SESSION_COOKIE_SECURE'] = False
    client = app.test_client()
    client.get('/set', headers={'X-Forwarded-Proto': 'https', 'Host': 'clyde.example.com'})
    assert app.config['SESSION_COOKIE_DOMAIN'] is None
    assert app.config['SESSION_COOKIE_SECURE'] is False
    resp = app.test_client().get('/set', headers={'X-Forwarded-Proto': 'https'})
    assert 'Secure' in resp.headers['Set-Cookie']
    resp = app.test_client().get('/set')
    assert 'Secure' not in resp.headers['Set-Cookie']


def test_extensions_has_no_global_config_mutating_hook():
    from routes import extensions as ext
    assert not hasattr(ext, 'configure_session')
    assert ext.app.config['MAX_CONTENT_LENGTH'] == 64 * 1024 * 1024


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX file modes')
def test_secret_key_file_is_0600(tmp_path):
    from routes import extensions as ext
    path = tmp_path / 'secret_key'
    key = ext._load_or_create_secret_key(str(path))
    assert len(key) == 24
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    existing = tmp_path / 'old_key'
    existing.write_bytes(b'x' * 24)
    os.chmod(existing, 0o644)
    assert ext._load_or_create_secret_key(str(existing)) == b'x' * 24
    assert stat.S_IMODE(os.stat(existing).st_mode) == 0o600


# ---- login throttle -------------------------------------------------------

def test_login_throttle_by_username_and_ip():
    from flask import Flask
    from routes import auth_routes as ar

    app = Flask(__name__)
    ar.reset_login_throttle()
    with app.test_request_context('/auth/login', environ_base={'REMOTE_ADDR': '93.184.216.34'}):
        for _ in range(ar.LOGIN_MAX_FAILURES - 1):
            ar.record_login_failure('Alice')
        assert not ar.login_throttled('alice')
        ar.record_login_failure('alice')
        assert ar.login_throttled('alice')
        assert ar.login_throttled('someone-else')  # same IP
    with app.test_request_context('/auth/login', environ_base={'REMOTE_ADDR': '93.184.216.35'}):
        # Failures from another address never lock the account itself: the real
        # user (or admin) can still log in from their own IP.
        assert not ar.login_throttled('alice')
        assert not ar.login_throttled('bob')
    ar.reset_login_throttle()


def test_spoofed_forwarded_for_from_a_public_peer_is_ignored():
    # A client connecting directly can't dodge the lock with a new X-Forwarded-For
    # on every attempt: only a private/loopback peer (a reverse proxy) is trusted.
    from flask import Flask
    from routes import auth_routes as ar

    app = Flask(__name__)
    ar.reset_login_throttle()
    for n in range(ar.LOGIN_MAX_FAILURES):
        env = {'REMOTE_ADDR': f'10.9.{n}.1',
               'werkzeug.proxy_fix.orig': {'REMOTE_ADDR': '93.184.216.34'}}
        with app.test_request_context('/auth/login', environ_base=env):
            ar.record_login_failure('admin')
    env = {'REMOTE_ADDR': '10.9.99.1', 'werkzeug.proxy_fix.orig': {'REMOTE_ADDR': '93.184.216.34'}}
    with app.test_request_context('/auth/login', environ_base=env):
        assert ar.login_throttled('admin')
    # Behind a LAN reverse proxy the forwarded client address is used.
    env = {'REMOTE_ADDR': '203.0.113.50', 'werkzeug.proxy_fix.orig': {'REMOTE_ADDR': '172.18.0.2'}}
    with app.test_request_context('/auth/login', environ_base=env):
        assert not ar.login_throttled('admin')
    ar.reset_login_throttle()


def test_failed_logins_for_admin_cannot_lock_the_admin_out_elsewhere():
    from flask import Flask
    from routes import auth_routes as ar

    app = Flask(__name__)
    ar.reset_login_throttle()
    for ip in ('203.0.113.1', '203.0.113.2', '203.0.113.3'):
        with app.test_request_context('/auth/login', environ_base={'REMOTE_ADDR': ip}):
            for _ in range(ar.LOGIN_MAX_FAILURES):
                ar.record_login_failure('admin')
            assert ar.login_throttled('admin')  # the attacking address is locked
    with app.test_request_context('/auth/login', environ_base={'REMOTE_ADDR': '192.168.1.10'}):
        assert not ar.login_throttled('admin')
    ar.reset_login_throttle()


def test_login_throttle_window_expires():
    from flask import Flask
    from routes import auth_routes as ar

    app = Flask(__name__)
    ar.reset_login_throttle()
    with app.test_request_context('/', environ_base={'REMOTE_ADDR': '10.0.0.7'}):
        for _ in range(ar.LOGIN_MAX_FAILURES):
            ar.record_login_failure('carol')
        assert ar.login_throttled('carol')
        future = __import__('time').time() + ar.LOGIN_FAILURE_WINDOW + 1
        with mock.patch.object(ar.time, 'time', return_value=future):
            assert not ar.login_throttled('carol')
    ar.reset_login_throttle()


def test_generated_admin_password_is_not_logged_default_and_uses_secrets(caplog):
    import inspect
    from routes import auth_routes as ar
    src = inspect.getsource(ar.create_default_admin)
    assert 'random.choices' not in src
    assert 'secrets.choice' in src
    assert 'Default admin password' not in src


# ---- reset_rate_limits ------------------------------------------------------

def test_reset_rate_limits_is_post_only():
    import routes  # noqa: F401
    from routes.extensions import app
    rule = [r for r in app.url_map.iter_rules() if r.rule == '/reset_rate_limits']
    assert rule and rule[0].methods - {'OPTIONS'} == {'POST'}


# ---- MCP body cap -----------------------------------------------------------

def test_mcp_caps_bytes_actually_read():
    from flask import Flask
    from routes import mcp_routes as mr

    app = Flask(__name__)
    app.register_blueprint(mr.mcp_bp, url_prefix='/mcp')
    client = app.test_client()
    cfg = {'enabled': True, 'token': 'tok'}
    with mock.patch.object(mr, 'get_setting', side_effect=lambda s, k, d=None: cfg.get(k, d)):
        headers = {'Authorization': 'Bearer tok', 'Content-Type': 'application/json'}
        big = b'[' + b' ' * (mr.MAX_BODY + 10) + b']'
        # No Content-Length (chunked-style): the body read itself must be capped.
        r = client.post('/mcp', input_stream=io.BytesIO(big), headers=headers,
                        environ_overrides={'CONTENT_LENGTH': '', 'wsgi.input_terminated': True})
        assert r.status_code == 413
        ok = client.post('/mcp', data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}', headers=headers)
        assert ok.status_code == 200


# ---- SSRF guard -------------------------------------------------------------

@pytest.fixture
def atd():
    pytest.importorskip('bencodepy')
    from routes.scraper_routes import add_to_debrid
    return add_to_debrid


def _resolve(*addrs):
    return lambda host, port, **kw: [(2, 1, 6, '', (a, port)) for a in addrs]


@pytest.mark.parametrize('url', [
    'file:///etc/passwd', 'ftp://example.com/x.torrent', 'gopher://example.com/',
])
def test_ssrf_rejects_non_http_schemes(atd, url):
    with pytest.raises(atd.UnsafeTorrentURL):
        atd._check_fetch_url(url)


@pytest.mark.parametrize('addr', ['127.0.0.1', '10.1.2.3', '192.168.0.9', '172.16.5.5',
                                  '169.254.169.254', '::1', 'fe80::1', '0.0.0.0', '::ffff:127.0.0.1'])
def test_ssrf_blocks_private_loopback_linklocal(atd, addr):
    with mock.patch.object(atd, '_configured_scraper_hosts', return_value=set()), \
            mock.patch.object(atd.socket, 'getaddrinfo', _resolve(addr)):
        with pytest.raises(atd.UnsafeTorrentURL):
            atd._check_fetch_url('http://tracker.example.com/x.torrent')


def test_ssrf_checks_every_resolved_address(atd):
    with mock.patch.object(atd, '_configured_scraper_hosts', return_value=set()), \
            mock.patch.object(atd.socket, 'getaddrinfo', _resolve('93.184.216.34', '10.0.0.1')):
        with pytest.raises(atd.UnsafeTorrentURL):
            atd._check_fetch_url('https://rebind.example.com/x')


def test_ssrf_allows_public_and_configured_scraper_hosts(atd):
    with mock.patch.object(atd, '_configured_scraper_hosts', return_value=set()), \
            mock.patch.object(atd.socket, 'getaddrinfo', _resolve('93.184.216.34')):
        atd._check_fetch_url('https://tracker.example.com/x.torrent')
    # A LAN Jackett/Prowlarr listed in Scrapers stays reachable without DNS.
    with mock.patch.object(atd, 'get_setting', return_value={'1': {'url': 'http://jackett:9117/'}}):
        atd._check_fetch_url('http://jackett:9117/dl/x.torrent')


class _Resp:
    def __init__(self, status=200, headers=None, body=b''):
        self.status_code, self.headers, self._body = status, headers or {}, body

    def iter_content(self, n):
        for i in range(0, len(self._body), n):
            yield self._body[i:i + n]

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f'HTTP {self.status_code}')

    def close(self):
        pass


class _FakeSession:
    """Stands in for the pinned one-hop session _fetch_torrent_url opens."""

    def __init__(self, get):
        self.get = get

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _patch_session(atd, get):
    return mock.patch.object(atd, '_fetch_session', lambda addrs: _FakeSession(get))


def test_fetch_blocks_redirect_to_internal_target(atd):
    def fake_get(url, **kw):
        assert kw['allow_redirects'] is False
        return _Resp(302, {'Location': 'http://127.0.0.1:8080/admin'})

    def fake_resolve(host, port, **kw):
        return [(2, 1, 6, '', ('127.0.0.1' if host == '127.0.0.1' else '93.184.216.34', port))]

    with mock.patch.object(atd, '_configured_scraper_hosts', return_value=set()), \
            mock.patch.object(atd.socket, 'getaddrinfo', fake_resolve), \
            _patch_session(atd, fake_get):
        with pytest.raises(atd.UnsafeTorrentURL):
            atd._fetch_torrent_url('http://tracker.example.com/x.torrent')


def test_fetch_follows_redirect_to_magnet_and_caps_size(atd):
    with mock.patch.object(atd, '_configured_scraper_hosts', return_value=set()), \
            mock.patch.object(atd.socket, 'getaddrinfo', _resolve('93.184.216.34')):
        with _patch_session(atd, lambda *a, **kw: _Resp(302, {'Location': 'magnet:?xt=urn:btih:abc'})):
            assert atd._fetch_torrent_url('http://t.example.com/x') == ('magnet', 'magnet:?xt=urn:btih:abc')
        with _patch_session(atd, lambda *a, **kw: _Resp(200, {}, b'd8:announce')):
            assert atd._fetch_torrent_url('http://t.example.com/x') == ('file', b'd8:announce')
        huge = _Resp(200, {}, b'0' * (atd.MAX_TORRENT_DOWNLOAD_BYTES + 1))
        with _patch_session(atd, lambda *a, **kw: huge):
            with pytest.raises(atd.UnsafeTorrentURL):
                atd._fetch_torrent_url('http://t.example.com/x')
        loop = _Resp(302, {'Location': 'http://t.example.com/again'})
        with _patch_session(atd, lambda *a, **kw: loop):
            with pytest.raises(atd.UnsafeTorrentURL):
                atd._fetch_torrent_url('http://t.example.com/x')


# ---- webhook token ------------------------------------------------------------

@pytest.fixture
def webhook_client():
    from flask import Flask
    from routes import webhook_routes as wr

    app = Flask(__name__)
    app.register_blueprint(wr.webhook_bp, url_prefix='/webhook')
    cfg = {'token': ''}
    with mock.patch.object(wr, 'get_setting', side_effect=lambda s, k, d=None: cfg.get(k, d) if s == 'Webhooks' else d):
        yield app.test_client(), cfg


def test_webhook_open_when_no_token(webhook_client):
    client, cfg = webhook_client
    assert client.get('/webhook/api/v1/status').status_code == 200


def test_webhook_requires_token_when_set(webhook_client):
    client, cfg = webhook_client
    cfg['token'] = 's3cret'
    for path in ('/webhook/api/v1/status', '/webhook/api/v1/user'):
        assert client.get(path).status_code == 401
        assert client.get(path + '?token=wrong').status_code == 401
        assert client.get(path, headers={'X-Api-Key': 'wrong'}).status_code == 401
    assert client.post('/webhook/rclone').status_code == 401
    assert client.post('/webhook/plex_scan', json={}).status_code == 401
    assert client.post('/webhook/api/v1/request', json={}).status_code == 401

    url = '/webhook/api/v1/status'
    assert client.get(url + '?token=s3cret').status_code == 200
    assert client.get(url, headers={'X-Api-Key': 's3cret'}).status_code == 200
    assert client.get(url, headers={'Authorization': 'Bearer s3cret'}).status_code == 200


def test_webhook_token_schema_and_redaction():
    from utilities.settings_schema import SETTINGS_SCHEMA
    field = SETTINGS_SCHEMA['Webhooks']['token']
    assert field['default'] == '' and field['sensitive'] is True
    assert '?token=' in field['description'] and 'X-Api-Key' in field['description']
    from routes.settings_routes.page import _redact_config_for_non_admin
    out = _redact_config_for_non_admin({'Webhooks': {'token': 's3cret'}})
    assert out['Webhooks']['token'] != 's3cret'



def test_spoofing_forwarded_for_through_a_private_peer_is_capped():
    # A LAN client (or anything behind a trusted-looking peer) cycling X-Forwarded-For
    # still hits the per-peer cap.
    from flask import Flask
    from routes import auth_routes as ar

    app = Flask(__name__)
    ar.reset_login_throttle()
    for n in range(ar.LOGIN_PEER_MAX_FAILURES):
        env = {'REMOTE_ADDR': f'10.66.{n // 250}.{n % 250 + 1}',
               'werkzeug.proxy_fix.orig': {'REMOTE_ADDR': '192.168.1.50'}}
        with app.test_request_context('/auth/login', environ_base=env):
            assert not ar.login_throttled('admin') or n >= ar.LOGIN_PEER_MAX_FAILURES
            ar.record_login_failure('admin')
    env = {'REMOTE_ADDR': '10.66.9.9', 'werkzeug.proxy_fix.orig': {'REMOTE_ADDR': '192.168.1.50'}}
    with app.test_request_context('/auth/login', environ_base=env):
        assert ar.login_throttled('admin')
    ar.reset_login_throttle()


def test_shared_gateway_without_forwarded_for_does_not_lock_other_users():
    # Docker NAT / LAN gateway: every user arrives from the same private address.
    from flask import Flask
    from routes import auth_routes as ar

    app = Flask(__name__)
    ar.reset_login_throttle()
    with app.test_request_context('/auth/login', environ_base={'REMOTE_ADDR': '172.17.0.1'}):
        for _ in range(ar.LOGIN_MAX_FAILURES):
            ar.record_login_failure('admin')
        assert ar.login_throttled('admin')
        assert not ar.login_throttled('ryan')   # other users behind the gateway can still log in
    ar.reset_login_throttle()


def test_successful_login_clears_only_that_users_counter():
    from flask import Flask
    from routes import auth_routes as ar

    app = Flask(__name__)
    ar.reset_login_throttle()
    with app.test_request_context('/auth/login', environ_base={'REMOTE_ADDR': '93.184.216.40'}):
        for _ in range(ar.LOGIN_MAX_FAILURES - 1):
            ar.record_login_failure('admin')
        ar.record_login_failure('requester1')
        ar.clear_login_failures('requester1')   # attacker logs in to their own account
        assert ar.login_throttled('admin')      # the address-wide count still applies
    ar.reset_login_throttle()


def test_proxy_cap_does_not_lock_out_an_address_that_logged_in_before():
    # Behind a reverse proxy every internet client shares the proxy as peer: a few
    # attacking addresses reaching the per-peer cap must not lock out the admin's
    # own address, which logged in from there before.
    from flask import Flask
    from routes import auth_routes as ar

    app = Flask(__name__)
    ar.reset_login_throttle()
    proxy = {'REMOTE_ADDR': '172.18.0.2'}
    admin = {'REMOTE_ADDR': '203.0.113.77', 'werkzeug.proxy_fix.orig': proxy}
    with app.test_request_context('/auth/login', environ_base=admin):
        ar.clear_login_failures('admin')  # an earlier successful login
    for attacker in range(ar.LOGIN_PEER_MAX_FAILURES // ar.LOGIN_MAX_FAILURES):
        env = {'REMOTE_ADDR': f'198.51.100.{attacker + 1}', 'werkzeug.proxy_fix.orig': proxy}
        with app.test_request_context('/auth/login', environ_base=env):
            for _ in range(ar.LOGIN_MAX_FAILURES):
                ar.record_login_failure('admin')
    with app.test_request_context('/auth/login', environ_base=admin):
        assert not ar.login_throttled('admin')
    # An address with no successful login is still held by the cap.
    stranger = {'REMOTE_ADDR': '203.0.113.99', 'werkzeug.proxy_fix.orig': proxy}
    with app.test_request_context('/auth/login', environ_base=stranger):
        assert ar.login_throttled('admin')
    ar.reset_login_throttle()


def test_known_good_address_keeps_its_own_limit():
    from flask import Flask
    from routes import auth_routes as ar

    app = Flask(__name__)
    ar.reset_login_throttle()
    env = {'REMOTE_ADDR': '203.0.113.77', 'werkzeug.proxy_fix.orig': {'REMOTE_ADDR': '172.18.0.2'}}
    with app.test_request_context('/auth/login', environ_base=env):
        ar.clear_login_failures('admin')
        for _ in range(ar.LOGIN_MAX_FAILURES):
            ar.record_login_failure('admin')
        assert ar.login_throttled('admin')
    ar.reset_login_throttle()


def _remember_cookie_app():
    from flask import Flask, make_response
    from routes import extensions as ext

    app = Flask(__name__)
    app.secret_key = 'test'
    iface = ext.InMemorySessionInterface()
    iface.session_store = {}
    app.session_interface = iface
    app.config['REMEMBER_COOKIE_SECURE'] = False
    app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'

    @app.route('/remember')
    def remember():
        resp = make_response('ok')
        resp.set_cookie('remember_token', 'abc', secure=False, samesite='Lax', httponly=True)
        resp.set_cookie('other', 'x', samesite='Lax')
        return resp

    return app


def test_remember_cookie_is_secure_samesite_none_on_https():
    # Before 1.0 a per-request hook set REMEMBER_COOKIE_SECURE / SAMESITE=None on
    # HTTPS; the remember cookie must keep those now the hook is gone.
    client = _remember_cookie_app().test_client()
    resp = client.get('/remember', headers={'X-Forwarded-Proto': 'https'})
    cookies = resp.headers.getlist('Set-Cookie')
    remember = next(c for c in cookies if c.startswith('remember_token='))
    assert '; Secure' in remember and 'SameSite=None' in remember and 'SameSite=Lax' not in remember
    assert 'HttpOnly' in remember
    other = next(c for c in cookies if c.startswith('other='))
    assert 'SameSite=Lax' in other  # other cookies untouched


def test_remember_cookie_unchanged_on_http():
    client = _remember_cookie_app().test_client()
    resp = client.get('/remember')
    remember = next(c for c in resp.headers.getlist('Set-Cookie') if c.startswith('remember_token='))
    assert 'Secure' not in remember and 'SameSite=Lax' in remember
