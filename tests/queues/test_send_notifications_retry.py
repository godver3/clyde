"""task_send_notifications must not lose notifications when sending fails.

It used to delete the notifications file before sending, so a failed send (or a crash)
dropped every queued notification. Un-sent ones are now put back for the next run, and
dropped after repeated failures so a permanently broken target can't loop forever.
"""
import os
import time
import pickle
from pathlib import Path
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
from queues.run_program import ProgramRunner
from queues.runner import maintenance_tasks


def _note(i):
    return {'id': i, 'title': f'Item {i}'}


@pytest.fixture
def notif_dir(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    return tmp_path


def _live(d):
    return d / 'collected_notifications.pkl'


def _write(path, items):
    with open(path, 'wb') as f:
        pickle.dump(items, f)


def _read(path):
    with open(path, 'rb') as f:
        return pickle.load(f)


def _run(send):
    with mock.patch.object(maintenance_tasks, 'send_notifications', send), \
            mock.patch('routes.notifications.get_enabled_notifications', return_value=[]):
        ProgramRunner.task_send_notifications(ProgramRunner.__new__(ProgramRunner))


def test_successful_send_removes_file(notif_dir):
    _write(_live(notif_dir), [_note(1), _note(2)])
    send = mock.Mock()

    _run(send)

    assert send.call_args[0][0] == [_note(1), _note(2)]
    assert not _live(notif_dir).exists()
    assert list(notif_dir.glob('collected_notifications*')) == []


def test_failed_send_restores_notifications(notif_dir):
    _write(_live(notif_dir), [_note(1), _note(2)])

    _run(mock.Mock(side_effect=RuntimeError('boom')))

    assert _read(_live(notif_dir)) == [_note(1), _note(2)]
    assert list(notif_dir.glob('collected_notifications.*.tmp')) == []


def test_restore_keeps_notifications_appended_during_send(notif_dir):
    _write(_live(notif_dir), [_note(1)])

    def send(notifications, enabled):
        _write(_live(notif_dir), [_note(9)])  # a producer appended while sending
        raise RuntimeError('boom')

    _run(send)

    assert _read(_live(notif_dir)) == [_note(1), _note(9)]


def test_retry_after_failure_sends_again(notif_dir):
    _write(_live(notif_dir), [_note(1)])
    _run(mock.Mock(side_effect=RuntimeError('boom')))
    send = mock.Mock()

    _run(send)

    assert send.call_args[0][0] == [_note(1)]
    assert not _live(notif_dir).exists()


def test_orphaned_processing_file_is_recovered(notif_dir):
    orphan = notif_dir / 'collected_notifications.1234.tmp'
    _write(orphan, [_note(5)])
    old = time.time() - 3600  # left by a crash an hour ago
    os.utime(orphan, (old, old))
    send = mock.Mock()

    _run(send)

    assert send.call_args[0][0] == [_note(5)]
    assert list(notif_dir.glob('collected_notifications*')) == []


def test_notifications_dropped_after_repeated_failures(notif_dir):
    _write(_live(notif_dir), [_note(1)])
    limit = ProgramRunner.NOTIFICATION_MAX_FAILED_RUNS

    for _ in range(limit - 1):
        _run(mock.Mock(side_effect=RuntimeError('boom')))
        assert _read(_live(notif_dir)) == [_note(1)]
    _run(mock.Mock(side_effect=RuntimeError('boom')))

    assert not _live(notif_dir).exists()
    assert not (notif_dir / 'collected_notifications.attempts.json').exists()


def test_notifications_dropped_after_max_age(notif_dir):
    _write(_live(notif_dir), [_note(1)])
    _run(mock.Mock(side_effect=RuntimeError('boom')))
    attempts = notif_dir / 'collected_notifications.attempts.json'
    import json, time
    attempts.write_text(json.dumps({'count': 1, 'first_failed': time.time() - 25 * 3600}))

    _run(mock.Mock(side_effect=RuntimeError('boom')))

    assert not _live(notif_dir).exists()


def test_fresh_processing_file_of_a_running_send_is_left_alone(notif_dir):
    # Another run is still sending this batch: restoring it would send it twice.
    inflight = notif_dir / 'collected_notifications.5678.tmp'
    _write(inflight, [_note(7)])

    send = mock.Mock()

    _run(send)

    send.assert_not_called()
    assert inflight.exists()
