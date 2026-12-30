"""Discover's special lists need Trakt or Scrob connected.

They were always offered, and without the account each one failed with "check your TMDB
API configuration", which had nothing to do with it.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from flask import Flask

ROOT = Path(__file__).parents[2]
SOURCE = (ROOT / 'static/js/discover.js').read_text()


def _function(name):
    return re.search(rf'^function {name}\(.*?^}}', SOURCE, re.S | re.M).group(0)


def _run(script):
    if not shutil.which('node'):
        pytest.skip('node is not installed')
    return json.loads(subprocess.run(['node', '-e', script], capture_output=True, text=True, check=True).stdout)


@pytest.mark.parametrize('trakt, scrob, expected', [
    ('false', 'true', ['Scrob — Special Lists']),
    ('true', 'false', ['Trakt — Special Lists']),
    ('false', 'false', ['Connect Trakt, Scrob or MDBList in Settings > Tracking accounts']),
])
def test_only_connected_accounts_offer_special_lists(trakt, scrob, expected):
    lists = SOURCE[SOURCE.index('const PERSONAL_SPECIAL_LISTS'):SOURCE.index('function populatePersonalDropdown')]
    headers = _run(f"""
        const el = () => ({{children: [], dataset: {{}}, addEventListener() {{}}, appendChild(c) {{ this.children.push(c); }}}});
        const menu = el();
        const document = {{getElementById: () => menu, createElement: el,
            querySelector: () => ({{dataset: {{traktConnected: '{trakt}', scrobConnected: '{scrob}'}}}})}};
        const window = {{personalState: {{myListsLoaded: true}}}};
        const escapeDiscoverText = (s) => s;
        {lists}
        {_function('trackerConnected')}
        {_function('populatePersonalDropdown')}
        populatePersonalDropdown([], [], []);
        console.log(JSON.stringify(menu.children.filter(c => c.className === 'mdblist-dropdown-header').map(c => c.textContent)));
    """)
    assert headers == expected


def test_error_text_is_shown_but_raw_exceptions_are_not():
    texts = _run(f"""
        {_function('listErrorText')}
        console.log(JSON.stringify([
            listErrorText({{ok: true}}, {{error: 'Trakt is not connected.'}}, 'Failed'),
            listErrorText({{ok: false}}, {{error: 'https://host/?apikey=secret'}}, 'Failed')]));
    """)
    assert texts == ['Trakt is not connected.', 'Failed']
    assert "getElementById('error-state-message')" in _function('showError')
    assert 'id="error-state-message"' in (ROOT / 'templates/discover.html').read_text()


def test_trakt_special_list_says_trakt_is_not_connected():
    from routes.discover_routes import trakt_lists
    view = trakt_lists.trakt_special_list
    while hasattr(view, '__wrapped__'):
        view = view.__wrapped__
    with Flask(__name__).test_request_context(), \
            mock.patch('content_checkers.trakt.get_trakt_config', return_value={}), \
            mock.patch.object(trakt_lists, 'get_setting', return_value=''):
        data = view('trending').get_json()
    assert data['success'] is False
    assert data['error'] == trakt_lists.TRAKT_NOT_CONNECTED
