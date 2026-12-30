"""Repair Manager loads in bounded time (routes/debrid_manager/repair.py).

Each junk / unused / in-library check can scan media_items, so a page with
hundreds of broken entries stayed on "Loading…". Answers are cached, one
request spends at most _HIDDEN_BUDGET seconds on new ones, and repair actions
forget the cache.
"""
import time

import pytest

import database  # noqa: F401  (app import order)
from routes.debrid_manager import repair as r


@pytest.fixture(autouse=True)
def empty_cache():
    r._hidden_cache.clear()
    yield
    r._hidden_cache.clear()


def _entries(n):
    return [{'entry_name': f'Release {i}', 'info_hash': f'h{i}',
             'broken_files': [{'file_name': f'Release {i}.mkv'}]} for i in range(n)]


def test_answers_are_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(r, '_hidden_broken', lambda p, e: calls.append(e['entry_name']) or e['entry_name'] == 'Release 1')
    entries = _entries(3)
    far = time.monotonic() + 60
    assert r._hidden_flags('debrid', entries, far) == [False, True, False]
    assert r._hidden_flags('debrid', entries, far) == [False, True, False]
    assert len(calls) == 3


def test_past_the_deadline_entries_are_shown(monkeypatch):
    calls = []
    monkeypatch.setattr(r, '_hidden_broken', lambda p, e: calls.append(1) or True)
    assert r._hidden_flags('debrid', _entries(4), time.monotonic() - 1) == [False] * 4
    assert calls == []


def test_in_library_fails_closed_past_the_deadline(monkeypatch):
    monkeypatch.setattr(r, '_in_library', lambda *a: False)
    assert r._in_library_cached('debrid', 'h1', 'Release 1', time.monotonic() - 1) is True
    assert r._in_library_cached('debrid', 'h1', 'Release 1', time.monotonic() + 60) is False
    # cached now, so the deadline no longer matters
    assert r._in_library_cached('debrid', 'h1', 'Release 1', time.monotonic() - 1) is False


def test_a_repair_action_forgets_cached_answers():
    r._hidden_cache[('x',)] = (True, time.monotonic())
    wrapped = r._clears_checks(lambda: 'done')
    assert wrapped() == 'done'
    assert r._hidden_cache == {}


class _Engine:
    def __init__(self, entries):
        self.entries = entries

    def fetch_broken_items(self):
        return self.entries

    def get_health_summary(self):
        return {'healthy': 10, 'broken': len(self.entries), 'unknown': 0}


def test_summary_and_list_check_each_entry_once(monkeypatch):
    from flask import Flask
    calls = []
    monkeypatch.setattr(r, '_hidden_broken', lambda p, e: calls.append(e['entry_name']) or e['entry_name'] == 'Release 0')
    monkeypatch.setattr(r, '_in_library', lambda *a: True)
    monkeypatch.setattr(r, '_engines', lambda: [('debrid', _Engine(_entries(3)))])
    import database.nzb_repair_activity as act
    monkeypatch.setattr(act, 'get_repair_stats', lambda days=30: {})
    with Flask('t').app_context():
        summary = r.repairs_summary().get_json()
        broken = r.repairs_broken().get_json()
    assert summary['health']['debrid'] == {'healthy': 11, 'broken': 2, 'unknown': 0}
    assert [i['entry_name'] for i in broken['items']] == ['Release 1', 'Release 2']
    assert sorted(calls) == ['Release 0', 'Release 1', 'Release 2']


def test_delete_all_has_no_time_limit(monkeypatch):
    monkeypatch.setattr(r, '_HIDDEN_BUDGET', -1)   # any limited request would show everything
    monkeypatch.setattr(r, '_hidden_broken', lambda p, e: True)
    assert r._visible_broken('debrid', _Engine(_entries(2)), deadline=float('inf')) == []
    assert len(r._visible_broken('debrid', _Engine(_entries(2)))) == 0  # cached from the call above
