from threading import Event, Thread
from time import time
from unittest.mock import Mock

import pytest

import database  # noqa: F401 (preserve application import order)
from database import repair_scan
from queues.runner import task_registry
from queues.runner.usenet_tasks import UsenetTasks
from usenet import debrid_repair_engine, repair_engine
from usenet.builtin_client import BuiltinClient
from usenet.climount_client import CliMountClient


@pytest.fixture
def scan_db(monkeypatch, tmp_path):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    repair_scan.create_repair_scan_table()
    repair_scan.create_repair_scan_table()
    return tmp_path


def entry(name, protocol='nzb', status='healthy', checked='old'):
    return {'entry_name': name, 'protocol': protocol, 'status': status, 'last_checked_at': checked}


def test_cli_mount_entries_without_protocol_use_history_or_first_source_once(scan_db):
    entries = {
        row['entry_name']: row
        for row in (
            entry('new', protocol=''),
            entry('known-torrent', protocol=''),
            entry('already-checked', protocol=''),
            entry('typed', protocol='torrent'),
        )
    }
    window_start = time() - 60
    repair_scan.record_repair_scan_check('torrent', 'known-torrent', checked_at=window_start - 1)
    repair_scan.record_repair_scan_check('torrent', 'already-checked', checked_at=window_start + 1)
    mount = Mock(spec=CliMountClient)
    mount.list_repair_health.side_effect = lambda **_: [row.copy() for row in entries.values()]

    def recheck(name, **_):
        entries[name]['last_checked_at'] = 'fresh'
        return 202

    mount.recheck_entry_health.side_effect = recheck
    sources = {'nzb': (mount, None), 'torrent': (mount, None)}
    scanner = repair_engine.RollingRepairScan()
    assert scanner.run(sources, lambda: True, window_start=window_start)
    assert scanner.run(sources, lambda: True, window_start=window_start)
    assert sorted(call.args[0] for call in mount.recheck_entry_health.call_args_list) == [
        'known-torrent', 'new', 'typed',
    ]
    [run], _, status = repair_scan.get_repair_scan_history(20, 0)
    assert status['library_total'] == run['total'] == 4
    assert run['by_protocol'] == {
        'nzb': {'checked': 1, 'broken': 0}, 'torrent': {'checked': 2, 'broken': 0},
    }


def test_order_and_pruning_survive_new_scanner(scan_db, monkeypatch):
    times = iter([100, 200, 300, 400, 500, 600, 700, 800])
    monkeypatch.setattr(repair_scan, 'time', lambda: next(times))
    monkeypatch.setattr(repair_engine, 'wall_time', lambda: next(times))
    repair_scan.record_repair_scan_check('nzb', 'oldest')
    repair_scan.record_repair_scan_check('torrent', 'recent')
    repair_scan.record_repair_scan_check('nzb', 'removed')
    repair_scan.record_repair_scan_check('torrent', 'oldest')
    entries = {
        ('nzb', 'oldest'): entry('oldest'),
        ('nzb', 'new'): entry('new'),
        ('torrent', 'recent'): entry('recent', 'torrent'),
        ('torrent', 'oldest'): entry('oldest', 'torrent'),
    }
    checks = []
    completed = []
    record_check = repair_scan.record_repair_scan_check

    def record(protocol, name, *, checked_at):
        record_check(protocol, name, checked_at=checked_at)
        completed.append((protocol, name))

    def recheck(protocol, name, **kwargs):
        checks.append((protocol, name))
        entries[protocol, name]['last_checked_at'] += ' new'
        return 200

    def client(protocol):
        mount = Mock()
        mount.list_repair_health.side_effect = lambda **kwargs: [
            e.copy() for (kind, _), e in entries.items() if kind == protocol
        ]
        mount.recheck_entry_health.side_effect = lambda name, **kwargs: recheck(protocol, name, **kwargs)
        return mount

    monkeypatch.setattr(repair_scan, 'record_repair_scan_check', record)
    sources = {kind: (client(kind), Mock()) for kind in ('nzb', 'torrent')}
    repair_engine.RollingRepairScan().run(sources, lambda: len(completed) < 2, window_start=450)
    assert checks == completed == [('nzb', 'new'), ('nzb', 'oldest')]
    conn = repair_scan.get_db_connection()
    try:
        assert conn.execute("SELECT 1 FROM repair_scan_checks WHERE entry_name = 'removed'").fetchone() is None
    finally:
        conn.close()

    repair_engine.RollingRepairScan().run(sources, lambda: len(completed) < 4, window_start=650)
    assert checks == completed == [('nzb', 'new'), ('nzb', 'oldest'), ('torrent', 'recent'), ('torrent', 'oldest')]


def test_scan_checks_each_entry_once_per_window_after_restart(scan_db, monkeypatch):
    checks = []
    entries = {'first': entry('first'), 'second': entry('second')}
    checked_at = iter([101, 102, 201, 202])
    monkeypatch.setattr(repair_engine, 'wall_time', lambda: next(checked_at))

    def recheck(name, **kwargs):
        checks.append(name)
        entries[name]['last_checked_at'] = str(len(checks))
        return 200

    mount = Mock()
    mount.list_repair_health.side_effect = lambda **_: [item.copy() for item in entries.values()]
    mount.recheck_entry_health.side_effect = recheck
    sources = {'nzb': (mount, Mock())}

    assert repair_engine.RollingRepairScan().run(sources, lambda: True, window_start=100)
    assert checks == ['first', 'second']
    assert repair_engine.RollingRepairScan().run(sources, lambda: True, window_start=100)
    assert checks == ['first', 'second']
    assert repair_engine.RollingRepairScan().run(sources, lambda: True, window_start=200)
    assert checks == ['first', 'second', 'first', 'second']


def test_async_recheck_waits_through_stale_and_active_states(scan_db, monkeypatch):
    first, second = entry('first'), entry('second', 'torrent')
    client = Mock()
    client.list_repair_health.side_effect = [
        [first, second],
        [first, second],  # cli_mount may still list the previous terminal status after POST
        [entry('first', '', 'repairing'), second],
        [entry('first', status='broken', checked='fresh'), second],
    ]
    repair = Mock(return_value=True)
    delay = Mock()
    monkeypatch.setattr(repair_engine.time, 'sleep', delay)
    client.recheck_entry_health.return_value = 200
    events = Mock()
    events.attach_mock(client.recheck_entry_health, 'recheck')
    events.attach_mock(repair, 'repair')

    repair_engine.RollingRepairScan().run(
        {'nzb': (client, repair), 'torrent': (client, Mock())},
        lambda: client.recheck_entry_health.call_count < 2, window_start=0,
    )

    assert [call[0] for call in events.mock_calls] == ['recheck', 'repair', 'recheck']
    assert [call.args[0] for call in client.recheck_entry_health.call_args_list] == ['first', 'second']
    assert repair.call_args.args[0]['last_checked_at'] == 'fresh'
    assert delay.call_count == 2


def test_in_flight_result_is_repaired_after_next_opening(scan_db, monkeypatch):
    mount = Mock()
    mount.list_repair_health.side_effect = [
        [entry('first'), entry('second')],
        [entry('first', status='checking'), entry('second')],
        [entry('first', status='broken', checked='fresh'), entry('second')],
    ]
    mount.recheck_entry_health.return_value = 202
    repair = Mock(return_value=True)
    scanner = repair_engine.RollingRepairScan()
    open_now = True

    def sleep(_):
        nonlocal open_now
        open_now = False

    monkeypatch.setattr(repair_engine.time, 'sleep', sleep)
    sources = {'nzb': (mount, repair)}
    scanner.run(sources, lambda: open_now, window_start=0)
    mount.recheck_entry_health.assert_called_once_with('first', timeout=30)
    repair.assert_not_called()

    scanner.run(sources, lambda: mount.recheck_entry_health.call_count < 2, window_start=0)
    repair.assert_called_once()
    assert mount.recheck_entry_health.call_args.args[0] == 'second'


def test_failed_listing_does_not_prune(scan_db):
    repair_scan.record_repair_scan_check('nzb', 'present')
    mount = Mock()
    mount.list_repair_health.return_value = None
    repair_engine.RollingRepairScan().run({'nzb': (mount, Mock())}, lambda: True, window_start=0)
    assert 'present' in repair_scan.load_repair_scan_checks('nzb', {'present'})


def test_builtin_inventory_includes_unchecked_jobs_and_completed_results(monkeypatch):
    mount = BuiltinClient()
    call = Mock(return_value=(200, [
        {'id': 'one', 'name': 'new', 'status': 'ready'},
        {'id': 'two', 'name': 'bad', 'status': 'ready', 'protocol': 'debrid',
         'health': {'status': 'broken', 'checked_at': 'now',
                    'broken_files': [{'file_name': 'video.mkv', 'reason': 'missing_provider_link'}]}},
        {'id': 'three', 'name': 'adding', 'status': 'importing'},
    ]))
    monkeypatch.setattr(mount, '_call', call)
    new, bad = mount.list_repair_health(status='all', timeout=5)
    call.assert_called_once_with('GET', '/jobs', timeout=5)
    assert (new['entry_name'], new['status'], new['last_checked_at']) == ('new', 'unknown', None)
    assert (bad['protocol'], bad['last_checked_at'], bad['broken_files'][0]['file_name']) == ('torrent', 'now', 'video.mkv')


def test_external_inventory_keeps_unfiltered_health_request(monkeypatch):
    mount = CliMountClient()
    call = Mock(return_value=(200, [entry('new', status='unknown', checked=None)]))
    monkeypatch.setattr(mount, '_call', call)
    assert mount.list_repair_health(status='all', timeout=5) == call.return_value[1]
    call.assert_called_once_with('get', '/api/repair/health', params=None, timeout=5)


@pytest.mark.parametrize('configured', [False, True])
def test_scheduler_selects_legacy_or_rolling_scan(configured, monkeypatch):
    def settings(section, key, default=None):
        values = {'window_start': '00:00', 'window_end': '23:59'} if configured else {}
        return values.get(key, default)

    monkeypatch.setattr('utilities.settings.get_setting', settings)
    monkeypatch.setattr('queues.runner.usenet_tasks.next_repair_window_opening', lambda **_: None)
    now = time()
    bounds = (now - 60, now + 60) if configured else None
    monkeypatch.setattr('queues.runner.usenet_tasks.current_repair_window_bounds', lambda: bounds)
    monkeypatch.setattr('queues.runner.usenet_tasks.is_within_repair_window', lambda: True)
    runner = UsenetTasks()
    runner.scheduler = Mock()
    runner._stopping = False
    runner.paused_jobs_by_queue = set()
    # Legacy scan toggles are off: the rolling scan is its own switch.
    runner.enabled_tasks = {'task_rolling_repair_scan'}
    legacy = Mock()
    monkeypatch.setattr(repair_engine, 'trigger_health_scan', legacy)
    monkeypatch.setattr(repair_engine, 'run_repair', Mock(return_value=dict.fromkeys(
        ('broken_found', 'matched', 'replaced', 'not_found', 'errors'), 0,
    )))
    client = Mock(spec=BuiltinClient)
    client.CAPABILITIES = BuiltinClient.CAPABILITIES
    monkeypatch.setattr(repair_engine, '_client', lambda: client)
    monkeypatch.setattr(debrid_repair_engine, '_client', lambda: client)
    debrid_cycle = Mock(return_value={})
    monkeypatch.setattr(debrid_repair_engine, 'run_repair', debrid_cycle)
    scanner = Mock()
    monkeypatch.setattr(repair_engine, 'RollingRepairScan', lambda: scanner)

    runner.task_repair_broken_nzbs()
    runner._run_rolling_repair_scan(runner.scheduler)

    assert legacy.called is not configured
    assert scanner.run.called is configured
    if configured:
        sources, window_open = scanner.run.call_args.args
        assert set(sources) == {'nzb', 'torrent'}
        assert sources['nzb'] == (client, None)  # NZBs: the broken-list watcher repairs them
        assert sources['torrent'][0] is client and callable(sources['torrent'][1])
        assert scanner.run.call_args.kwargs['window_start'] == bounds[0]
        assert callable(scanner.run.call_args.kwargs['between_checks'])
        debrid_cycle.assert_called_once_with(triggered_by='scheduled')  # once, at window open
        runner._run_rolling_repair_scan(runner.scheduler)
        scanner.run.assert_called_once()
        assert window_open()
        runner._stopping = True
        assert not window_open()
    assert task_registry.spec_for('task_repair_broken_nzbs').interval == 30 * task_registry.DAY
    assert task_registry.spec_for('task_rolling_repair_scan').default_enabled(settings)


def test_dispatch_returns_while_scan_runs_and_shutdown_stops_it(monkeypatch):
    now = time()
    monkeypatch.setattr('queues.runner.usenet_tasks.current_repair_window_bounds',
                        lambda: (now - 60, now + 60))
    monkeypatch.setattr('queues.runner.usenet_tasks.repair_window_configured', lambda: True)
    monkeypatch.setattr('queues.runner.usenet_tasks.is_within_repair_window', lambda: True)

    runner = UsenetTasks()
    runner.scheduler = Mock()
    runner._stopping = False
    runner.paused_jobs_by_queue = set()
    runner.enabled_tasks = {'task_rolling_repair_scan', 'task_repair_broken_nzbs'}
    client = Mock(spec=BuiltinClient)
    client.CAPABILITIES = BuiltinClient.CAPABILITIES
    monkeypatch.setattr(repair_engine, '_client', lambda: client)
    started, stop, finished = Event(), Event(), Event()
    window_checks = []

    def scan(sources, window_open, *, window_start, between_checks=None):
        window_checks.append(window_open())
        started.set()
        stop.wait(timeout=5)
        window_checks.append(window_open())
        finished.set()
        return False

    scanner = Mock()
    scanner.run.side_effect = scan
    monkeypatch.setattr(repair_engine, 'RollingRepairScan', lambda: scanner)

    # Join only the scheduler caller. The scan keeps running on its own thread.
    dispatcher = Thread(target=runner.task_rolling_repair_scan, daemon=True)
    dispatcher.start()
    try:
        assert started.wait(timeout=2)
        dispatcher.join(timeout=2)
        assert not dispatcher.is_alive()
        assert not finished.is_set()
        runner.task_rolling_repair_scan()
        scanner.run.assert_called_once()
    finally:
        runner._stopping = True
        stop.set()
    assert finished.wait(timeout=2)
    assert runner._rolling_repair_scan_lock.acquire(timeout=2)
    runner._rolling_repair_scan_lock.release()
    assert window_checks == [True, False]


def test_scan_only_checks_and_notifies_on_broken(scan_db, monkeypatch):
    # The scan never repairs: a broken result is recorded and reported through
    # on_broken, and the established repair paths take it from there.
    monkeypatch.setattr(repair_engine.time, 'sleep', lambda _: None)
    state = {'checked': None}

    class Mount:
        def list_repair_health(self, timeout=60, status=''):
            if state['checked'] is None:
                return [entry('bad', protocol='torrent', status='unknown')]
            return [entry('bad', protocol='torrent', status='broken', checked='fresh')]

        def recheck_entry_health(self, name, timeout=30, job_id=''):
            state['checked'] = name
            return 200

    seen, between = [], []
    run_inner = Mock(side_effect=AssertionError('scan must not repair'))
    monkeypatch.setattr(repair_engine, '_run_repair_inner', run_inner)
    assert repair_engine.RollingRepairScan().run(
        {'torrent': (Mount(), seen.append)}, lambda: True,
        window_start=float('inf'), between_checks=lambda: between.append(1),
    )
    assert [e['entry_name'] for e in seen] == ['bad']
    assert between == [1]


def test_pack_with_authoritative_hash_is_never_deleted_as_orphan(monkeypatch):
    # A broken file in a 10-episode pack with no per-file id: the hash lookup refuses to
    # pick one of the 10 rows, so the repair finds no single item. It must not treat the
    # job as an orphan and delete the whole pack.
    deletes = []
    monkeypatch.setattr(repair_engine, '_find_db_item_by_info_hash', lambda h: None)
    monkeypatch.setattr(repair_engine, '_count_live_items_for_hash', lambda h: 10)
    monkeypatch.setattr(repair_engine, '_delete_from_provider', lambda *a, **k: deletes.append(a) or True)
    monkeypatch.setattr(repair_engine, 'log_repair_activity', lambda **k: None)
    entry = {'entry_name': 'Show.S01.1080p', 'file_name': 'Show.S01E03.mkv', 'info_hash': 'pack',
             'reason': 'media_header_invalid', 'failure_reason': 'media_header_invalid',
             'hash_is_authoritative': True, 'broken_files': []}
    summary = repair_engine._run_repair_inner(triggered_by='scheduled', broken_entries=[entry])
    assert deletes == []
    assert summary.get('not_found', 0) == 0


def test_true_orphan_is_still_deleted(monkeypatch):
    deletes = []
    monkeypatch.setattr(repair_engine, '_find_db_item_by_info_hash', lambda h: None)
    monkeypatch.setattr(repair_engine, '_count_live_items_for_hash', lambda h: 0)
    monkeypatch.setattr(repair_engine, '_delete_from_provider', lambda *a, **k: deletes.append(a) or True)
    monkeypatch.setattr(repair_engine, 'log_repair_activity', lambda **k: None)
    entry = {'entry_name': 'Gone.Movie', 'info_hash': 'gone', 'reason': 'usenet_segment_missing',
             'failure_reason': 'usenet_segment_missing', 'hash_is_authoritative': True, 'broken_files': []}
    repair_engine._run_repair_inner(triggered_by='scheduled', broken_entries=[entry])
    assert deletes == [('gone', 'Gone.Movie')]


def test_builtin_recheck_uses_job_id_and_prefers_exact_folder(monkeypatch):
    client = BuiltinClient.__new__(BuiltinClient)
    calls = []
    jobs = [{'id': 'new', 'name': 'Movie', 'path': '/x/Movie (2)'},
            {'id': 'old', 'name': 'Movie', 'path': '/x/Movie'}]
    monkeypatch.setattr(client, '_jobs', lambda status='': jobs, raising=False)
    monkeypatch.setattr(client, '_call', lambda method, path, **k: calls.append(path) or (202, None), raising=False)
    assert client.recheck_entry_health('Movie') == 200
    assert client.recheck_entry_health('ignored', job_id='abc') == 200
    assert calls == ['/jobs/old/health', '/jobs/abc/health']


def test_builtin_health_listing_keeps_broken_file_details(monkeypatch):
    # The debrid repair reads failure_reason/broken_files from list_repair_health():
    # without them a missing_provider_link torrent is replaced instead of re-inserted.
    client = BuiltinClient.__new__(BuiltinClient)
    job = {'id': 'tb-1', 'name': 'Show.S01', 'path': '/x/Show.S01', 'protocol': 'debrid', 'hash': 'abc',
           'health': {'status': 'broken', 'checked_at': 't',
                      'broken_files': [{'file_name': 'e1.mkv', 'reason': 'missing_provider_link', 'via': 'check'}]}}
    monkeypatch.setattr(client, '_call', lambda *a, **k: (200, [job]), raising=False)
    monkeypatch.setattr(client, '_hash', lambda j: j['hash'], raising=False)
    monkeypatch.setattr(client, '_protocol', lambda j: 'torrent', raising=False)
    [entry] = client.list_repair_health()
    assert entry['failure_reason'] == 'missing_provider_link'
    assert [f['file_name'] for f in entry['broken_files']] == ['e1.mkv']
    assert entry['status'] == 'broken' and entry['protocol'] == 'torrent'
