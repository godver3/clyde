from datetime import datetime
from time import time
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

import database  # noqa: F401 (preserve application import order)
from database import repair_scan
from usenet import debrid_repair_engine, repair_engine, repair_window


@pytest.fixture(autouse=True)
def _every_entry_is_clydes(monkeypatch):
    # These fake mounts list releases no test library has; ownership is tested in
    # test_repair_send_to_wanted.py.
    for module in (repair_engine, debrid_repair_engine):
        monkeypatch.setattr(module, 'only_clydes', lambda entries: list(entries or []))


@pytest.fixture(autouse=True)
def scan_db(monkeypatch, tmp_path):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    repair_scan.create_repair_scan_table()


def make_entry(name, protocol='nzb', **overrides):
    return {
        'entry_name': name, 'protocol': protocol, 'status': 'healthy',
        'last_checked_at': 'old', **overrides,
    }


def history(limit=20, offset=0):
    return repair_scan.get_repair_scan_history(limit, offset)


def test_run_progress_and_finished_totals():
    entries = {
        'new': make_entry('new'),
        'bad': make_entry('bad', 'torrent'),
        'already': make_entry('already'),
    }
    repair_scan.record_repair_scan_check('nzb', 'already', checked_at=100)
    repair_scan.record_repair_scan_check('nzb', 'removed', checked_at=1)
    mount = Mock()
    mount.list_repair_health.side_effect = lambda **_: [entry.copy() for entry in entries.values()]
    mount.get_entry_health.side_effect = lambda name, **_: entries[name].copy()

    def recheck(name, **_):
        [run], total, status = history()
        assert total == 1
        assert status['running'] and run['ended_at'] is None
        assert run['total'] == 3
        assert (run['checked'], run['broken'], run['remaining']) == (
            (0, 0, 2) if name == 'new' else (1, 0, 1)
        )
        entries[name]['last_checked_at'] = 'fresh'
        entries[name]['status'] = 'broken' if name == 'bad' else 'healthy'
        return 202

    mount.recheck_entry_health.side_effect = recheck
    scanner = repair_engine.RollingRepairScan()
    sources = {'nzb': (mount, None), 'torrent': (mount, None)}
    assert scanner.run(sources, lambda: True, window_start=100)
    assert scanner.run(sources, lambda: True, window_start=100)

    [run], total, status = history()
    assert total == 1
    assert run['status'] == 'finished'
    assert run['ended_at'] >= run['started_at']
    assert (run['checked'], run['broken'], run['total'], run['remaining']) == (2, 1, 3, 0)
    assert run['by_protocol'] == {
        'nzb': {'checked': 1, 'broken': 0}, 'torrent': {'checked': 1, 'broken': 1},
    }
    assert status == {
        'running': False, 'library_total': 3, 'checked_ever': 3, 'oldest_check_at': 100,
    }


@pytest.mark.parametrize('window_ended', [True, False])
def test_interrupted_check_closes_the_run(window_ended):
    mount = Mock()
    mount.list_repair_health.return_value = [make_entry('entry')]
    mount.recheck_entry_health.return_value = 202
    scanner = repair_engine.RollingRepairScan()
    scanner.window_end = time() + (-60 if window_ended else 60)

    assert not scanner.run(
        {'nzb': (mount, None)}, lambda: not mount.recheck_entry_health.called, window_start=0,
    )
    [run], _, status = history()
    assert run['status'] == ('window_closed' if window_ended else 'stopped')
    assert run['ended_at'] is not None and run['message']
    assert (run['checked'], run['remaining']) == (0, 1)
    assert not status['running']

    # A result collected on a later pass still belongs to the pass that dispatched it.
    mount.list_repair_health.return_value = [make_entry('entry', last_checked_at='fresh')]
    mount.get_entry_health.return_value = make_entry('entry', last_checked_at='fresh')
    assert scanner.run({'nzb': (mount, None)}, lambda: True, window_start=0)
    [updated], _, _ = history()
    assert (updated['id'], updated['status'], updated['ended_at']) == (
        run['id'], run['status'], run['ended_at'],
    )
    assert (updated['checked'], updated['remaining']) == (1, 0)


def test_waiting_for_busy_mount_creates_no_run():
    mount = Mock()
    mount.list_repair_health.return_value = [make_entry('entry', status='checking')]
    assert not repair_engine.RollingRepairScan().run(
        {'nzb': (mount, None)}, lambda: True, window_start=0,
    )
    mount.recheck_entry_health.assert_not_called()
    assert history()[:2] == ([], 0)


def test_unhandled_error_closes_the_run_without_opening_another_in_the_same_window():
    mount = Mock()
    mount.list_repair_health.return_value = [make_entry('entry')]
    scanner = repair_engine.RollingRepairScan()
    args = ({'nzb': (mount, None)}, lambda: True)

    mount.recheck_entry_health.side_effect = RuntimeError('mount failed')
    with pytest.raises(RuntimeError, match='mount failed'):
        scanner.run(*args, window_start=0)
    [run], _, _ = history()
    assert run['status'] == 'error'
    assert run['ended_at'] is not None and run['message']
    assert (run['checked'], run['broken'], run['remaining']) == (0, 0, 1)

    mount.recheck_entry_health.side_effect = None
    mount.recheck_entry_health.return_value = 404
    assert not scanner.run(*args, window_start=0)
    assert history()[0] == [run]


@pytest.mark.parametrize('failure', [503, 404])
def test_retries_share_one_history_row_and_new_window_opens_another(failure, monkeypatch):
    now = time()
    failed = make_entry('bad')
    healthy = make_entry('good')
    mount = Mock()
    mount.list_repair_health.side_effect = lambda **_: [failed.copy(), healthy.copy()]
    mount.get_entry_health.side_effect = lambda name, **_: (failed if name == 'bad' else healthy).copy()
    scanner = repair_engine.RollingRepairScan()
    args = ({'nzb': (mount, None)}, lambda: True)
    ticks = iter(range(0, 1000, 61))
    monkeypatch.setattr(repair_engine.time, 'monotonic', lambda: next(ticks))
    monkeypatch.setattr(repair_engine.time, 'sleep', lambda _: None)

    def recheck(name, **_):
        if name == 'bad':
            return failure
        healthy['last_checked_at'] += ' fresh'
        return 202

    mount.recheck_entry_health.side_effect = recheck
    assert not scanner.run(*args, window_start=now - 60)
    [first], total, status = history()
    assert total == 1 and status['running'] and first['ended_at'] is None
    assert (first['checked'], first['total'], first['remaining']) == (1, 2, 1)
    for _ in range(3):
        assert not scanner.run(*args, window_start=now - 60)
        assert history()[0] == [first]

    assert not scanner.run(*args, window_start=now + 60)
    [next_run, closed], total, status = history()
    assert total == 2 and status['running']
    assert next_run['id'] != first['id'] and next_run['status'] == 'running'
    assert closed['id'] == first['id'] and closed['status'] == 'window_closed'
    assert (closed['checked'], closed['total'], closed['remaining']) == (1, 2, 1)
    assert closed['ended_at'] is not None
    assert "1 file(s) couldn't be checked" in closed['message']


def test_successful_retry_finishes_the_original_row():
    mount = Mock()
    entry = make_entry('entry')
    mount.list_repair_health.side_effect = lambda **_: [entry.copy()]
    mount.get_entry_health.side_effect = lambda name, **_: entry.copy()
    scanner = repair_engine.RollingRepairScan()
    args = ({'nzb': (mount, None)}, lambda: True)
    mount.recheck_entry_health.return_value = 404
    assert not scanner.run(*args, window_start=0)
    [first], _, _ = history()

    def recheck(*_args, **_kwargs):
        entry['last_checked_at'] = 'fresh'
        return 202

    mount.recheck_entry_health.side_effect = recheck
    assert scanner.run(*args, window_start=0)
    [finished], total, status = history()
    assert total == 1 and not status['running']
    assert finished['id'] == first['id'] and finished['status'] == 'finished'
    assert (finished['checked'], finished['remaining']) == (1, 0)


@pytest.mark.parametrize('window_ended', [True, False])
def test_idle_retry_row_closes_without_another_scan_pass(window_ended, monkeypatch):
    pending = []
    threading = repair_engine._threading

    def capture_thread(*, target, **_):
        return SimpleNamespace(start=lambda: pending.append(target))

    monkeypatch.setattr(
        repair_engine, '_threading', SimpleNamespace(Thread=capture_thread, Event=threading.Event),
    )
    now = 100
    monkeypatch.setattr(repair_engine, 'time', SimpleNamespace(time=lambda: now))
    scanner = repair_engine.RollingRepairScan()
    scanner.window_end = 200
    mount = Mock()
    mount.list_repair_health.return_value = [make_entry('entry')]
    mount.recheck_entry_health.return_value = 404
    open_now = True

    assert not scanner.run({'nzb': (mount, None)}, lambda: open_now, window_start=0)
    assert history()[2]['running']
    if window_ended:
        now = 200
    else:
        open_now = False
    [watch] = pending
    watch()

    [closed], _, status = history()
    assert not status['running']
    assert closed['status'] == ('window_closed' if window_ended else 'stopped')
    assert closed['ended_at'] is not None and closed['remaining'] == 1


def test_startup_closes_interrupted_runs_and_prunes_history():
    for _ in range(199):
        run_id = repair_scan.start_repair_scan_run(1, 1)
        repair_scan.finish_repair_scan_run(run_id, 'finished', '')
    interrupted_id = repair_scan.start_repair_scan_run(3, 2)
    repair_scan.record_repair_scan_result(interrupted_id, 'torrent', True)
    repair_scan.create_repair_scan_table()

    [interrupted, finished], total, status = history(limit=2)
    assert total == 200 and not status['running']
    assert interrupted['id'] == interrupted_id and interrupted['status'] == 'stopped'
    assert interrupted['ended_at'] is not None and 'restart' in interrupted['message']
    assert (interrupted['checked'], interrupted['broken'], interrupted['remaining']) == (1, 1, 1)
    assert finished['status'] == 'finished'
    latest_id = repair_scan.start_repair_scan_run(4, 3)
    runs, total, status = history(limit=201)
    assert total == len(runs) == 200 and status['running']
    assert [run['id'] for run in runs] == list(range(latest_id, latest_id - 200, -1))
    [oldest], _, _ = history(limit=1, offset=199)
    assert oldest['id'] == latest_id - 199


def test_history_route_contract(monkeypatch):
    from flask import Flask
    from routes.debrid_manager_routes import debrid_manager_bp

    zone = ZoneInfo('America/New_York')
    monkeypatch.setattr('metadata.metadata._get_local_timezone', lambda: zone)
    settings = {'window_start': '00:00', 'window_end': '06:00'}
    monkeypatch.setattr('utilities.settings.get_setting', lambda _, key, default: settings.get(key, default))

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 11, 1, 7, tzinfo=tz)

    monkeypatch.setattr(repair_window, 'datetime', FixedDateTime)
    older_id = repair_scan.start_repair_scan_run(3, 1)
    repair_scan.finish_repair_scan_run(older_id, 'finished', '')
    repair_scan.start_repair_scan_run(4, 3)
    repair_scan.record_repair_scan_check('nzb', 'first', checked_at=42)

    app = Flask(__name__)
    app.register_blueprint(debrid_manager_bp, url_prefix='/debrid_manager')
    client = app.test_client()
    response = client.get('/debrid_manager/api/repair/scan/runs?limit=1&offset=1')
    assert response.status_code == 200
    data = response.get_json()
    assert data['success'] and data['total'] == 2
    assert data['status'] == {
        'configured': True, 'window_start': '00:00', 'window_end': '06:00',
        'window_open': False, 'control': None,
        'timezone': 'America/New_York', 'running': True,
        'next_window_at': datetime(2026, 11, 2, tzinfo=zone).timestamp(),
        'target_window_start': datetime(2026, 11, 2, tzinfo=zone).timestamp(),
        'library_total': 4, 'checked_ever': 1, 'oldest_check_at': 42,
    }
    [run] = data['runs']
    assert run['id'] == older_id
    assert set(run) == {
        'id', 'started_at', 'ended_at', 'status', 'checked', 'broken', 'total', 'remaining',
        'by_protocol', 'message',
    }

    settings.clear()
    unconfigured = client.get('/debrid_manager/api/repair/scan/runs').get_json()['status']
    assert not unconfigured['configured']
    assert unconfigured['window_start'] == unconfigured['window_end'] == ''
    assert unconfigured['next_window_at'] is None
