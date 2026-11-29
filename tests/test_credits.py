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
            assert set(c) == {'name', 'github', 'commits', 'first', 'last', 'ai_assisted', 'lines_added', 'lines_removed', 'prs_merged', 'prs_opened'}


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


# --- v2: AI trailers, noise, timeline, models -------------------------------

@pytest.mark.parametrize('trailer,ai', [
    ('Claude Opus 5.5 <noreply@anthropic.com>', True),
    ('Cursor <cursoragent@cursor.com>', True),
    ('GitHub Copilot <copilot@github.com>', True),
    ('Codex <codex@openai.com>', True),
    ('Gemini <gemini@google.com>', True),
    ('Some Human <human@example.com>', False),
])
def test_ai_trailer_detection(trailer, ai):
    msg = 'Fix a thing\n\nBody text.\n\nCo-Authored-By: %s\n' % trailer
    assert bool(gen.ai_models_in(msg)) is ai


def test_trailer_detection_ignores_untagged_and_is_case_insensitive():
    assert gen.ai_models_in('Fix a thing\n\nWritten with AI help but no trailer\n') == []
    assert gen.ai_models_in('x\n\nco-authored-by: Claude Sonnet 5 <noreply@anthropic.com>') == ['Claude Sonnet 5']
    # Human co-authors next to an AI one: only the AI one counts.
    msg = 'x\n\nCo-authored-by: Pat <pat@example.com>\nCo-authored-by: Cursor <cursoragent@cursor.com>\n'
    assert gen.ai_models_in(msg) == ['Cursor']


@pytest.mark.parametrize('raw,expected', [
    ('Claude Opus 5 (1M context) <noreply@anthropic.com>', 'Claude Opus 5'),
    ('Claude Opus 5.5 <noreply@anthropic.com>"', 'Claude Opus 5.5'),
    ('Cursor <cursoragent@cursor.com>', 'Cursor'),
    ('  Claude   Sonnet 5.5  <noreply@anthropic.com>', 'Claude Sonnet 5.5'),
])
def test_model_name_normalization(raw, expected):
    assert gen.normalize_model(raw) == expected


def test_context_variants_merge_in_ai_models():
    commits = [
        _commit('Ryan', 'zab1996@users.noreply.github.com', '2026-09-01', 'a', 'Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>'),
        _commit('Ryan', 'zab1996@users.noreply.github.com', '2026-09-02', 'b', 'Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>'),
        _commit('Ryan', 'zab1996@users.noreply.github.com', '2026-09-03', 'c', 'Co-Authored-By: Cursor <cursoragent@cursor.com>'),
    ]
    data = _build(commits)
    assert data['ai_models'] == [{'name': 'Claude Opus 5', 'commits': 2}, {'name': 'Cursor', 'commits': 1}]


@pytest.mark.parametrize('path,noise', [
    ('logs/debug.log.2', True), ('app/logs/x.txt', True), ('server.log', True), ('debug.log.12', True),
    ('nohup.out', True), ('utilities/nohup.out', True), ('content.db', True), ('cache/data.pkl', True),
    ('wanted_items_20240725_221741.json', True), ('static/js/app.min.js', True), ('static/css/a.min.css', True),
    ('package-lock.json', True), ('web/yarn.lock', True), ('Pipfile.lock', True),
    ('routes/credits_routes.py', False), ('static/js/app.js', False),
    ('static/data/contributors.json', False), ('tooltips/schema.json', False), ('log_viewer.py', False),
])
def test_noise_paths(path, noise):
    assert gen.is_noise(path) is noise


def _commit(name, email, date, subject, message='', added=0, removed=0, merge=False):
    return {'name': name, 'email': email, 'date': date, 'merge': merge, 'subject': subject,
            'message': subject + '\n\n' + message, 'added': added, 'removed': removed}


def _build(commits):
    return gen.build('origin/dev', commits=commits)


def test_lines_and_prs_and_bots_in_build():
    commits = [
        _commit('godver3', 'liam.d.hughes@gmail.com', '2024-07-19', 'one', added=10, removed=2),
        _commit('Liam Hughes', 'x@example.com', '2024-07-20', 'two', added=5, removed=1),
        _commit('GitHub Action', 'action@github.com', '2024-07-21', 'bot', added=999),
        _commit('mash2k3', 'mash2k3@yahoo.com', '2025-12-02', 'Merge pull request #1 from a/b', merge=True),
        _commit('mash2k3', 'mash2k3@yahoo.com', '2025-12-03', 'Merge branch main into dev', merge=True),
        _commit('mash2k3', 'mash2k3@yahoo.com', '2025-12-04', 'real', added=7),
    ]
    data = _build(commits)
    top = data['all_time']['contributors']
    assert top[0]['name'] == 'godver3' and top[0]['commits'] == 2
    assert (top[0]['lines_added'], top[0]['lines_removed']) == (15, 3)
    mash = next(c for c in top if c['name'] == 'mash2k3')
    assert mash['prs_merged'] == 1 and mash['commits'] == 1
    assert data['totals'] == {'commits': 3, 'contributors': 2, 'ai_assisted': 0,
                              'lines_added': 22, 'lines_removed': 3, 'prs_merged': 1, 'prs_opened': 0}
    era = {e['id']: e for e in data['eras']}
    assert era['mash2k3']['prs_merged'] == 1 and era['godver3']['lines_added'] == 15


def test_timeline_zero_fills_months():
    commits = [
        _commit('godver3', 'liam.d.hughes@gmail.com', '2024-11-20', 'a'),
        _commit('godver3', 'liam.d.hughes@gmail.com', '2025-02-03', 'b', 'Co-Authored-By: Cursor <cursoragent@cursor.com>'),
        _commit('Ryan', 'zab1996@users.noreply.github.com', '2025-02-04', 'c'),
    ]
    tl = _build(commits)['timeline']
    assert [m['month'] for m in tl] == ['2024-11', '2024-12', '2025-01', '2025-02']
    assert tl[1] == {'month': '2024-12', 'total': 0, 'ai_assisted': 0, 'by': {}}
    assert tl[3] == {'month': '2025-02', 'total': 2, 'ai_assisted': 1, 'by': {'godver3': 1, 'zab1996': 1}}


def test_timeline_year_rollover():
    assert list(gen._month_range('2024-11', '2025-01')) == ['2024-11', '2024-12', '2025-01']


def test_empty_history():
    data = _build([])
    assert data['timeline'] == [] and data['totals']['commits'] == 0 and data['ai_models'] == []


def test_snapshot_v2_fields(snapshot):
    t = snapshot['totals']
    people = snapshot['all_time']['contributors']
    assert t['commits'] == snapshot['total_commits'] == sum(p['commits'] for p in people)
    assert t['contributors'] == len(people)
    for k in ('ai_assisted', 'lines_added', 'lines_removed', 'prs_merged'):
        assert t[k] == sum(p[k] for p in people)
        assert t[k] == sum(e[k] for e in snapshot['eras'])
    months = [m['month'] for m in snapshot['timeline']]
    assert months == sorted(set(months))
    assert months[0] == snapshot['first_commit_date'][:7] and months[-1] == snapshot['last_commit_date'][:7]
    assert sum(m['total'] for m in snapshot['timeline']) == t['commits']
    assert sum(m['ai_assisted'] for m in snapshot['timeline']) == t['ai_assisted']
    names = [m['name'] for m in snapshot['ai_models']]
    assert not any('context' in n.lower() for n in names) and 'Cursor' in names
    assert [m['date'] for m in snapshot['milestones']] == sorted(m['date'] for m in snapshot['milestones'])
    # Noise (committed logs, nohup.out) must not inflate line counts.
    assert t['lines_added'] < 2_000_000


def test_first_milestone_has_terminal_and_original_users():
    import json
    from pathlib import Path
    data = json.loads((Path(__file__).resolve().parent.parent / "static/data/contributors.json").read_text())
    assert "founders" not in data
    first = data["milestones"][0]
    assert first["terminal"]["choices"][0] == "Run Program"
    assert [p["name"] for p in first["people"]] == ["mash2k3", "gear", "3barsilent"]
    imgs = [m["image"] for m in data["milestones"] if m.get("image")]
    root = Path(__file__).resolve().parent.parent / "static"
    assert imgs and all((root / i).is_file() for i in imgs)


def test_github_prs_override_merge_commit_counting():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("gen", Path(__file__).resolve().parent.parent / "scripts/generate_contributors.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    commit = {"name": "godver3", "email": "godver3@users.noreply.github.com", "date": "2024-08-01",
              "subject": "x", "message": "x", "merge": False, "added": 1, "removed": 0}
    merge = dict(commit, merge=True, subject="Merge pull request #1 from a/b")
    prs = [{"merged_at": "2024-08-02T00:00:00Z", "author": "godver3", "merged_by": "godver3"},
           {"merged_at": "2024-08-03T00:00:00Z", "author": "someone-else", "merged_by": "godver3"}]
    d = gen.build("HEAD", commits=[commit, merge], prs=prs)
    g = next(c for c in d["all_time"]["contributors"] if c["name"] == "godver3")
    assert (g["prs_merged"], g["prs_opened"]) == (2, 1)
    assert d["totals"]["prs_opened"] == 2 and d["prs_source"] == "github"
    d2 = gen.build("HEAD", commits=[commit, merge])
    assert d2["prs_source"] == "git"
    assert next(c for c in d2["all_time"]["contributors"] if c["name"] == "godver3")["prs_merged"] == 1
