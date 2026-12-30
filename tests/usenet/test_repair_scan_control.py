from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from flask import Flask
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
import pytest

import database  # noqa: F401 (preserve application import order)
from database import repair_scan
from queues.runner import usenet_tasks
from routes.debrid_manager_routes import debrid_manager_bp
from usenet import debrid_repair_engine, repair_engine, repair_window
from usenet.builtin_client import BuiltinClient


API = '/debrid_manager/api/repair/scan'


@pytest.fixture
def scan(monkeypatch, tmp_path):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    repair_scan.create_repair_scan_table()
    state = SimpleNamespace(now=datetime(2026, 11, 29, 12, tzinfo=timezone.utc))
    state.settings = {'window_start': '23:00', 'window_end': '05:00'}

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return state.now.astimezone(tz)

    monkeypatch.setattr(repair_window, 'datetime', Clock)
    monkeypatch.setattr('metadata.metadata._get_local_timezone', lambda: timezone.utc)
    monkeypatch.setattr('utilities.settings.get_setting', lambda _, key, default=None: state.settings.get(key, default))
    monkeypatch.setattr(usenet_tasks, 'time', lambda: state.now.timestamp())
    monkeypatch.setattr(repair_engine, 'wall_time', lambda: state.now.timestamp())
    monkeypatch.setattr(repair_scan, 'clock', SimpleNamespace(time=lambda: state.now.timestamp()))

    app = Flask(__name__)
    app.register_blueprint(debrid_manager_bp, url_prefix='/debrid_manager')
    client = app.test_client()
    state.history = lambda query='': client.get(f'{API}/runs{query}').get_json()
    state.post_control = lambda **payload: client.post(f'{API}/control', json=payload)
    state.control = lambda action: state.post_control(
        action=action, window_start=state.history()['status']['target_window_start'],
    )
    state.control_file = tmp_path / 'repair_scan_control.json'

    state.runner = usenet_tasks.UsenetTasks()
    state.runner.scheduler = SimpleNamespace(running=True)
    state.runner._stopping = False
    state.runner.enabled_tasks = {'task_rolling_repair_scan'}
    state.runner.paused_jobs_by_queue = set()
    monkeypatch.setattr(usenet_tasks, 'Thread', lambda *, target, **_: SimpleNamespace(start=target))
    monkeypatch.setattr(
        repair_engine, '_threading',
        SimpleNamespace(Thread=lambda **_: SimpleNamespace(start=lambda: None),
                        Event=repair_engine._threading.Event),
    )

    entries = {
        name: {'entry_name': name, 'protocol': 'torrent', 'status': 'healthy', 'last_checked_at': 'old'}
        for name in ('first', 'second')
    }
    state.mount = Mock(spec=BuiltinClient)
    state.mount.CAPABILITIES = BuiltinClient.CAPABILITIES
    state.mount.list_repair_health.side_effect = lambda **_: [entry.copy() for entry in entries.values()]
    state.mount.get_entry_health.side_effect = lambda name, **_: entries[name].copy()

    def recheck(name, **_):
        entries[name]['last_checked_at'] += ' fresh'
        return 202

    state.recheck = recheck
    state.mount.recheck_entry_health.side_effect = recheck
    monkeypatch.setattr(repair_engine, '_client', lambda: state.mount)
    monkeypatch.setattr(debrid_repair_engine, '_client', lambda: state.mount)
    state.debrid_cycle = Mock(return_value={})
    monkeypatch.setattr(debrid_repair_engine, 'run_repair', state.debrid_cycle)
    return state


def test_pause_finishes_in_flight_check_and_resumes_same_row(scan):
    scan.now = scan.now.replace(hour=23, minute=15)

    def pause_during_first_check(name, **kwargs):
        response = scan.control('pause').get_json()
        assert response['success'] and response['status']['window_open']
        assert not response['status']['running']
        return scan.recheck(name, **kwargs)

    scan.mount.recheck_entry_health.side_effect = pause_during_first_check
    scan.runner.task_rolling_repair_scan()
    [paused] = scan.history()['runs']
    assert paused['status'] == 'paused' and paused['ended_at'] is None
    assert paused['message'] == 'Paused by you at 23:15'
    assert (paused['checked'], paused['remaining']) == (1, 1)
    scan.runner.task_rolling_repair_scan()
    scan.mount.recheck_entry_health.assert_called_once_with('first', timeout=30)
    scan.debrid_cycle.assert_called_once()

    assert scan.control('resume').get_json()['status']['running']
    [running] = scan.history()['runs']
    assert running['id'] == paused['id'] and running['status'] == 'running'
    scan.mount.recheck_entry_health.side_effect = scan.recheck
    scan.runner.task_rolling_repair_scan()
    [finished] = scan.history()['runs']
    assert finished['id'] == paused['id'] and finished['status'] == 'finished'
    assert (finished['checked'], finished['remaining']) == (2, 0)
    assert [call.args[0] for call in scan.mount.recheck_entry_health.call_args_list] == ['first', 'second']


def test_skip_upcoming_window_expires_and_next_window_runs(scan):
    opening = scan.now.replace(hour=23)
    closing = datetime(2026, 11, 30, 5, tzinfo=timezone.utc)
    response = scan.control('skip').get_json()
    assert response['status']['control'] == {'action': 'skipped', 'window_start': opening.timestamp()}
    [skipped] = scan.history()['runs']
    assert (skipped['status'], skipped['checked']) == ('skipped', 0)
    assert (skipped['started_at'], skipped['ended_at']) == (opening.timestamp(), closing.timestamp())

    scan.now = opening
    scan.runner.task_rolling_repair_scan()
    scan.mount.recheck_entry_health.assert_not_called()
    scan.debrid_cycle.assert_not_called()
    assert scan.history()['status']['window_open']
    assert scan.control('unskip').status_code == 400

    scan.now = closing.replace(hour=23)
    scan.runner.task_rolling_repair_scan()
    history = scan.history()
    assert not scan.control_file.exists() and history['status']['control'] is None
    assert [row['status'] for row in history['runs']] == ['finished', 'skipped']
    assert scan.mount.recheck_entry_health.call_count == 2
    scan.debrid_cycle.assert_called_once()


def test_pause_survives_restart_and_preserves_progress(scan):
    scan.now = scan.now.replace(hour=23)

    def recheck(name, **kwargs):
        assert scan.control('pause').status_code == 200
        return scan.recheck(name, **kwargs)

    scan.mount.recheck_entry_health.side_effect = recheck
    scan.runner.task_rolling_repair_scan()
    [paused] = scan.history()['runs']
    repair_scan.create_repair_scan_table()
    del scan.runner._rolling_repair_scan
    assert json.loads(scan.control_file.read_text()) == {
        'window_start': scan.now.timestamp(), 'action': 'paused', 'at': scan.now.timestamp(),
    }
    scan.runner.task_rolling_repair_scan()
    assert scan.mount.recheck_entry_health.call_count == 1
    assert scan.history()['runs'] == [paused]
    assert scan.control('resume').get_json()['status']['control'] is None
    scan.mount.recheck_entry_health.side_effect = scan.recheck
    scan.runner.task_rolling_repair_scan()
    [finished] = scan.history()['runs']
    assert (finished['id'], finished['status'], finished['checked']) == (paused['id'], 'finished', 2)


def test_paused_idle_window_closes_and_unblocks_later_windows(scan):
    scan.now = scan.now.replace(hour=23)
    assert scan.control('pause').status_code == 200
    scan.now = datetime(2026, 11, 30, 5, tzinfo=timezone.utc)
    scan.runner.task_rolling_repair_scan()
    assert not scan.control_file.exists()
    [closed] = scan.history()['runs']
    assert closed['status'] == 'window_closed' and closed['ended_at'] is not None
    assert 'while the scan was paused' in closed['message']
    assert scan.history()['status']['control'] is None


def test_resuming_idle_pause_reuses_history_row(scan):
    scan.now = scan.now.replace(hour=23)
    assert scan.control('pause').status_code == 200
    [paused] = scan.history()['runs']
    scan.runner.task_rolling_repair_scan()
    scan.debrid_cycle.assert_not_called()
    assert scan.control('resume').status_code == 200
    scan.runner.task_rolling_repair_scan()
    [finished] = scan.history()['runs']
    assert finished['id'] == paused['id']
    assert (finished['status'], finished['checked'], finished['total']) == ('finished', 2, 2)


def test_skip_during_run_keeps_original_row_and_in_flight_result(scan):
    scan.now = scan.now.replace(hour=23)

    def skip(name, **kwargs):
        [running] = scan.history()['runs']
        assert scan.control('skip').status_code == 200
        [skipped] = scan.history()['runs']
        assert skipped['id'] == running['id'] and skipped['ended_at'] == scan.now.timestamp()
        return scan.recheck(name, **kwargs)

    scan.mount.recheck_entry_health.side_effect = skip
    scan.runner.task_rolling_repair_scan()
    [skipped] = scan.history()['runs']
    assert (skipped['status'], skipped['checked'], skipped['remaining']) == ('skipped', 1, 1)
    scan.mount.recheck_entry_health.assert_called_once()


def test_api_validation_and_undo_skip(scan):
    for action, message in (
        (None, 'Choose'),
        ('invalid', 'Choose'),
        (['skip'], 'Choose'),
        ('pause', 'only pause'),
        ('resume', 'only resume'),
        ('unskip', 'only undo'),
    ):
        response = scan.control(action)
        assert response.status_code == 400 and message in response.get_json()['error']
    status = scan.control('skip').get_json()['status']
    assert status == scan.history()['status']
    assert scan.control('skip').status_code == 400
    assert scan.control('unskip').get_json()['status']['control'] is None
    assert scan.history()['runs'] == []

    scan.now = scan.now.replace(hour=23)
    assert scan.control('resume').status_code == 400
    assert scan.control('pause').status_code == 200
    assert scan.control('pause').status_code == 400
    assert scan.control('unskip').status_code == 400
    assert scan.control('skip').status_code == 200
    assert scan.control('resume').status_code == 400
    assert scan.post_control(action='skip').status_code == 400
    target = scan.history()['status']['target_window_start']
    scan.settings.clear()
    response = scan.post_control(action='skip', window_start=target)
    assert response.status_code == 409


def test_stale_control_does_not_skip_the_next_window(scan):
    scan.now = datetime(2026, 11, 30, 4, 59, tzinfo=timezone.utc)
    target = scan.history()['status']['target_window_start']
    scan.now = scan.now.replace(hour=5, minute=0)
    response = scan.post_control(action='skip', window_start=target)
    assert response.status_code == 409
    assert response.get_json()['error'] == 'The window changed; refresh and try again.'
    history = scan.history()
    assert history['status']['target_window_start'] != target
    assert not history['runs'] and not scan.control_file.exists()


def test_settings_history_excludes_future_skipped_rows(scan):
    repair_scan.start_repair_scan_run(2, 2)
    assert scan.control('skip').status_code == 200
    normal = scan.history('?limit=1')
    summary = scan.history('?limit=1&started_only=1')
    assert normal['runs'][0]['status'] == 'skipped'
    assert normal['total'] == 2
    assert summary['runs'][0]['status'] == 'running' and summary['total'] == 1
    assert summary['status']['control']['action'] == 'skipped'

    scan.now = scan.now.replace(hour=23)
    assert scan.history('?limit=1&started_only=1')['runs'][0]['status'] == 'skipped'


@pytest.mark.parametrize('cli_mount,builtin,debrid', [
    (False, True, True), (True, False, True), (False, False, True), (True, False, False),
])
def test_repair_manager_shows_repairs_for_any_mount(monkeypatch, cli_mount, builtin, debrid):
    from routes import debrid_manager_routes as routes

    monkeypatch.setattr('usenet.climount_client.get_climount_client',
                        lambda: SimpleNamespace(is_enabled=lambda: cli_mount))
    monkeypatch.setattr('utilities.mount_debrid.engine_holds_debrid', lambda _: builtin)
    monkeypatch.setattr('utilities.settings.get_setting', lambda *_, default=None: default)
    monkeypatch.setattr('utilities.silo_functions.silo_kind', lambda: None)
    monkeypatch.setattr('utilities.direct_mount.is_direct_mount_jellyfin', lambda: False)
    monkeypatch.setattr('routes.debrid_manager.torrent_audits._get_bad_folder_path', lambda: None)
    monkeypatch.setattr(routes, 'get_provider_display_name', lambda: 'Real-Debrid')
    monkeypatch.setattr(routes, 'get_debrid_providers',
                        lambda: [SimpleNamespace(PROVIDER_NAME='Real-Debrid')] if debrid else [])

    app = Flask(__name__)
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base.html': '{% block head %}{% endblock %}{% block content %}{% endblock %}'}),
        FileSystemLoader(Path(__file__).resolve().parents[2] / 'templates'),
    ])
    app.add_url_rule('/automation', 'program_operation.automation', lambda: '')
    with app.test_request_context():
        html = routes.render_debrid_manager()

    repairs = cli_mount or builtin
    # One Repairs tab for usenet and debrid, with one nightly-scan section.
    assert ('data-tab="repairs"' in html) == repairs
    assert html.count('data-rs-root="all"') == (1 if repairs else 0)
    assert ('id="rp-activity-container"' in html) == repairs
    assert ('id="af-widget"' in html) == cli_mount  # cli_mount's active streams
    assert ('id="rp-delete-ghosts-btn"' in html) == (repairs and debrid)
    # The debrid account tabs need a debrid provider.
    assert ('data-tab="active"' in html) == debrid
    for old in ('data-tab="usenet"', 'data-tab="debrid-repair"', 'id="dr-content"', 'id="usenet-content"'):
        assert old not in html


def test_damaged_control_file_is_ignored(tmp_path, monkeypatch):
    from database import repair_scan
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    for content in ('{not json', '[]', '{"action": "paused"}', '{"action": "nope", "window_start": 1}'):
        (tmp_path / 'repair_scan_control.json').write_text(content)
        assert repair_scan.read_repair_scan_control() is None
        assert not repair_scan.repair_scan_blocked(1)
        assert not (tmp_path / 'repair_scan_control.json').exists()


def test_pause_during_last_check_still_records_finished(scan):
    scan.now = scan.now.replace(hour=23, minute=15)
    calls = []

    def pause_on_last(name, **kwargs):
        calls.append(name)
        if name == 'second':
            assert scan.control('pause').status_code == 200
        return scan.recheck(name, **kwargs)

    scan.mount.recheck_entry_health.side_effect = pause_on_last
    scan.runner.task_rolling_repair_scan()
    [run] = scan.history()['runs']
    assert calls == ['first', 'second']
    assert (run['status'], run['checked'], run['remaining']) == ('finished', 2, 0)


def test_pause_after_a_stopped_run_shows_in_history_and_resume_continues(scan):
    scan.now = scan.now.replace(hour=23, minute=15)
    first_only = []

    def stop_after_first(name, **kwargs):
        first_only.append(name)
        return scan.recheck(name, **kwargs)

    scan.mount.recheck_entry_health.side_effect = stop_after_first
    # A run that a restart marked stopped in this window.
    run_id = repair_scan.start_repair_scan_run(2, 2, scan.now.replace(hour=23, minute=0).timestamp())
    repair_scan.create_repair_scan_table()  # startup: running -> stopped
    assert scan.history()['runs'][0]['status'] == 'stopped'

    assert scan.control('pause').status_code == 200
    runs = scan.history()['runs']
    assert [r['status'] for r in runs] == ['paused', 'stopped']
    assert runs[1]['id'] == run_id

    assert scan.control('resume').status_code == 200
    scan.runner.task_rolling_repair_scan()
    runs = scan.history()['runs']
    assert [r['status'] for r in runs] == ['finished', 'stopped']
    assert runs[0]['checked'] == 2
