"""Create Virtual Folder (Content Sources tags) writes to the built-in
mount's settings when the built-in mount is in use."""
import json

import flask

import database  # noqa: F401  (app import order)
import pytest

import routes.mount_routes as mr
from routes.settings_routes import misc_api


@pytest.fixture
def store(monkeypatch):
    saved = {'virtual_folders': json.dumps([{'name': 'movies', 'filters': [{'type': 'category', 'value': 'movies'}]}])}
    synced = []
    monkeypatch.setattr(mr, '_current', lambda: dict(saved))
    monkeypatch.setattr(mr, '_sync_in_background', lambda: synced.append(1))
    monkeypatch.setattr('utilities.settings.set_setting', lambda sec, k, v: saved.__setitem__(k, v))
    return saved, synced


def _call(wanted, mode):
    with flask.Flask(__name__).app_context():
        r = misc_api._create_builtin_virtual_folders(wanted, mode)
    return (r[0].get_json(), r[1]) if isinstance(r, tuple) else (r.get_json(), 200)


def test_per_tag_adds_tag_folder_and_syncs(store):
    saved, synced = store
    body, code = _call({'new movies': 'new movies', 'Movies': 'Movies'}, 'per_tag')
    assert code == 200 and body['created'] == ['new movies'] and body['skipped'] == ['Movies']
    rows = {r['name']: r['filters'] for r in json.loads(saved['virtual_folders'])}
    assert rows['new movies'] == [{'type': 'tags', 'value': 'new movies'}]
    assert 'movies' in rows and synced == [1]


def test_combined_existing_name_is_an_error(store):
    saved, synced = store
    body, code = _call({'movies': 'a,b'}, 'combined')
    assert code == 400 and not synced
