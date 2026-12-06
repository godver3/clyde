import json

import pytest

from queues.runner import task_registry
from usenet import repair_window

TASK = 'task_repair_broken_files'
NZB, DEBRID = 'task_repair_broken_nzbs', 'task_repair_broken_debrids'  # merged into TASK
WINDOW = {'window_start': '00:00', 'window_end': '06:00'}


class Runner:
    def __init__(self, enabled):
        self.enabled_tasks = set(enabled)

    def enable_task(self, name):
        self.enabled_tasks.add(name)

    def disable_task(self, name):
        self.enabled_tasks.discard(name)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    return tmp_path


def _toggles(db):
    return json.loads((db / 'task_toggles.json').read_text())


def _settings(section, key, default=None):
    return default


def test_setting_window_turns_the_scan_off_and_clearing_restores(db):
    runner = Runner({TASK, 'Wanted'})

    changed = repair_window.sync_legacy_repair_toggles({}, WINDOW, runner, _settings)
    assert changed == {TASK: False}
    assert runner.enabled_tasks == {'Wanted'}
    assert _toggles(db)[TASK] is False

    # Saving again with the window still set changes nothing.
    assert repair_window.sync_legacy_repair_toggles(WINDOW, WINDOW, runner, _settings) == {}

    changed = repair_window.sync_legacy_repair_toggles(WINDOW, {'window_start': '', 'window_end': ''}, runner, _settings)
    assert changed == {TASK: True}
    assert runner.enabled_tasks == {'Wanted', TASK}
    assert TASK not in _toggles(db)  # back to its default, so no override
    assert not (db / 'repair_window_toggles.json').exists()


def test_user_who_switched_the_scan_off_keeps_it_off(db):
    task_registry._write_toggles_file({TASK: False})
    runner = Runner({'Wanted'})
    repair_window.sync_legacy_repair_toggles({}, WINDOW, runner, _settings)
    changed = repair_window.sync_legacy_repair_toggles(WINDOW, {}, runner, _settings)
    assert changed == {TASK: False}
    assert runner.enabled_tasks == {'Wanted'}


@pytest.mark.parametrize(('old', 'merged'), [
    ({NZB: False, DEBRID: False}, False),
    ({NZB: False}, True),  # the debrid task was still on (its default)
    ({DEBRID: True, NZB: False}, True),
    ({DEBRID: False}, False),  # debrid repairs switched off (shared account) stay off
    ({DEBRID: False, NZB: True}, False),
])
def test_old_task_switches_carry_over_to_the_merged_task(db, old, merged):
    task_registry._write_toggles_file(dict(old))
    overrides = task_registry.load_overrides()
    assert NZB not in overrides and DEBRID not in overrides
    assert overrides.get(TASK, True) is merged


def test_window_cleared_after_update_restores_from_old_saved_switches(db):
    # Saved by the old version when the window was set: both scans had been on.
    (db / 'repair_window_toggles.json').write_text(json.dumps({NZB: True, DEBRID: True}))
    task_registry._write_toggles_file({NZB: False, DEBRID: False})
    runner = Runner({'Wanted'})
    changed = repair_window.sync_legacy_repair_toggles(WINDOW, {}, runner, _settings)
    assert changed == {TASK: True}
    assert runner.enabled_tasks == {'Wanted', TASK}


def test_invalid_or_equal_times_do_not_count_as_a_window(db):
    runner = Runner({TASK})
    for section in ({'window_start': '25:00', 'window_end': '06:00'},
                    {'window_start': '03:00', 'window_end': '03:00'}):
        assert repair_window.sync_legacy_repair_toggles({}, section, runner, _settings) == {}
    assert runner.enabled_tasks == {TASK}


def test_works_without_a_live_runner(db):
    repair_window.sync_legacy_repair_toggles({}, WINDOW, None, _settings)
    assert _toggles(db)[TASK] is False


def test_stopped_program_updates_enabled_tasks_directly(db):
    runner = Runner({TASK})
    runner.scheduler = None

    def boom(name):
        raise AttributeError("'NoneType' object has no attribute 'get_job'")
    runner.enable_task = runner.disable_task = boom
    repair_window.sync_legacy_repair_toggles({}, WINDOW, runner, _settings)
    assert runner.enabled_tasks == set()
    repair_window.sync_legacy_repair_toggles(WINDOW, {}, runner, _settings)
    assert runner.enabled_tasks == {TASK}
