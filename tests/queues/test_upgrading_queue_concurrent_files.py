"""Concurrent UpgradingQueue instances don't lose each other's entries in
upgrades.pkl, failed_upgrades.pkl and upgrade_times.pkl (upgrade_states.pkl is
covered in test_db_silent_failures_queues.py)."""
from datetime import datetime, timedelta

import pytest

import database  # noqa: F401  (app import order)


@pytest.fixture
def uq(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    import queues.upgrading_queue as uq
    return uq


def _item(item_id):
    return {'id': item_id, 'last_updated': datetime(2024, 1, 1).isoformat()}


# ── upgrades.pkl ─────────────────────────────────────────────────────────────

def test_upgrades_data_interleaved_adds_survive(uq):
    a, b = uq.UpgradingQueue(), uq.UpgradingQueue()  # both loaded an empty file
    a.add_item(_item(1))
    b.add_item(_item(2))
    a.add_item(_item(3))
    assert sorted(uq.UpgradingQueue().upgrades_data) == [1, 2, 3]


def test_upgrades_data_removal_sticks_and_others_entries_survive(uq):
    a = uq.UpgradingQueue()
    a.add_item(_item(1))
    b = uq.UpgradingQueue()
    c = uq.UpgradingQueue()
    c.add_item(_item(2))
    b.remove_item({'id': 1})          # b's copy is stale: it has no id 2
    a.add_item(_item(3))              # a still holds id 1 from before the removal
    fresh = uq.UpgradingQueue().upgrades_data
    assert sorted(fresh) == [2, 3]


def test_upgrades_data_counts_and_history_merge(uq):
    a = uq.UpgradingQueue()
    a.add_item(_item(1))
    b = uq.UpgradingQueue()
    now = datetime(2024, 5, 1)
    for q, name, when in ((a, 'a.mkv', now), (b, 'b.mkv', now + timedelta(seconds=1)), (a, 'c.mkv', now + timedelta(seconds=2))):
        q.upgrades_data[1]['count'] += 1
        q.upgrades_data[1]['history'].append({'datetime': when, 'new_file': name, 'original_file': 'old.mkv'})
        q.save_upgrades_data()
    fresh = uq.UpgradingQueue().upgrades_data[1]
    assert fresh['count'] == 3
    assert [h['new_file'] for h in fresh['history']] == ['a.mkv', 'b.mkv', 'c.mkv']


# ── failed_upgrades.pkl ──────────────────────────────────────────────────────

def test_failed_upgrades_interleaved_adds_survive(uq):
    a, b = uq.UpgradingQueue(), uq.UpgradingQueue()
    a.add_failed_upgrade('x', {'title': 't1', 'magnet': 'magnet:?xt=urn:btih:1'})
    b.add_failed_upgrade('y', {'title': 't2', 'magnet': 'magnet:?xt=urn:btih:2'})
    a.add_failed_upgrade('x', {'title': 't3', 'magnet': 'magnet:?xt=urn:btih:3'})
    b.add_failed_upgrade('x', {'title': 't4', 'magnet': 'magnet:?xt=urn:btih:4'})
    fresh = uq.UpgradingQueue().failed_upgrades
    assert sorted(fresh) == ['x', 'y']
    assert sorted(e['title'] for e in fresh['x']) == ['t1', 't3', 't4']
    assert [e['title'] for e in fresh['y']] == ['t2']


def test_failed_upgrades_removed_entry_sticks(uq):
    a = uq.UpgradingQueue()
    a.add_failed_upgrade('x', {'title': 't1', 'magnet': 'm1'})
    a.add_failed_upgrade('x', {'title': 't2', 'magnet': 'm2'})
    a.add_failed_upgrade('gone', {'title': 'g', 'magnet': 'mg'})
    b = uq.UpgradingQueue()
    c = uq.UpgradingQueue()
    c.add_failed_upgrade('z', {'title': 't9', 'magnet': 'm9'})
    b.failed_upgrades['x'] = [e for e in b.failed_upgrades['x'] if e['title'] != 't1']
    del b.failed_upgrades['gone']
    b.save_failed_upgrades()
    a.add_failed_upgrade('x', {'title': 't3', 'magnet': 'm3'})  # a still holds the removed entries
    fresh = uq.UpgradingQueue().failed_upgrades
    assert sorted(fresh) == ['x', 'z']
    assert sorted(e['title'] for e in fresh['x']) == ['t2', 't3']


def test_failed_upgrades_refresh_sees_other_instances(uq):
    long_lived = uq.UpgradingQueue()
    uq.UpgradingQueue().add_failed_upgrade('x', {'title': 't', 'magnet': 'm'})
    assert 'x' not in long_lived.failed_upgrades
    long_lived._refresh_failed_upgrades()
    assert [e['magnet'] for e in long_lived.failed_upgrades['x']] == ['m']


# ── upgrade_times.pkl ────────────────────────────────────────────────────────

def test_upgrade_times_interleaved_adds_and_removes(uq):
    a = uq.UpgradingQueue()
    a.add_item(_item(1))
    a.add_item(_item(2))
    b = uq.UpgradingQueue()
    c = uq.UpgradingQueue()
    c.add_item(_item(3))
    b.upgrade_times.pop(1)             # b's copy is stale: it has no id 3
    b.save_upgrade_times()
    a.add_item(_item(4))               # a still holds id 1
    assert sorted(uq.UpgradingQueue().upgrade_times) == [2, 3, 4]


def test_upgrade_times_local_change_wins_and_others_win_when_untouched(uq):
    a = uq.UpgradingQueue()
    a.add_item(_item(1))
    a.add_item(_item(2))
    b = uq.UpgradingQueue()
    new = {'start_time': datetime(2030, 1, 1), 'time_added': '2030-01-01 00:00:00'}
    b.upgrade_times[1] = new
    b.save_upgrade_times()
    a.upgrade_times[2] = dict(new, time_added='mine')
    a.save_upgrade_times()
    fresh = uq.UpgradingQueue().upgrade_times
    assert fresh[1] == new            # a never touched id 1
    assert fresh[2]['time_added'] == 'mine'
