"""Database page "all blacklisted" filter runs as one subquery; filter totals are cached."""
import importlib
import sqlite3
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
from database.database_reading import ALL_BLACKLISTED_VERSIONS_SQL, get_items_with_all_blacklisted_versions

index_mod = importlib.import_module('routes.database_routes.index')

COLUMNS = ['id', 'title', 'year', 'type', 'state', 'version', 'season_number', 'episode_number',
           'ghostlisted', 'filled_by_torrent_id', 'imdb_id', 'tmdb_id', 'size']

ROWS = [
    # movie, both versions blacklisted -> 1, 2
    (1, 'A', 2000, 'movie', 'Blacklisted', '1080p', None, None, 0, None, 'tt1', '1', None),
    (2, 'A', 2000, 'movie', 'Blacklisted', '4k', None, None, 0, None, 'tt1', '1', None),
    # movie, one version collected -> none
    (3, 'B', 2000, 'movie', 'Blacklisted', '1080p', None, None, 0, None, 'tt2', '2', None),
    (4, 'B', 2000, 'movie', 'Collected', '4k', None, None, 0, None, 'tt2', '2', None),
    # episodes: S1E1 all blacklisted (5, 6); S1E2 mixed (7 bl, 8 wanted); null season/episode group (9)
    (5, 'C', 2001, 'episode', 'Blacklisted', '1080p', 1, 1, 0, None, 'tt3', '3', None),
    (6, 'C', 2001, 'episode', 'Blacklisted', '4k', 1, 1, 0, None, 'tt3', '3', None),
    (7, 'C', 2001, 'episode', 'Blacklisted', '1080p', 1, 2, 0, None, 'tt3', '3', None),
    (8, 'C', 2001, 'episode', 'Wanted', '4k', 1, 2, 0, None, 'tt3', '3', None),
    (9, 'C', 2001, 'episode', 'Blacklisted', '1080p', None, None, 0, None, 'tt3', '3', None),
    # a ghostlisted collected sibling is ignored, so the blacklisted row still counts
    (10, 'D', 2002, 'movie', 'Blacklisted', '1080p', None, None, 0, None, 'tt4', '4', None),
    (11, 'D', 2002, 'movie', 'Collected', '4k', None, None, 1, None, 'tt4', '4', None),
    # ghostlisted blacklisted row, and rows without an imdb_id, never match
    (12, 'E', 2003, 'movie', 'Blacklisted', '1080p', None, None, 1, None, 'tt5', '5', None),
    (13, 'F', 2004, 'movie', 'Blacklisted', '1080p', None, None, 0, None, None, '6', None),
    (14, 'G', 2005, 'movie', 'Blacklisted', '1080p', None, None, 0, None, '', '7', None),
    # a movie and an episode sharing an imdb_id do not group together
    (15, 'H', 2006, 'movie', 'Blacklisted', '1080p', None, None, 0, None, 'tt8', '8', None),
    (16, 'H', 2006, 'episode', 'Collected', '1080p', 1, 1, 0, None, 'tt8', '8', None),
    # NULL state counts as "not blacklisted"
    (17, 'I', 2007, 'movie', 'Blacklisted', '1080p', None, None, 0, None, 'tt9', '9', None),
    (18, 'I', 2007, 'movie', None, '4k', None, None, 0, None, 'tt9', '9', None),
]
EXPECTED = [1, 2, 5, 6, 9, 10, 15]


@pytest.fixture
def db(tmp_path):
    path = tmp_path / 'media_items.db'
    conn = sqlite3.connect(path)
    conn.execute(f"CREATE TABLE media_items ({', '.join(COLUMNS)})")
    conn.executemany(f"INSERT INTO media_items VALUES ({', '.join('?' * len(COLUMNS))})", ROWS)
    conn.commit()
    conn.close()
    return path


def _get(db, **args):
    from flask import Flask
    app = Flask(__name__)
    app.secret_key = 'test'
    counts = {'total_movies': 0, 'total_shows': 0, 'total_episodes': 0}
    with mock.patch('database.get_db_connection', side_effect=lambda: sqlite3.connect(db)), \
            mock.patch.object(index_mod, 'get_basic_collection_counts', return_value=counts), \
            mock.patch.object(index_mod, 'get_content_source_display_names', return_value={}), \
            app.test_request_context('/database/', query_string=args):
        rv = index_mod.index.__wrapped__()
    return rv.get_json()


ALL_BLACKLISTED = '[{"column": "state", "operator": "equals", "value": "all_blacklisted"}]'


def test_subquery_selects_only_fully_blacklisted_items(db):
    conn = sqlite3.connect(db)
    ids = [r[0] for r in conn.execute(f"SELECT id FROM media_items WHERE {ALL_BLACKLISTED_VERSIONS_SQL} ORDER BY id")]
    assert ids == EXPECTED


def test_reading_function_uses_same_predicate(db):
    with mock.patch('database.database_reading.get_db_connection', side_effect=lambda: _row_conn(db)):
        assert sorted(get_items_with_all_blacklisted_versions()) == EXPECTED


def _row_conn(db):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


def test_page_filter_inlines_subquery_without_id_list(db):
    data = _get(db, ids_only='1', filters=ALL_BLACKLISTED, sort_column='id', sort_order='asc')
    assert data == {'ids': [str(i) for i in EXPECTED]}


def test_page_filter_total_count_and_scroll(db):
    data = _get(db, ajax='1', filters=ALL_BLACKLISTED, per_page='100', page='1')
    assert data['total_count'] == len(EXPECTED)
    assert sorted(int(i['id']) for i in data['items']) == EXPECTED


def test_all_blacklisted_combined_with_other_filter(db):
    filters = ('[{"column": "state", "operator": "equals", "value": "all_blacklisted"},'
               ' {"column": "type", "operator": "equals", "value": "episode"}]')
    data = _get(db, ids_only='1', filters=filters, filter_logic='AND', sort_column='id', sort_order='asc')
    assert data == {'ids': ['5', '6', '9']}


def test_counts_are_cached_per_filter_signature(db):
    first = _get(db, ajax='1', per_page='100', page='1')
    assert first['total_count'] == 16  # ghostlisted rows hidden
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM media_items WHERE id IN (13, 14)")
    conn.commit()
    conn.close()
    # same filter within the TTL: cached totals
    assert _get(db, ajax='1', per_page='100', page='1')['total_count'] == 16
    # another filter signature is computed fresh
    assert _get(db, ajax='1', per_page='100', page='1', filters=ALL_BLACKLISTED)['total_count'] == len(EXPECTED)
    # after the TTL the first filter is recounted
    with mock.patch.object(index_mod, 'COUNT_CACHE_TTL_SECONDS', 0):
        assert _get(db, ajax='1', per_page='100', page='1')['total_count'] == 14
