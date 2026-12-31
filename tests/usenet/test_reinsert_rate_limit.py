"""Re-adding an NZB while its indexer is rate limiting must not give the release up."""
import inspect
import sqlite3
from unittest import mock

import database  # noqa: F401  (app import order: avoids a debrid<->database import cycle)
import requests
from flask import Flask


def test_rate_limited_reinsert_leaves_the_item_alone():
    from routes import debrid_manager_routes as dm
    conn = sqlite3.connect(':memory:')
    cols = ('id, title, year, type, imdb_id, tmdb_id, season_number, episode_number, version, genres, '
            'filled_by_torrent_id, scrape_results')
    conn.execute(f'CREATE TABLE media_items ({cols})')
    conn.execute("INSERT INTO media_items (id, title) VALUES (1, 'X')")
    resp = requests.Response()
    resp.status_code = 429
    with Flask('t').test_request_context(json={'item_id': 1, 'nzb_url': 'https://api.nzbgeek.info/api?t=get&id=1'}), \
         mock.patch('database.core.get_db_connection', return_value=conn), \
         mock.patch('usenet.get_usenet_client') as client, mock.patch('usenet.reset_usenet_client'), \
         mock.patch('routes.api_tracker.api.get', side_effect=requests.HTTPError('429', response=resp)), \
         mock.patch('utilities.repair.send_broken_to_wanted') as wanted:
        body, status = inspect.unwrap(dm.api_nzb_reinsert)()
    assert status == 503 and body.get_json()['success'] is False
    wanted.assert_not_called()
    client.return_value.add_nzb_content.assert_not_called()
