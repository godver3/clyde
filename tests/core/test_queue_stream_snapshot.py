"""Queue SSE stream: one shared snapshot per tick; ready-Wanted count is grouped in SQL."""
import inspect
import sys
import threading
import time
from datetime import datetime, timedelta
from unittest import mock

import pytest


@pytest.fixture
def qr():
    with mock.patch.dict(sys.modules):
        import database  # noqa: F401  (app import order)
        from routes import queues_routes
        queues_routes._queue_stream_snapshots.clear()
        yield queues_routes
        queues_routes._queue_stream_snapshots.clear()


def test_snapshot_built_once_for_many_clients(qr, monkeypatch):
    builds = []
    monkeypatch.setattr(qr, '_build_queue_stream_payload',
                        lambda limit: builds.append(limit) or {'queue_counts': {'Wanted': 1}, 'n': len(builds)})
    results = []
    threads = [threading.Thread(target=lambda: results.append(qr.get_queue_stream_snapshot(100))) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert builds == [100]
    assert len({r[1] for r in results}) == 1  # identical serialized payload for every client


def test_snapshot_is_per_limit_and_expires(qr, monkeypatch):
    builds = []
    monkeypatch.setattr(qr, '_build_queue_stream_payload',
                        lambda limit: builds.append(limit) or {'queue_counts': {}, 'limit': limit})
    qr.get_queue_stream_snapshot(100)
    qr.get_queue_stream_snapshot(50)
    qr.get_queue_stream_snapshot(100)
    assert builds == [100, 50]
    monkeypatch.setattr(qr, 'QUEUE_STREAM_SNAPSHOT_TTL', 0)
    qr.get_queue_stream_snapshot(100)
    assert builds == [100, 50, 100]


def test_failed_build_is_not_cached(qr, monkeypatch):
    calls = []

    def build(limit):
        calls.append(limit)
        if len(calls) == 1:
            raise RuntimeError('db down')
        return {'queue_counts': {}}
    monkeypatch.setattr(qr, '_build_queue_stream_payload', build)
    with pytest.raises(RuntimeError):
        qr.get_queue_stream_snapshot(100)
    assert qr.get_queue_stream_snapshot(100)[0] == {'queue_counts': {}}


def test_two_stream_clients_share_one_build(qr, monkeypatch):
    from flask import Flask
    builds = []
    monkeypatch.setattr(qr, '_build_queue_stream_payload',
                        lambda limit: builds.append(limit) or {'program_status': 'Running', 'queue_counts': {'Wanted': 2}})
    monkeypatch.setattr(qr, 'get_program_status', lambda: 'Running')
    monkeypatch.setattr(qr, 'get_cached_setting', lambda *a, **k: 2.5)
    app = Flask(__name__)
    chunks = []
    for _ in range(2):
        with app.test_request_context('/api/queue-stream?limit=100'):
            resp = inspect.unwrap(qr.queue_stream)()
            gen = iter(resp.response)
            chunks.append(next(gen))
            gen.close()  # leaves the generator's app context before the request context pops
    assert builds == [100]
    assert chunks[0] == chunks[1] and '"Running"' in chunks[0]


def _insert_wanted(conn, rows):
    for rd, at, ver, typ, prd, state in rows:
        conn.execute("INSERT INTO media_items (imdb_id, title, state, type, release_date, airtime, version, physical_release_date) "
                     "VALUES ('tt1', 't', ?, ?, ?, ?, ?, ?)", (state, typ, rd, at, ver, prd))
    conn.commit()


def test_ready_wanted_count_matches_row_by_row(qr, app_db, monkeypatch):
    today = datetime.now().date()
    past = (today - timedelta(days=3)).strftime('%Y-%m-%d')
    future = (today + timedelta(days=30)).strftime('%Y-%m-%d')
    rows = ([(past, '20:00:00', '1080p', 'episode', None, 'Wanted')] * 5
            + [(past, None, '1080p', 'movie', None, 'Wanted')] * 3
            + [(past, None, '4k', 'movie', None, 'Wanted')] * 2
            + [(future, None, '1080p', 'movie', None, 'Wanted')] * 4
            + [(None, None, '1080p', 'movie', None, 'Wanted')] * 2
            + [(past, None, '1080p', 'movie', None, 'Collected')] * 6)  # not Wanted: ignored
    conn = app_db()
    try:
        _insert_wanted(conn, rows)
        qr._ready_wanted_cache.update({'value': None, 'timestamp': 0})
        # reference: the old behaviour, one scrape-time evaluation per Wanted row
        expected = 0
        now = datetime.now()
        for r in conn.execute("SELECT release_date, airtime, version, type, physical_release_date FROM media_items WHERE state='Wanted'").fetchall():
            item = dict(zip(('release_date', 'airtime', 'version', 'type', 'physical_release_date'), r))
            s = qr._compute_scrape_time(item)
            if s and not s.startswith(('Unknown', 'Error')):
                dt = None
                for fmt in ("%Y-%m-%d %I:%M %p", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                    try:
                        dt = datetime.strptime(s.split(' (')[0], fmt)
                        break
                    except ValueError:
                        pass
                if dt and dt <= now:
                    expected += 1
    finally:
        conn.close()
    assert expected == 10
    assert qr.get_ready_wanted_items_count() == expected


def test_ready_wanted_count_evaluates_each_combination_once(qr, app_db):
    past = (datetime.now().date() - timedelta(days=3)).strftime('%Y-%m-%d')
    conn = app_db()
    try:
        _insert_wanted(conn, [(past, None, '1080p', 'movie', None, 'Wanted')] * 50)
    finally:
        conn.close()
    qr._ready_wanted_cache.update({'value': None, 'timestamp': 0})
    with mock.patch.object(qr, 'compute_scrape_time_cached', wraps=qr.compute_scrape_time_cached) as spy:
        assert qr.get_ready_wanted_items_count() == 50
    assert spy.call_count == 1
