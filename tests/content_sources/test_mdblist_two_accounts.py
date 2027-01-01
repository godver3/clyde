"""Discover shows the personal lists of two MDBList accounts."""
from datetime import datetime, timedelta
from unittest import mock

import pytest
import requests
from flask import Flask

from utilities import mdblist_api as mdb

ACCOUNTS = {
    'KEY1': ('alice', [{'id': 1, 'slug': 'new', 'name': 'New', 'items': 3}, {'id': 1, 'slug': 'new', 'name': 'New', 'items': 2}]),
    'KEY2': ('bob', [{'id': 9, 'slug': 'new', 'name': 'New too', 'items': 4}]),
}


@pytest.fixture
def web(monkeypatch):
    """mdblist.com with two accounts; lists are private to their own key."""
    settings = {'api_key': 'KEY1', 'api_key_2': 'KEY2'}
    monkeypatch.setattr(mdb, 'get_setting', lambda s, k=None, d=None: settings.get(k, d))
    monkeypatch.setattr(mdb, '_mdblist_cache', {})
    down = set()

    def get(url, **_):
        key = url.split('apikey=')[1]
        user, lists = ACCOUNTS[key]
        r = requests.Response()
        r.url, r.status_code = url, 200
        if key in down:
            r.status_code = 500
        elif '/user/?' in url and 'api.mdblist.com' in url:
            r.json = lambda: {'username': user}
        elif '/lists/user/' in url:
            r.json = lambda: lists
        elif f'/lists/{user}/new/json' in url:
            r.json = lambda: [{'id': 100, 'title': user, 'mediatype': 'movie'}]
        else:
            r.status_code = 404
        return r
    monkeypatch.setattr(mdb.requests, 'get', get)
    return settings, down


def test_lists_of_both_accounts(web):
    lists = mdb.get_user_lists()['lists']
    assert [(x['username'], x['name'], x['items_count']) for x in lists] == [('alice', 'New', 5), ('bob', 'New too', 4)]


@pytest.mark.parametrize('second, count', [('', 1), ('KEY1', 1), (' KEY2 ', 2), (None, 1)])
def test_blank_or_repeated_second_key(web, second, count):
    web[0]['api_key_2'] = second
    assert len(mdb.get_user_lists()['lists']) == count


def test_one_account_failing_keeps_the_other_and_hides_the_key(web, caplog):
    web[1].add('KEY1')
    result = mdb.get_user_lists()
    assert [x['username'] for x in result['lists']] == ['bob']
    assert 'KEY1' not in result['error'] + caplog.text


@pytest.mark.parametrize('list_id, owner', [(1, 'alice'), ('9', 'bob')])
def test_items_open_with_the_owning_account(web, list_id, owner, caplog):
    caplog.set_level('INFO')
    assert mdb.fetch_custom_list_items(list_id)['items'][0]['title'] == owner
    assert 'KEY' not in caplog.text


def test_adding_a_second_key_shows_its_lists_at_once(web, monkeypatch):
    from routes.discover_routes import mdblist as route
    monkeypatch.setattr(route, '_mdblist_personal_cache', {
        'index': {'data': [], 'keys': ['KEY1'], 'expires': datetime.now() + timedelta(minutes=5)}})
    with Flask('t').app_context(), mock.patch.object(route, 'get_mdblist_user_lists', mdb.get_user_lists):
        view = route.mdblist_personal_lists
        body = getattr(view, '__wrapped__', view)().get_json()
    assert [x['id'] for x in body['lists']] == [1, 9]
