"""Every state change is kept in item_state_history (database/state_history.py)."""
import sqlite3

import pytest

from database.state_history import (caller_reason, ensure_state_history, prune_state_history, set_reason,
                                    state_change_reason, current_reason)


@pytest.fixture
def conn():
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE media_items (id INTEGER PRIMARY KEY, state TEXT, version TEXT, title TEXT)')
    ensure_state_history(conn)
    ensure_state_history(conn)  # idempotent
    yield conn
    conn.close()


def _history(conn, item_id=1):
    return conn.execute('SELECT old_state, new_state, version, reason FROM item_state_history '
                        'WHERE item_id = ? ORDER BY id', (item_id,)).fetchall()


def test_triggers_record_insert_change_and_delete(conn):
    conn.execute("INSERT INTO media_items (id, state, version) VALUES (1, 'Wanted', '1080p')")
    conn.execute("UPDATE media_items SET state = 'Scraping' WHERE id = 1")
    conn.execute("UPDATE media_items SET title = 'x' WHERE id = 1")          # not a state change
    conn.execute("UPDATE media_items SET state = 'Scraping' WHERE id = 1")   # same state
    conn.execute("UPDATE media_items SET state = 'Sleeping', version = '4k' WHERE id = 1")
    conn.execute("DELETE FROM media_items WHERE id = 1")
    assert _history(conn) == [
        (None, 'Wanted', '1080p', None),
        ('Wanted', 'Scraping', '1080p', None),
        ('Scraping', 'Sleeping', '4k', None),
        ('Sleeping', 'Deleted', '4k', None),
    ]


def test_bulk_sql_updates_are_recorded_per_row(conn):
    conn.executemany("INSERT INTO media_items (id, state) VALUES (?, 'Blacklisted')", [(1,), (2,), (3,)])
    conn.execute("UPDATE media_items SET state = 'Wanted' WHERE state = 'Blacklisted'")
    assert conn.execute("SELECT COUNT(*) FROM item_state_history WHERE new_state = 'Wanted'").fetchone()[0] == 3


def test_reason_goes_on_the_newest_row_once(conn):
    conn.execute("INSERT INTO media_items (id, state) VALUES (1, 'Scraping')")
    conn.execute("UPDATE media_items SET state = 'Sleeping' WHERE id = 1")
    set_reason(conn, 1, 'Sleeping', 'no results; wake 1/3')
    set_reason(conn, 1, 'Sleeping', 'second reason is ignored')
    set_reason(conn, 1, 'Wanted', 'wrong state is ignored')
    assert _history(conn)[-1] == ('Scraping', 'Sleeping', None, 'no results; wake 1/3')


def test_set_reason_without_history_table_never_raises():
    conn = sqlite3.connect(':memory:')
    set_reason(conn, 1, 'Wanted', 'anything')


def _add_history(conn, item_id, states, changed_at):
    conn.executemany("INSERT INTO item_state_history (item_id, new_state, changed_at) VALUES (?, ?, ?)",
                     [(item_id, st, changed_at) for st in states])


def test_prune_drops_old_rows_beyond_each_items_newest(conn):
    conn.execute("INSERT INTO media_items (id, state) VALUES (1, 'Collected')")
    conn.execute("DELETE FROM item_state_history")
    _add_history(conn, 1, [f'old{i}' for i in range(5)], '2020-01-01T00:00:00.000Z')
    _add_history(conn, 1, ['recent'], '2999-01-01T00:00:00.000Z')
    assert prune_state_history(90, conn=conn, keep_per_item=3) == 3
    assert [r[1] for r in _history(conn)] == ['old3', 'old4', 'recent']


def test_quiet_item_keeps_its_history(conn):
    # Collected a year ago and unchanged since: how it got there stays
    conn.execute("INSERT INTO media_items (id, state) VALUES (1, 'Collected')")
    conn.execute("DELETE FROM item_state_history")
    _add_history(conn, 1, ['Wanted', 'Scraping', 'Adding', 'Checking', 'Collected'], '2020-01-01T00:00:00.000Z')
    assert prune_state_history(90, conn=conn) == 0
    assert len(_history(conn)) == 5


def test_deleted_items_history_ages_out(conn):
    _add_history(conn, 7, ['Collected', 'Deleted'], '2020-01-01T00:00:00.000Z')
    _add_history(conn, 8, ['Deleted'], '2999-01-01T00:00:00.000Z')   # deleted recently: kept
    assert prune_state_history(90, conn=conn) == 2
    assert _history(conn, 7) == [] and len(_history(conn, 8)) == 1


def test_state_change_reason_nests_and_resets():
    assert current_reason() is None
    with state_change_reason('outer'):
        with state_change_reason('inner'):
            assert current_reason() == 'inner'
        assert current_reason() == 'outer'
    assert current_reason() is None


def test_caller_reason_names_the_calling_function():
    def some_queue_step():
        return caller_reason()
    assert some_queue_step() == 'test_state_history.some_queue_step'


def test_update_media_item_state_records_caller_and_reason(tmp_path, monkeypatch):
    """Against the real schema: the central writer's row carries who and why."""
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    from database.schema_management import create_tables, migrate_schema
    from database.database_writing import update_media_item_state
    from database.state_history import item_history
    create_tables()
    migrate_schema()
    db = sqlite3.connect(tmp_path / 'media_items.db')
    db.execute("INSERT INTO media_items (id, imdb_id, title, type, state, version) "
               "VALUES (1, 'tt1', 'Movie', 'movie', 'Scraping', '1080p')")
    db.commit()
    db.close()

    def scraping_step():
        with state_change_reason('no results; wake 1/3'):
            update_media_item_state(1, 'Sleeping')
    scraping_step()
    update_media_item_state(1, 'Wanted', reason='woken')

    history = item_history(1)
    assert [(h['old_state'], h['new_state']) for h in history] == [
        ('Sleeping', 'Wanted'), ('Scraping', 'Sleeping'), (None, 'Scraping')]
    assert history[1]['reason'] == 'test_state_history.scraping_step: no results; wake 1/3'
    assert history[0]['reason'] == 'test_state_history.test_update_media_item_state_records_caller_and_reason: woken'
    assert history[2]['reason'] is None


def test_database_page_item_history_endpoint(tmp_path, monkeypatch):
    from unittest import mock
    from flask import Flask
    from routes.database_routes import database_bp
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    from database.schema_management import create_tables, migrate_schema
    create_tables()
    migrate_schema()
    db = sqlite3.connect(tmp_path / 'media_items.db')
    db.execute("INSERT INTO media_items (id, imdb_id, title, type, state, version) "
               "VALUES (7, 'tt1', 'Movie', 'movie', 'Wanted', '1080p')")
    db.execute("UPDATE media_items SET state = 'Scraping' WHERE id = 7")
    db.commit()
    db.close()

    app = Flask(__name__)
    app.secret_key = 'test'
    app.register_blueprint(database_bp, url_prefix='/database')
    with mock.patch('routes.models.is_user_system_enabled', return_value=False):
        resp = app.test_client().get('/database/item_history/7')
        empty = app.test_client().get('/database/item_history/8')
    assert resp.status_code == 200
    body = resp.get_json()
    assert [(h['old_state'], h['new_state']) for h in body['history']] == [('Wanted', 'Scraping'), (None, 'Wanted')]
    assert body['kept_since']
    assert empty.get_json()['history'] == []
    assert body['grabs'] == [] and empty.get_json()['grabs'] == []
