from datetime import datetime
from unittest.mock import Mock

import pytest

import database  # noqa: F401 (preserve application import order)
from database import repair_scan
from queues.runner import task_registry
from queues.runner.usenet_tasks import UsenetTasks
from usenet import debrid_repair_engine, repair_engine, repair_window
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


def test_order_and_pruning_survive_new_scanner(scan_db, monkeypatch):
    times = iter([100, 200, 300, 400, 500, 600, 700, 800])
    monkeypatch.setattr(repair_scan, 'time', lambda: next(times))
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

    def record(protocol, name):
        record_check(protocol, name)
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
    repair_engine.RollingRepairScan().run(sources, lambda: len(completed) < 2)
    assert checks == completed == [('nzb', 'new'), ('nzb', 'oldest')]
    conn = repair_scan.get_db_connection()
    try:
        assert conn.execute("SELECT 1 FROM repair_scan_checks WHERE entry_name = 'removed'").fetchone() is None
    finally:
        conn.close()

    repair_engine.RollingRepairScan().run(sources, lambda: len(completed) < 4)
    assert checks == completed == [('nzb', 'new'), ('nzb', 'oldest'), ('torrent', 'recent'), ('torrent', 'oldest')]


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
        lambda: client.recheck_entry_health.call_count < 2,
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
    scanner.run(sources, lambda: open_now)
    mount.recheck_entry_health.assert_called_once_with('first', timeout=5)
    repair.assert_not_called()

    scanner.run(sources, lambda: mount.recheck_entry_health.call_count < 2)
    repair.assert_called_once()
    assert mount.recheck_entry_health.call_args.args[0] == 'second'


def test_failed_listing_does_not_prune(scan_db):
    repair_scan.record_repair_scan_check('nzb', 'present')
    mount = Mock()
    mount.list_repair_health.return_value = None
    repair_engine.RollingRepairScan().run({'nzb': (mount, Mock())}, lambda: True)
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
        values = {'repair_window_start': '00:00', 'repair_window_end': '23:59'} if configured else {}
        return values.get(key, default)

    monkeypatch.setattr('utilities.settings.get_setting', settings)
    monkeypatch.setattr('queues.runner.usenet_tasks.next_repair_window_opening', lambda **_: None)
    monkeypatch.setattr('queues.runner.usenet_tasks.is_within_repair_window',
                        lambda: repair_window.is_within_repair_window(datetime(2026, 11, 28, 12)))
    runner = UsenetTasks()
    runner.scheduler = Mock()
    runner._stopping = False
    runner.paused_jobs_by_queue = set()
    runner.enabled_tasks = {'task_rolling_repair_scan', 'task_repair_broken_nzbs'}
    legacy = Mock()
    monkeypatch.setattr(repair_engine, 'trigger_health_scan', legacy)
    monkeypatch.setattr(repair_engine, 'run_repair', Mock(return_value=dict.fromkeys(
        ('broken_found', 'matched', 'replaced', 'not_found', 'errors'), 0,
    )))
    client = Mock(spec=BuiltinClient)
    client.CAPABILITIES = BuiltinClient.CAPABILITIES
    monkeypatch.setattr(repair_engine, '_client', lambda: client)
    monkeypatch.setattr(debrid_repair_engine, '_client', Mock(side_effect=AssertionError('disabled protocol')))
    scanner = Mock()
    monkeypatch.setattr(repair_engine, 'RollingRepairScan', lambda: scanner)

    runner.task_repair_broken_nzbs()
    runner.task_rolling_repair_scan()

    assert legacy.called is not configured
    assert scanner.run.called is configured
    if configured:
        sources, window_open = scanner.run.call_args.args
        assert sources == {'nzb': (client, repair_engine.repair_rolling_broken_entry)}
        assert window_open()
        runner._stopping = True
        assert not window_open()
    assert task_registry.spec_for('task_repair_broken_nzbs').interval == 30 * task_registry.DAY
    assert task_registry.spec_for('task_rolling_repair_scan').default_enabled(settings)


def test_rolling_nzb_repair_uses_exact_broken_file_identity(monkeypatch):
    broken = entry('pack', status='broken', checked='fresh')
    broken['broken_files'] = [
        {'file_name': 'episode.mkv', 'info_hash': 'job-id', 'cli_debrid_id': 42,
         'reason': 'usenet_segment_missing'},
    ]
    inner = Mock(return_value={})
    monkeypatch.setattr(repair_engine, '_run_repair_inner', inner)
    window_open = lambda: True
    assert repair_engine.repair_rolling_broken_entry(broken, window_open)
    inner.assert_called_once_with(
        broken_entries=[{**broken, 'file_name': 'episode.mkv', 'info_hash': 'job-id',
                         'cli_debrid_id': 42, 'failure_reason': 'usenet_segment_missing',
                         'hash_is_authoritative': True}],
        can_repair=window_open,
    )


def test_rolling_debrid_reinsertion_does_not_launch_another_probe(monkeypatch):
    reinsert = Mock(return_value={'outcome': 'reinserted'})
    monkeypatch.setattr(debrid_repair_engine, 'reinsert_entry', reinsert)
    broken = entry('bad', protocol='torrent', status='broken')
    broken.update(failure_reason='missing_provider_link', info_hash='torrent-id')
    assert debrid_repair_engine.repair_rolling_broken_entry(broken, lambda: True)
    reinsert.assert_called_once_with('bad', 'torrent-id', recheck=False)
