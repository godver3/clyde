"""Library rows get stable episode IDs from cli_battery (database/episode_identity.py)."""
import sqlite3

import pytest

from database.episode_identity import ensure_episode_identity_columns, fill_missing_episode_ids


@pytest.fixture
def dbs(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    battery = sqlite3.connect(tmp_path / 'cli_battery.db')
    battery.executescript('''
        CREATE TABLE items (id INTEGER PRIMARY KEY, imdb_id TEXT UNIQUE, title TEXT);
        CREATE TABLE seasons (id INTEGER PRIMARY KEY, item_id INTEGER, season_number INTEGER);
        CREATE TABLE episodes (id INTEGER PRIMARY KEY, season_id INTEGER, episode_number INTEGER,
                               tvdb_id TEXT, tmdb_id TEXT);
        INSERT INTO items VALUES (1, 'tt1', 'Show'), (2, 'tt2', 'Other');
        INSERT INTO seasons VALUES (10, 1, 1), (11, 1, 2), (20, 2, 1);
        INSERT INTO episodes VALUES (100, 10, 1, 'v101', 'm101'), (101, 10, 2, 'v102', NULL),
                                    (102, 11, 1, 'v201', 'm201'), (200, 20, 1, 'v901', 'm901');
    ''')
    battery.commit()
    battery.close()

    conn = sqlite3.connect(tmp_path / 'media_items.db')
    conn.execute('''CREATE TABLE media_items (id INTEGER PRIMARY KEY, imdb_id TEXT, title TEXT, state TEXT, type TEXT,
                    season_number INTEGER, episode_number INTEGER, version TEXT)''')
    ensure_episode_identity_columns(conn)
    yield conn
    conn.close()


def _ids(conn, row_id):
    return conn.execute('SELECT episode_tvdb_id, episode_tmdb_id FROM media_items WHERE id = ?',
                        (row_id,)).fetchone()


def test_columns_are_added_once(dbs):
    ensure_episode_identity_columns(dbs)
    columns = [row[1] for row in dbs.execute('PRAGMA table_info(media_items)')]
    assert columns.count('episode_tvdb_id') == 1
    assert columns.count('episode_tmdb_id') == 1


def test_fills_by_show_season_episode_and_every_version(dbs):
    dbs.executemany('INSERT INTO media_items (id, imdb_id, type, season_number, episode_number, version) '
                    'VALUES (?, ?, ?, ?, ?, ?)', [
                        (1, 'tt1', 'episode', 1, 1, '1080p'),
                        (2, 'tt1', 'episode', 1, 1, '4k'),
                        (3, 'tt1', 'episode', 1, 2, '1080p'),
                        (4, 'tt1', 'episode', 2, 1, '1080p'),
                        (5, 'tt1', 'episode', 3, 1, '1080p'),   # not in battery
                        (6, 'tt1', 'movie', None, None, '1080p'),
                    ])
    assert fill_missing_episode_ids(conn=dbs) == 4
    assert _ids(dbs, 1) == ('v101', 'm101')
    assert _ids(dbs, 2) == ('v101', 'm101')
    assert _ids(dbs, 3) == ('v102', None)
    assert _ids(dbs, 4) == ('v201', 'm201')
    assert _ids(dbs, 5) == (None, None)
    assert _ids(dbs, 6) == (None, None)
    # Nothing left that battery can fill
    assert fill_missing_episode_ids(conn=dbs) == 0


def test_never_overwrites_an_id_already_set(dbs):
    # The row was renumbered by an order change: it keeps the episode it is
    dbs.execute("INSERT INTO media_items (id, imdb_id, type, season_number, episode_number, "
                "episode_tvdb_id) VALUES (1, 'tt1', 'episode', 1, 1, 'v555')")
    fill_missing_episode_ids(conn=dbs)
    assert _ids(dbs, 1) == ('v555', 'm101')


def test_limited_to_one_show(dbs):
    dbs.executemany("INSERT INTO media_items (id, imdb_id, type, season_number, episode_number) "
                    "VALUES (?, ?, 'episode', 1, 1)", [(1, 'tt1'), (2, 'tt2')])
    assert fill_missing_episode_ids('tt2', conn=dbs) == 1
    assert _ids(dbs, 1) == (None, None)
    assert _ids(dbs, 2) == ('v901', 'm901')


def test_battery_detached_afterwards(dbs):
    fill_missing_episode_ids(conn=dbs)
    names = [row[1] for row in dbs.execute('PRAGMA database_list')]
    assert names == ['main']


def test_no_battery_database_is_a_no_op(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path / 'empty'))
    conn = sqlite3.connect(':memory:')
    assert fill_missing_episode_ids(conn=conn) == 0


def test_battery_without_tables_is_a_no_op(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    sqlite3.connect(tmp_path / 'cli_battery.db').close()
    conn = sqlite3.connect(tmp_path / 'media_items.db')
    conn.execute('CREATE TABLE media_items (id INTEGER PRIMARY KEY, imdb_id TEXT, type TEXT, '
                 'season_number INTEGER, episode_number INTEGER)')
    ensure_episode_identity_columns(conn)
    assert fill_missing_episode_ids(conn=conn) == 0
    assert [row[1] for row in conn.execute('PRAGMA database_list')] == ['main']


def _renumber_in_battery(tmp_path, episode_id, season_id, number):
    with sqlite3.connect(tmp_path / 'cli_battery.db') as battery:
        battery.execute('UPDATE episodes SET season_id = ?, episode_number = ? WHERE id = ?',
                        (season_id, number, episode_id))


def test_renumbered_rows_only_after_the_metadata_moves_an_episode(dbs, tmp_path):
    from database.episode_identity import renumbered_rows
    dbs.executemany("INSERT INTO media_items (id, imdb_id, type, season_number, episode_number, version) "
                    "VALUES (?, 'tt1', 'episode', ?, ?, ?)", [(1, 1, 1, '1080p'), (2, 1, 1, '4k'), (3, 1, 2, '1080p')])
    fill_missing_episode_ids(conn=dbs)
    assert renumbered_rows(conn=dbs) == []

    # TVDB moves "v102" from S01E02 to S02E05
    _renumber_in_battery(tmp_path, 101, 11, 5)
    rows = renumbered_rows(conn=dbs)
    assert [(r['id'], r['season'], r['episode'], r['now_season'], r['now_episode'], r['matched_by'])
            for r in rows] == [(3, 1, 2, 2, 5, 'tvdb')]
    assert renumbered_rows('tt2', conn=dbs) == []
    assert [r['id'] for r in renumbered_rows('tt1', conn=dbs)] == [3]
    # Reported only: the row keeps its numbers and its ID
    assert dbs.execute('SELECT season_number, episode_number, episode_tvdb_id FROM media_items WHERE id = 3'
                       ).fetchone() == (1, 2, 'v102')


def test_renumbered_by_tmdb_id_when_the_row_has_no_tvdb_id(dbs, tmp_path):
    from database.episode_identity import renumbered_rows
    dbs.execute("INSERT INTO media_items (id, imdb_id, type, season_number, episode_number, episode_tmdb_id) "
                "VALUES (1, 'tt1', 'episode', 1, 1, 'm101')")
    _renumber_in_battery(tmp_path, 100, 11, 7)
    assert [(r['id'], r['now_season'], r['now_episode'], r['matched_by'])
            for r in renumbered_rows(conn=dbs)] == [(1, 2, 7, 'tmdb')]


def test_an_id_on_two_positions_says_nothing(dbs, tmp_path):
    from database.episode_identity import renumbered_rows
    dbs.execute("INSERT INTO media_items (id, imdb_id, type, season_number, episode_number, episode_tvdb_id) "
                "VALUES (1, 'tt1', 'episode', 1, 1, 'v101')")
    with sqlite3.connect(tmp_path / 'cli_battery.db') as battery:
        battery.execute("UPDATE episodes SET tvdb_id = 'v101' WHERE id = 102")
    assert renumbered_rows(conn=dbs) == []
