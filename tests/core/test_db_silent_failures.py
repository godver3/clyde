"""Silent DB failures: a failed read is not an empty table, post-processing hooks run
once, and the batch state update chunks its IN list and reports failure."""
import sqlite3
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
from database import database_reading, database_writing

SCHEMA = (
    "CREATE TABLE media_items (id INTEGER PRIMARY KEY, title TEXT, type TEXT, "
    "state TEXT CHECK (state != 'Bad'), last_updated TEXT, scrape_results TEXT, "
    "filled_by_torrent_id TEXT, version TEXT, ghostlisted INTEGER DEFAULT 0)"
)


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / 'media_items.db')
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA)
    conn.commit()
    conn.close()
    return path


def _connect(path):
    def factory(*_a, **_k):
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn
    return factory


def _insert(path, n, state='Wanted'):
    conn = sqlite3.connect(path)
    conn.executemany("INSERT INTO media_items (id, title, type, state) VALUES (?, ?, 'movie', ?)",
                     [(i, f'T{i}', state) for i in range(1, n + 1)])
    conn.commit()
    conn.close()


def _states(path):
    conn = sqlite3.connect(path)
    try:
        return [r[0] for r in conn.execute("SELECT state FROM media_items ORDER BY id")]
    finally:
        conn.close()


# ── stream_all_media_items / get_all_media_items ─────────────────────────────

def test_read_error_yields_nothing_by_default(tmp_path):
    # No media_items table: the query fails.
    empty = str(tmp_path / 'empty.db')
    sqlite3.connect(empty).close()
    with mock.patch.object(database_reading, 'get_db_connection', _connect(empty)):
        assert database_reading.get_all_media_items(state='Checking') == []


def test_read_error_raises_when_asked(tmp_path):
    empty = str(tmp_path / 'empty.db')
    sqlite3.connect(empty).close()
    with mock.patch.object(database_reading, 'get_db_connection', _connect(empty)):
        with pytest.raises(sqlite3.Error):
            database_reading.get_all_media_items(state='Checking', raise_on_error=True)
        with pytest.raises(sqlite3.Error):
            list(database_reading.stream_all_media_items(state='Checking', raise_on_error=True))


def test_read_success_unchanged_with_raise_on_error(db_path):
    _insert(db_path, 3, 'Checking')
    with mock.patch.object(database_reading, 'get_db_connection', _connect(db_path)):
        rows = database_reading.get_all_media_items(state='Checking', raise_on_error=True)
    assert [r['id'] for r in rows] == [1, 2, 3]


# ── update_media_item_state: hooks run once ──────────────────────────────────

def test_hook_lock_error_does_not_rerun_write_or_hook(db_path):
    _insert(db_path, 1)
    hook = mock.Mock(side_effect=sqlite3.OperationalError('database is locked'))
    with mock.patch.object(database_writing, 'get_db_connection', _connect(db_path)), \
         mock.patch.object(database_writing, 'handle_state_change', hook), \
         mock.patch.object(database_writing, 'log_state_change'):
        result = database_writing.update_media_item_state(1, 'Collected')
    assert hook.call_count == 1
    assert result is not None and result['state'] == 'Collected'
    assert _states(db_path) == ['Collected']


def test_hook_runs_once_after_successful_write(db_path):
    _insert(db_path, 1)
    hook = mock.Mock()
    with mock.patch.object(database_writing, 'get_db_connection', _connect(db_path)), \
         mock.patch.object(database_writing, 'handle_state_change', hook), \
         mock.patch.object(database_writing, 'log_state_change'):
        database_writing.update_media_item_state(1, 'Upgrading')
        database_writing.update_media_item_state(1, 'Wanted')
        database_writing.update_media_item_state(1, 'Collected', skip_state_change_hook=True)
    assert hook.call_count == 1  # only the Upgrading transition


def test_write_lock_error_is_still_retried(db_path):
    _insert(db_path, 1)
    real = _connect(db_path)
    calls = {'n': 0}

    def flaky(*a, **k):
        calls['n'] += 1
        if calls['n'] == 1:
            raise sqlite3.OperationalError('database is locked')
        return real()

    with mock.patch.object(database_writing, 'get_db_connection', flaky), \
         mock.patch.object(database_writing, 'handle_state_change'), \
         mock.patch.object(database_writing, 'log_state_change'), \
         mock.patch('database.core.time.sleep'):
        result = database_writing.update_media_item_state(1, 'Collected')
    assert result is not None and calls['n'] == 2


def test_write_error_returns_none_and_skips_hook(db_path):
    _insert(db_path, 1)
    hook = mock.Mock()
    with mock.patch.object(database_writing, 'get_db_connection', _connect(db_path)), \
         mock.patch.object(database_writing, 'handle_state_change', hook), \
         mock.patch.object(database_writing, 'log_state_change'):
        assert database_writing.update_media_item_state(1, 'Bad') is None  # CHECK constraint
    assert hook.call_count == 0
    assert _states(db_path) == ['Wanted']


# ── update_media_items_state_batch ───────────────────────────────────────────

def test_batch_chunks_a_large_in_list(db_path):
    _insert(db_path, 1500)
    hook = mock.Mock()
    with mock.patch.object(database_writing, 'get_db_connection', _connect(db_path)), \
         mock.patch.object(database_writing, 'handle_state_change', hook):
        ok = database_writing.update_media_items_state_batch(list(range(1, 1501)), 'Collected')
    assert ok is True
    assert set(_states(db_path)) == {'Collected'}
    assert hook.call_count == 1500


def test_batch_failure_is_reported_and_rolled_back(db_path):
    _insert(db_path, 1200)
    hook = mock.Mock()
    with mock.patch.object(database_writing, 'get_db_connection', _connect(db_path)), \
         mock.patch.object(database_writing, 'handle_state_change', hook):
        ok = database_writing.update_media_items_state_batch(list(range(1, 1201)), 'Bad')
    assert ok is False
    assert set(_states(db_path)) == {'Wanted'}
    assert hook.call_count == 0


def test_batch_hook_error_does_not_rerun_or_fail_the_batch(db_path):
    _insert(db_path, 3)
    hook = mock.Mock(side_effect=sqlite3.OperationalError('database is locked'))
    with mock.patch.object(database_writing, 'get_db_connection', _connect(db_path)), \
         mock.patch.object(database_writing, 'handle_state_change', hook):
        ok = database_writing.update_media_items_state_batch([1, 2, 3], 'Collected')
    assert ok is True
    assert hook.call_count == 3
    assert _states(db_path) == ['Collected'] * 3


def test_batch_empty_list_is_a_noop(db_path):
    assert database_writing.update_media_items_state_batch([], 'Collected') is True
