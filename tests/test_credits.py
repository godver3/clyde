"""Clyde 1.0 credits popup: contributor snapshot, generator rules, and the API."""
import importlib.util
import json
import os
import sys

import pytest
from flask import Flask

import database  # noqa: F401  (app import order)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DATA = os.path.join(_ROOT, 'static', 'data', 'contributors.json')

_spec = importlib.util.spec_from_file_location('generate_contributors', os.path.join(_ROOT, 'scripts', 'generate_contributors.py'))
gen = importlib.util.module_from_spec(_spec)
sys.modules['generate_contributors'] = gen
_spec.loader.exec_module(gen)

credits = pytest.importorskip('routes.credits_routes')


@pytest.fixture
def snapshot():
    with open(_DATA, encoding='utf-8') as f:
        return json.load(f)


# --- committed snapshot -----------------------------------------------------

def test_snapshot_shape(snapshot):
    for k in ('generated_at', 'source_ref', 'total_commits', 'first_commit_date', 'last_commit_date', 'eras', 'all_time'):
        assert k in snapshot
    assert [e['id'] for e in snapshot['eras']] == ['godver3', 'mash2k3', 'zab1996']
    assert snapshot['eras'][-1]['end'] is None
    for era in snapshot['eras']:
        assert sum(c['commits'] for c in era['contributors']) == era['total_commits']
        for c in era['contributors']:
            assert set(c) == {'name', 'github', 'commits', 'first', 'last'}


def test_snapshot_merged_identities(snapshot):
    people = snapshot['all_time']['contributors']
    names = [p['name'] for p in people]
    assert names[0] == 'godver3'
    assert 'Liam Hughes' not in names and 'Ryan' not in names
    assert names.count('godver3') == 1 and names.count('zab1996') == 1
    assert people == sorted(people, key=lambda p: -p['commits'])
    assert not any('action' in n.lower() or 'bot' in n.lower() for n in names)
    assert sum(p['commits'] for p in people) == snapshot['total_commits']


# --- generator rules --------------------------------------------------------

@pytest.mark.parametrize('name,email', [
    ('GitHub Action', 'action@github.com'),
    ('dependabot[bot]', 'x@users.noreply.github.com'),
    ('someone', 'foo[bot]@users.noreply.github.com'),
])
def test_bots_excluded(name, email):
    assert gen.is_bot(name, email)


def test_humans_not_bots():
    assert not gen.is_bot('Wesley', 'wpattison08@gmail.com')


@pytest.mark.parametrize('name,email,expected', [
    ('godver3', 'liam.d.hughes@gmail.com', 'godver3'),
    ('Liam Hughes', 'liamhughes@Liams-Mac-mini.local', 'godver3'),
    ('Liam Hughes', 'godver3@users.noreply.github.com', 'godver3'),
    ('Ryan', 'zab1996@users.noreply.github.com', 'zab1996'),
    ('zab1996', 'zab1996@users.noreply.github.com', 'zab1996'),
    ('aiknight-labs', 'aiknight-labs@users.noreply.github.com', 'AI Knight'),
    ('AI Knight', '43812305+aiknight-labs@users.noreply.github.com', 'AI Knight'),
])
def test_identity_merging(name, email, expected):
    assert gen.resolve(name, email)[1] == expected


def test_era_boundaries():
    assert gen.era_for('2024-07-19') == 'godver3'
    assert gen.era_for('2025-11-30') == 'godver3'
    assert gen.era_for('2025-12-01') == 'mash2k3'
    assert gen.era_for('2026-08-12') == 'mash2k3'
    assert gen.era_for('2026-08-13') == 'zab1996'
    assert gen.era_for('2030-01-01') == 'zab1996'


# --- version parsing --------------------------------------------------------

@pytest.mark.parametrize('v,ok', [
    ('1.0.0', True), ('1.0.0-beta', True), ('v2.1', True), ('10.0', True),
    ('0.9.5', False), ('0.9.5d', False), ('', False), (None, False), ('garbage', False),
])
def test_version_parse(v, ok):
    assert credits.is_version_1_or_later(v) is ok


# --- API --------------------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_CONFIG', str(tmp_path))
    app = Flask(__name__)
    # The user system is off in tests, so the login decorator lets requests through.
    from routes import models
    monkeypatch.setattr(models, 'is_user_system_enabled', lambda: False)
    app.register_blueprint(credits.credits_bp, url_prefix='/base')
    return app.test_client()


def _version(monkeypatch, value):
    monkeypatch.setattr(credits, 'read_version', lambda: value)


def test_pre_1_0_hidden(client, monkeypatch):
    _version(monkeypatch, '0.9.5')
    body = client.get('/base/api/credits').get_json()
    assert body['success'] is True and body['show'] is False and body['version'] == '0.9.5'
    assert body['data']['all_time']['contributors'][0]['name'] == 'godver3'


def test_missing_version_hidden(client, monkeypatch):
    _version(monkeypatch, '')
    assert client.get('/base/api/credits').get_json()['show'] is False


def test_force_shows_pre_1_0(client, monkeypatch):
    _version(monkeypatch, '0.9.5')
    assert client.get('/base/api/credits?force=1').get_json()['show'] is True


def test_show_once_then_seen(client, monkeypatch, tmp_path):
    _version(monkeypatch, '1.0.0')
    assert client.get('/base/api/credits').get_json()['show'] is True
    assert client.post('/base/api/credits/seen').get_json() == {'success': True}
    assert client.get('/base/api/credits').get_json()['show'] is False
    assert client.get('/base/api/credits?force=1').get_json()['show'] is True
    with open(tmp_path / 'credits_seen.json') as f:
        assert json.load(f) == {'credits_1.0': ['anonymous']}
    # Marking twice does not duplicate.
    client.post('/base/api/credits/seen')
    with open(tmp_path / 'credits_seen.json') as f:
        assert json.load(f) == {'credits_1.0': ['anonymous']}


def test_beta_version_shows(client, monkeypatch):
    _version(monkeypatch, '1.0.0-beta')
    assert client.get('/base/api/credits').get_json()['show'] is True


def test_per_user_seen(client, monkeypatch):
    _version(monkeypatch, '1.0.0')
    credits.mark_seen('7')
    monkeypatch.setattr(credits, '_user_id', lambda: '7')
    assert client.get('/base/api/credits').get_json()['show'] is False
    monkeypatch.setattr(credits, '_user_id', lambda: '8')
    assert client.get('/base/api/credits').get_json()['show'] is True


@pytest.mark.parametrize('content', ['{not json', '[1, 2]', '{"credits_1.0": "oops"}', ''])
def test_corrupt_seen_file_tolerated(client, monkeypatch, tmp_path, content):
    _version(monkeypatch, '1.0.0')
    (tmp_path / 'credits_seen.json').write_text(content)
    assert client.get('/base/api/credits').get_json()['show'] is True
    assert client.post('/base/api/credits/seen').get_json() == {'success': True}
    assert client.get('/base/api/credits').get_json()['show'] is False
    assert not [p for p in os.listdir(tmp_path) if p.endswith('.tmp')]


def test_seen_dir_created(monkeypatch, tmp_path):
    monkeypatch.setenv('USER_CONFIG', str(tmp_path / 'nested' / 'config'))
    credits.mark_seen('anonymous')
    assert credits.has_seen('anonymous')


def test_blueprint_registered():
    import routes
    app = Flask(__name__)
    from routes import credits_routes
    assert routes.credits_bp is credits_routes.credits_bp
