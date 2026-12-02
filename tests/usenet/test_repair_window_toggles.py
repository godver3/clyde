import json

import pytest

from queues.runner import task_registry
from usenet import repair_window

NZB, DEBRID = 'task_repair_broken_nzbs', 'task_repair_broken_debrids'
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


def test_setting_window_turns_scans_off_and_clearing_restores(db):
    # User had the NZB scan off and the debrid scan on (the default).
    task_registry._write_toggles_file({NZB: False})
    runner = Runner({DEBRID, 'Wanted'})

    changed = repair_window.sync_legacy_repair_toggles({}, WINDOW, runner, _settings)
    assert changed == {DEBRID: False, NZB: False}
    assert runner.enabled_tasks == {'Wanted'}
    assert _toggles(db)[NZB] is False and _toggles(db)[DEBRID] is False

    # Saving again with the window still set changes nothing.
    assert repair_window.sync_legacy_repair_toggles(WINDOW, WINDOW, runner, _settings) == {}

    changed = repair_window.sync_legacy_repair_toggles(WINDOW, {'window_start': '', 'window_end': ''}, runner, _settings)
    assert changed == {DEBRID: True, NZB: False}
    assert runner.enabled_tasks == {'Wanted', DEBRID}
    assert DEBRID not in _toggles(db)  # back to its default, so no override
    assert _toggles(db)[NZB] is False
    assert not (db / 'repair_window_toggles.json').exists()


def test_invalid_or_equal_times_do_not_count_as_a_window(db):
    runner = Runner({DEBRID})
    for section in ({'window_start': '25:00', 'window_end': '06:00'},
                    {'window_start': '03:00', 'window_end': '03:00'}):
        assert repair_window.sync_legacy_repair_toggles({}, section, runner, _settings) == {}
    assert runner.enabled_tasks == {DEBRID}


def test_works_without_a_live_runner(db):
    repair_window.sync_legacy_repair_toggles({}, WINDOW, None, _settings)
    assert _toggles(db)[NZB] is False and _toggles(db)[DEBRID] is False


def test_stopped_program_updates_enabled_tasks_directly(db):
    runner = Runner({NZB, DEBRID})
    runner.scheduler = None

    def boom(name):
        raise AttributeError("'NoneType' object has no attribute 'get_job'")
    runner.enable_task = runner.disable_task = boom
    repair_window.sync_legacy_repair_toggles({}, WINDOW, runner, _settings)
    assert runner.enabled_tasks == set()
    repair_window.sync_legacy_repair_toggles(WINDOW, {}, runner, _settings)
    assert runner.enabled_tasks == {NZB, DEBRID}
