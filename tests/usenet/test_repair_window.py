from datetime import datetime, timedelta, timezone
from importlib import import_module
import logging
from threading import RLock
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

import database  # noqa: F401 (preserve application import order)
from queues.runner.scheduling import SchedulingMixin
from queues.runner.task_control import TaskControlMixin
from queues.runner.usenet_tasks import UsenetTasks
from usenet import repair_window


@pytest.fixture
def settings(monkeypatch):
    values = {('Debug', 'timezone_override'): 'America/Toronto'}

    def get_setting(section, key, default=None):
        return values.get((section, key), default)

    monkeypatch.setattr('utilities.settings.get_setting', get_setting)
    monkeypatch.setattr('metadata.metadata.get_setting', get_setting)
    return values


def set_window(settings, start, end):
    settings['Repairs', 'window_start'] = start
    settings['Repairs', 'window_end'] = end


@pytest.mark.parametrize(('start', 'end', 'hour', 'allowed'), [
    ('00:00', '06:00', 0, True),
    ('00:00', '06:00', 5, True),
    ('00:00', '06:00', 6, False),
    ('00:00', '06:00', 12, False),
    ('22:00', '06:00', 21, False),
    ('22:00', '06:00', 22, True),
    ('22:00', '06:00', 1, True),
    ('22:00', '06:00', 6, False),
    ('13:00', '13:00', 12, True),
    ('', '06:00', 12, True),
    ('00:00', '', 12, True),
])
def test_daily_window(settings, start, end, hour, allowed):
    set_window(settings, start, end)
    assert repair_window.is_within_repair_window(datetime(2026, 11, 28, hour)) is allowed


def test_uses_home_screen_timezone(settings, caplog):
    set_window(settings, '00:00', '06:00')
    assert repair_window.is_within_repair_window(datetime(2026, 11, 28, 10, tzinfo=timezone.utc))
    with caplog.at_level(logging.INFO):
        assert not repair_window.is_within_repair_window(
            datetime(2026, 11, 28, 11, tzinfo=timezone.utc), log_prefix='NZBRepair',
        )
    assert caplog.messages == ['[NZBRepair] Outside repair window 00:00–06:00 (America/Toronto) — deferring']


def test_invalid_values_fail_open_and_warn_once(settings, monkeypatch, caplog):
    monkeypatch.setattr(repair_window, '_invalid_warning_logged', False)
    for value in ('24:00', '06:60', '6:00', '06:00:00', 600, []):
        set_window(settings, value, '17:00')
        assert repair_window.is_within_repair_window()
        assert repair_window.next_repair_window_opening() is None
    assert len(caplog.messages) == 1
    assert 'Expected HH:MM' in caplog.messages[0]


@pytest.mark.parametrize(('start', 'end', 'now', 'opening'), [
    ('00:00', '06:00', datetime(2026, 11, 28, 6), datetime(2026, 11, 29, 0)),
    ('22:00', '06:00', datetime(2026, 11, 28, 12), datetime(2026, 11, 28, 22)),
    ('02:30', '04:00', datetime(2026, 3, 8, 1, 59), datetime(2026, 3, 8, 3)),
    ('02:15', '02:45', datetime(2026, 3, 8, 1, 59), datetime(2026, 3, 9, 2, 15)),
])
def test_next_opening(settings, start, end, now, opening):
    set_window(settings, start, end)
    assert repair_window.next_repair_window_opening(now) == opening.replace(tzinfo=ZoneInfo('America/Toronto'))


def test_next_opening_in_repeated_hour(settings):
    set_window(settings, '01:15', '01:30')
    tz = ZoneInfo('America/Toronto')
    now = datetime(2026, 11, 1, 1, 45, tzinfo=tz)
    opening = repair_window.next_repair_window_opening(now)
    assert opening.timestamp() == datetime(2026, 11, 1, 1, 15, tzinfo=tz, fold=1).timestamp()


@pytest.mark.parametrize(('start', 'end', 'now', 'opening', 'closing'), [
    ('22:00', '06:00', (2026, 11, 28, 2, 0), (2026, 11, 27, 22, 0), (2026, 11, 28, 6, 0)),
    ('02:30', '04:00', (2026, 3, 8, 3, 15), (2026, 3, 8, 3, 0), (2026, 3, 8, 4, 0)),
    ('01:15', '01:30', (2026, 11, 1, 1, 20), (2026, 11, 1, 1, 15), (2026, 11, 1, 1, 30)),
])
def test_active_window_bounds(settings, start, end, now, opening, closing):
    set_window(settings, start, end)
    tz = ZoneInfo('America/Toronto')
    for fold in (0, 1):
        assert repair_window.current_repair_window_bounds(datetime(*now, tzinfo=tz, fold=fold)) == (
            datetime(*opening, tzinfo=tz, fold=fold).timestamp(),
            datetime(*closing, tzinfo=tz, fold=fold).timestamp(),
        )
    assert repair_window.current_repair_window_bounds(datetime(*closing, tzinfo=tz)) is None


@pytest.mark.parametrize(('task', 'engine'), [
    ('task_repair_broken_nzbs', 'usenet.repair_engine'),
    ('task_repair_broken_debrids', 'usenet.debrid_repair_engine'),
])
def test_scheduled_job_defers_before_scan_and_manual_runs(task, engine, monkeypatch):
    class Runner(UsenetTasks, SchedulingMixin):
        queue_processing_map = {}

    runner = Runner()
    runner.scheduler_lock = RLock()
    runner.scheduler = Mock()
    runner._save_task_schedule = Mock()
    retry_at = datetime.now(timezone.utc) + timedelta(hours=1)
    monkeypatch.setattr('queues.runner.usenet_tasks.next_repair_window_opening', Mock(return_value=retry_at))
    scan = Mock()
    repair = Mock(return_value=dict.fromkeys(('broken_found', 'matched', 'reinserted', 'replaced', 'not_found', 'errors'), 0))
    engine_module = import_module(engine)
    monkeypatch.setattr(engine_module, 'trigger_health_scan', scan)
    monkeypatch.setattr(engine_module, 'run_repair', repair)
    cleanup = Mock(return_value={'deleted': 0})
    monkeypatch.setattr(import_module('usenet.debrid_repair_engine'), 'delete_ghost_health_records', cleanup)

    getattr(runner, task)()
    scan.assert_not_called()
    repair.assert_not_called()
    cleanup.assert_not_called()
    runner.scheduler.get_job.return_value.modify.assert_called_once_with(next_run_time=retry_at)
    runner._save_task_schedule.assert_called_once_with(task, retry_at.timestamp())

    target, args, kwargs = runner._get_task_target(task, manual=True)
    target(*args, **kwargs)
    scan.assert_called_once()
    repair.assert_called_once_with(triggered_by='manual')


def test_monthly_deferral_survives_task_wrapper_and_overdue_restart(monkeypatch, tmp_path):
    task = 'task_repair_broken_nzbs'

    class Runner(UsenetTasks, SchedulingMixin, TaskControlMixin):
        task_intervals = {task: 30 * 86400}
        queue_processing_map = {}
        _tracemalloc_enabled = False
        _log_per_run_cpu = False
        current_inter_task_sleep = 0
        _record_task_runtime = Mock()
        _record_task_cpu = Mock()

    runner = Runner()
    runner.scheduler_lock = RLock()
    runner._running_task_lock = RLock()
    runner._executing_task_start_times_lock = RLock()
    runner.currently_executing_tasks = set()
    runner.executing_task_start_times = {}
    runner._task_schedules = {}
    runner._task_schedule_file = tmp_path / 'task_schedule.json'
    runner.scheduler = BackgroundScheduler(timezone=timezone.utc)
    retry_at = datetime.now(timezone.utc) - timedelta(hours=1)
    monkeypatch.setattr('queues.runner.usenet_tasks.next_repair_window_opening', Mock(return_value=retry_at))
    runner.scheduler.start(paused=True)
    try:
        assert runner._schedule_task(task, runner.task_intervals[task], initial_run=True)
        job = runner.scheduler.get_job(task)
        assert job.next_run_time > datetime.now(timezone.utc) + timedelta(days=29)

        job.func(*job.args, **job.kwargs)
        assert runner.scheduler.get_job(task).next_run_time == retry_at
        assert runner._load_task_schedules()[task] == retry_at.timestamp()
    finally:
        runner.scheduler.shutdown()

    runner._task_schedules = runner._load_task_schedules()
    runner.scheduler = BackgroundScheduler(timezone=timezone.utc)
    runner.scheduler.start(paused=True)
    try:
        assert runner._schedule_task(task, runner.task_intervals[task], initial_run=True)
        assert runner.scheduler.get_job(task).next_run_time == retry_at
    finally:
        runner.scheduler.shutdown()


def test_broken_poll_retries_on_next_five_minute_tick(settings, monkeypatch, tmp_path):
    set_window(settings, '00:00', '06:00')
    settings['Usenet Provider', 'data_path'] = str(tmp_path)
    clock = Mock(return_value=300)
    monkeypatch.setattr('time.monotonic', clock)
    within = repair_window.is_within_repair_window
    local_now = datetime(2026, 11, 28, 23, 55)
    monkeypatch.setattr('queues.runner.usenet_tasks.is_within_repair_window',
                        lambda **kwargs: within(local_now, **kwargs))
    fetch = Mock(return_value=[{'name': 'Broken.Show', 'info_hash': 'abc'}])
    repair = Mock()
    engine = import_module('usenet.repair_engine')
    monkeypatch.setattr(engine, 'fetch_broken_items', fetch)
    monkeypatch.setattr(engine, 'run_repair', repair)
    runner = UsenetTasks()

    runner._nzb_broken_watch()
    fetch.assert_called_once()
    repair.assert_not_called()
    clock.return_value += 300
    local_now += timedelta(minutes=5)
    runner._nzb_broken_watch()
    assert fetch.call_count == 2
    repair.assert_called_once_with(triggered_by='auto_detected')


def test_webdav_streaming_errors_repair_immediately_outside_window(settings, monkeypatch, tmp_path):
    # Streaming errors are playback repairs: never held for the window, never persisted by name.
    set_window(settings, '22:00', '06:00')
    settings['Usenet Provider', 'data_path'] = str(tmp_path)
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    (tmp_path / 'logs').mkdir()
    log = tmp_path / 'logs' / 'climount.log'
    log.touch()
    clock = Mock(return_value=300)
    monkeypatch.setattr('time.monotonic', clock)
    within = repair_window.is_within_repair_window
    local_now = datetime(2026, 11, 28, 12, 0)
    monkeypatch.setattr('queues.runner.usenet_tasks.is_within_repair_window',
                        lambda **kwargs: within(local_now, **kwargs))
    monkeypatch.setattr(import_module('usenet.repair_engine'), 'fetch_broken_items', Mock(return_value=[]))
    runner = UsenetTasks()
    monkeypatch.setattr(runner, '_repair_webdav_entries', Mock())
    runner._nzb_broken_watch()
    log.write_text('[webdav] Error streaming file: Broken.Show/video.mkv error="NNTP ARTICLE_NOT_FOUND"\n')
    clock.return_value += 30
    runner._nzb_broken_watch()
    runner._repair_webdav_entries.assert_called_once_with({'Broken.Show': True})
    assert not (tmp_path / 'webdav_repair_pending.json').exists()


def test_playback_breaks_repair_outside_window_others_wait(settings, monkeypatch, tmp_path):
    set_window(settings, '22:00', '06:00')
    settings['Usenet Provider', 'data_path'] = str(tmp_path)
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    within = repair_window.is_within_repair_window
    local_now = datetime(2026, 11, 28, 12, 0)
    monkeypatch.setattr('queues.runner.usenet_tasks.is_within_repair_window',
                        lambda **kwargs: within(local_now, **kwargs))
    played = {'entry_name': 'A', 'info_hash': 'a', 'via': 'playback'}
    checked = {'entry_name': 'B', 'info_hash': 'b', 'via': 'check'}
    warmed = {'entry_name': 'C', 'info_hash': 'c', 'via': 'prewarm'}
    engine = import_module('usenet.repair_engine')
    monkeypatch.setattr(engine, 'fetch_broken_items', Mock(return_value=[played, checked, warmed]))
    run = Mock(return_value={})
    monkeypatch.setattr(engine, 'run_repair', run)
    runner = UsenetTasks()
    runner._nzb_broken_watch()
    run.assert_called_once_with(triggered_by='auto_detected', broken_entries=[played, warmed])
