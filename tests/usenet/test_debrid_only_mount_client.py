"""A debrid-only built-in mount (Built-in Mount on, usenet on another provider
or off) holds the debrid torrents: their tags, cli_ids and renames go to it.
Before, get_climount_client() handed back the cli_mount client, and tag
virtual folders on the built-in mount stayed empty."""
import pytest

import database  # noqa: F401  (app import order)

import usenet
import usenet.builtin_client as bc

HASH = 'a' * 40


def _settings(monkeypatch, *, provider='climount', usenet_on=True, builtin_on=True, fm='Plex'):
    cfg = {
        'Usenet Provider': {'enabled': usenet_on, 'provider': provider},
        'Built-in Mount': {'enabled': builtin_on, 'api_port': 8283, 'api_token': 't'},
        'File Management': {'file_collection_management': fm},
    }

    def get_setting(section, key=None, default=None):
        sec = cfg.get(section, {})
        return sec if key is None else sec.get(key, default)
    monkeypatch.setattr('utilities.settings.get_setting', get_setting)
    monkeypatch.setattr(usenet, 'get_setting', get_setting)
    monkeypatch.setattr(bc, 'get_setting', get_setting)
    bc.reset_builtin_client()
    return cfg


def test_torrent_hash_goes_to_the_builtin_mount(monkeypatch):
    _settings(monkeypatch)
    c = usenet.get_mount_client_for(HASH)
    assert isinstance(c, bc.BuiltinClient) and c.is_enabled()


def test_usenet_job_stays_with_the_usenet_provider(monkeypatch):
    _settings(monkeypatch)
    c = usenet.get_mount_client_for('0b6f1c2e-uuid-of-a-cli-mount-job')
    assert not isinstance(c, bc.BuiltinClient)


def test_no_builtin_mount_means_usenet_provider(monkeypatch):
    _settings(monkeypatch, builtin_on=False)
    assert not isinstance(usenet.get_mount_client_for(HASH), bc.BuiltinClient)


def test_usenet_off_still_reaches_the_builtin_mount(monkeypatch):
    # Provider field says builtin but usenet is off: the usenet client is
    # disabled, the debrid one is not.
    _settings(monkeypatch, provider='builtin', usenet_on=False)
    assert not usenet.get_usenet_client().is_enabled()
    assert usenet.get_mount_client_for(HASH).is_enabled()


def test_turning_the_builtin_mount_off_is_seen_without_a_reset(monkeypatch):
    cfg = _settings(monkeypatch)
    assert bc.get_builtin_debrid_client().is_enabled()
    cfg['Built-in Mount']['enabled'] = False
    assert not bc.get_builtin_debrid_client().is_enabled()


def test_push_tags_patches_the_debrid_job(monkeypatch):
    _settings(monkeypatch)
    calls = []

    def fake_call(self, method, path, **kw):
        calls.append((method, path, kw.get('json')))
        if method == 'GET' and path == f'/jobs/{HASH}':
            return 404, None
        if method == 'GET' and path == '/jobs/rd-X1':
            return 200, {'id': 'rd-X1', 'tags': []}
        if method == 'PATCH':
            return 200, {}
        return 404, None
    monkeypatch.setattr(bc.BuiltinClient, '_call', fake_call)
    monkeypatch.setattr(bc.BuiltinClient, '_debrid_job_id', lambda self, h: 'rd-X1')
    assert usenet.get_mount_client_for(HASH).push_tags(HASH, 'new movies')
    assert ('PATCH', '/jobs/rd-X1', {'tags': ['new movies']}) in calls


def _tag_db():
    import sqlite3
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE media_items (id INTEGER, tags TEXT, filled_by_torrent_id TEXT, filled_by_magnet TEXT, '
                 'state TEXT, last_updated TIMESTAMP, tags_pushed_at TIMESTAMP)')
    conn.execute("INSERT INTO media_items VALUES (1, 'new movies', 'T1', ?, 'Collected', '2026-12-16', NULL)",
                 (f'magnet:?xt=urn:btih:{HASH}',))
    conn.commit()
    return conn


class _NoClose:
    def __init__(self, conn):
        self._c = conn

    def __getattr__(self, n):
        return getattr(self._c, n)

    def close(self):
        pass


@pytest.mark.parametrize('fm,pushed', [('Plex', 1), ('Symlinked/Local', 0)])
def test_pending_tags_reach_a_debrid_only_builtin_mount(monkeypatch, fm, pushed):
    _settings(monkeypatch, provider='climount', usenet_on=False, fm=fm)
    conn = _tag_db()
    monkeypatch.setattr('database.core.get_db_connection', lambda: _NoClose(conn))
    sent = []
    monkeypatch.setattr(bc.BuiltinClient, 'push_tags', lambda self, h, t: sent.append((h, t)) or True)
    from usenet.climount_sync import push_pending_tags
    summary = push_pending_tags()
    assert summary['pushed'] == pushed and len(sent) == pushed
    if pushed:
        assert sent == [(HASH, 'new movies')]
        assert conn.execute('SELECT tags_pushed_at FROM media_items').fetchone()[0] is not None
