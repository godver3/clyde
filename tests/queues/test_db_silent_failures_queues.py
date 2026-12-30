"""Checking/Upgrading queues: a failed DB read keeps state, Checking skips the
scrape_results blob, resolved TorBox queued: handles are persisted, and concurrent
UpgradingQueue instances don't lose each other's upgrade_states snapshots."""
import sqlite3
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
from queues import checking_queue
from queues.checking_queue import CheckingQueue


def _checking_queue(items=()):
    q = CheckingQueue.__new__(CheckingQueue)
    q.items = [dict(i) for i in items]
    q.checking_queue_times = {}
    q._torrent_providers = {'T1': 'torbox'}
    q._rediscovery_exhausted = set()
    q._plex_stall_held_at = {}
    q._finished_at = {}
    q._plex_scans = {}
    q._plex_scan_tried_at = {}
    q._plex_scan_no_library = set()
    q._hidden_checked = set()
    q._nzb_plex_scan_triggered = set()
    q._nzb_missing_counts = {}
    q._queued_promoted = set()
    return q


# ── update() on a failed read ────────────────────────────────────────────────

def test_checking_update_keeps_items_and_state_when_the_read_fails():
    q = _checking_queue([{'id': 1, 'filled_by_torrent_id': 'T1', 'debrid_provider': 'torbox'}])
    q.checking_queue_times[1] = 123.0
    with mock.patch('database.get_all_media_items', side_effect=sqlite3.OperationalError('disk I/O error')), \
         mock.patch.object(CheckingQueue, '_checking_columns', return_value=None):
        q.update()
    assert [i['id'] for i in q.items] == [1]
    assert q._torrent_providers == {'T1': 'torbox'}
    assert q.checking_queue_times == {1: 123.0}


def test_checking_update_still_drops_items_when_the_table_really_is_empty():
    q = _checking_queue([{'id': 1, 'filled_by_torrent_id': 'T1'}])
    with mock.patch('database.get_all_media_items', return_value=[]), \
         mock.patch.object(CheckingQueue, '_checking_columns', return_value=None):
        q.update()
    assert q.items == []
    assert 'T1' not in q._torrent_providers


def test_upgrading_update_keeps_items_when_the_read_fails():
    import queues.upgrading_queue as uq
    q = uq.UpgradingQueue.__new__(uq.UpgradingQueue)
    q.items = [{'id': 7}]
    q.upgrade_times = {}
    with mock.patch('database.get_all_media_items', side_effect=sqlite3.OperationalError('locked')):
        q.update()
    assert q.items == [{'id': 7}]


# ── Checking skips scrape_results ────────────────────────────────────────────

@pytest.fixture
def media_db(tmp_path):
    path = str(tmp_path / 'media_items.db')
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE media_items (id INTEGER PRIMARY KEY, state TEXT, scrape_results TEXT, "
                 "filled_by_torrent_id TEXT, ghostlisted INTEGER DEFAULT 0, last_updated TEXT)")
    conn.executemany("INSERT INTO media_items (id, state, scrape_results, filled_by_torrent_id) VALUES (?,?,?,?)",
                     [(1, 'Checking', '[{"huge": 1}]', 'queued:9'),
                      (2, 'Checking', '[{"huge": 2}]', 'queued:9'),
                      (3, 'Collected', None, 'queued:9'),
                      (4, 'Checking', None, 'other')])
    conn.commit()
    conn.close()

    def factory(*_a, **_k):
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        return c
    return factory


def test_checking_columns_exclude_scrape_results(media_db):
    with mock.patch.object(checking_queue, 'get_db_connection', media_db):
        cols = CheckingQueue._checking_columns()
    assert 'scrape_results' not in cols
    assert {'id', 'state', 'filled_by_torrent_id'} <= set(cols)


def test_checking_update_does_not_load_scrape_results(media_db):
    q = _checking_queue()
    from database import database_reading
    with mock.patch.object(checking_queue, 'get_db_connection', media_db), \
         mock.patch.object(database_reading, 'get_db_connection', media_db):
        q.update()
    assert sorted(i['id'] for i in q.items) == [1, 2, 4]
    assert all('scrape_results' not in i for i in q.items)


# ── queued: handle promotion ─────────────────────────────────────────────────

def test_resolved_queued_handle_is_persisted_for_every_row(media_db):
    from database import database_reading, database_writing
    q = _checking_queue()
    with mock.patch.object(database_reading, 'get_db_connection', media_db), \
         mock.patch.object(database_writing, 'get_db_connection', media_db):
        q._promote_queued_handle('queued:9', 4242)
    conn = media_db()
    rows = {r['id']: r['filled_by_torrent_id'] for r in conn.execute("SELECT id, filled_by_torrent_id FROM media_items")}
    assert rows == {1: '4242', 2: '4242', 3: '4242', 4: 'other'}  # includes the Collected sibling


@pytest.mark.parametrize('handle,real', [
    ('queued:9', 'queued:9'),   # still a handle
    ('queued:9', None),         # provider gave no id
    ('4242', '4243'),           # only queued: handles are rewritten
    ('queued:9', 'queued:10'),
])
def test_other_id_changes_are_left_alone(handle, real):
    q = _checking_queue()
    with mock.patch('database.database_reading.get_media_items_by_torrent_id') as get:
        q._promote_queued_handle(handle, real)
    get.assert_not_called()


def test_promotion_is_attempted_once_per_handle(media_db):
    from database import database_reading, database_writing
    q = _checking_queue()
    with mock.patch.object(database_reading, 'get_db_connection', media_db), \
         mock.patch.object(database_writing, 'get_db_connection', media_db), \
         mock.patch('database.database_writing.update_media_item') as upd:
        q._promote_queued_handle('queued:9', '4242')
        q._promote_queued_handle('queued:9', '4242')
    assert upd.call_count == 3  # three rows, first call only


def test_failed_promotion_is_retried_next_time():
    q = _checking_queue()
    with mock.patch('database.database_reading.get_media_items_by_torrent_id', side_effect=sqlite3.Error('x')):
        q._promote_queued_handle('queued:9', '4242')
    assert 'queued:9' not in q._queued_promoted


def test_get_torrent_progress_promotes_the_resolved_id():
    from debrid.status import TorrentFetchStatus
    q = _checking_queue()
    result = mock.Mock(status=TorrentFetchStatus.OK, data={'id': 4242, 'progress': 50, 'status': 'downloading'})
    provider = mock.Mock()
    provider.get_torrent_info_with_status.return_value = result
    q._provider_for_torrent = lambda tid: provider
    q._recorded_provider_name = lambda tid: 'torbox'
    with mock.patch.object(q, '_promote_queued_handle') as promote:
        assert q.get_torrent_progress('queued:9') == 50
    promote.assert_called_once_with('queued:9', 4242)


# ── upgrade_states: no lost snapshots ────────────────────────────────────────

@pytest.fixture
def upgrade_env(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    import queues.upgrading_queue as uq
    return uq


def test_concurrent_instances_keep_each_others_snapshots(upgrade_env):
    uq = upgrade_env
    a, b = uq.UpgradingQueue(), uq.UpgradingQueue()  # both loaded an empty file
    a.save_item_state({'id': 1, 'state': 'Collected'})
    b.save_item_state({'id': 2, 'state': 'Collected'})
    a.save_item_state({'id': 1, 'state': 'Upgrading'})

    fresh = uq.UpgradingQueue()
    assert sorted(fresh.upgrade_states) == [1, 2]
    assert len(fresh.upgrade_states[1]) == 2
    assert len(fresh.upgrade_states[2]) == 1


def test_a_popped_snapshot_stays_popped_for_other_instances(upgrade_env):
    uq = upgrade_env
    a = uq.UpgradingQueue()
    a.save_item_state({'id': 1, 'state': 'Collected'})
    b = uq.UpgradingQueue()
    c = uq.UpgradingQueue()
    c.save_item_state({'id': 2, 'state': 'Collected'})

    conn = mock.MagicMock()
    with mock.patch.object(uq, 'get_db_connection', return_value=conn), \
         mock.patch('database.scraper_grabs.mark_current_grab'):
        assert b.restore_item_state({'id': 1}) is True  # b's copy is stale: no id 2

    fresh = uq.UpgradingQueue()
    assert fresh.upgrade_states[1] == []
    assert len(fresh.upgrade_states[2]) == 1  # c's snapshot survived b's save


def test_restore_sees_a_snapshot_another_instance_saved_after_load(upgrade_env):
    uq = upgrade_env
    long_lived = uq.UpgradingQueue()
    uq.UpgradingQueue().save_item_state({'id': 5, 'state': 'Collected', 'title': 'X'})
    conn = mock.MagicMock()
    with mock.patch.object(uq, 'get_db_connection', return_value=conn), \
         mock.patch('database.scraper_grabs.mark_current_grab'):
        assert long_lived.restore_item_state({'id': 5}) is True
