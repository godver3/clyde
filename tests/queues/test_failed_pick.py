"""A release picked by hand that fails says why, and can be picked again."""
import sqlite3
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
from database import not_wanted_magnets as nw
from queues import failed_pick
from queues.queue_manager import QueueManager

NZB = '<nzb xmlns="http://x"><file><segments><segment>ABC@x</segment></segments></file></nzb>'


@pytest.fixture
def grabs(tmp_path, monkeypatch):
    path = tmp_path / 'g.db'
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE scraper_grabs (id INTEGER PRIMARY KEY, item_id, trigger, outcome, '
                 'outcome_reason, release_title)')
    monkeypatch.setattr('database.core.get_db_connection', lambda: sqlite3.connect(path))
    failed_pick._reported.clear()

    def add(trigger, outcome, reason=None):
        conn.execute("INSERT INTO scraper_grabs (item_id, trigger, outcome, outcome_reason, release_title) "
                     "VALUES (7, ?, ?, ?, 'Movie-GRP')", (trigger, outcome, reason))
        conn.commit()
    yield add
    conn.close()


def test_failed_pick_notifies_once_with_the_reason(grabs):
    grabs('manual', 'failed', 'ffprobe playability check failed')
    with mock.patch('routes.notifications.store_notification') as store:
        text = failed_pick.report({'id': 7}, 'Movie (2026)')
        failed_pick.report({'id': 7}, 'Movie (2026)')
    assert text == 'the release you picked failed: the file could not be played'
    store.assert_called_once()
    assert 'Movie-GRP' in store.call_args.args[1]


@pytest.mark.parametrize('trigger, outcome', [('auto', 'failed'), ('manual', 'collected')])
def test_other_grabs_say_nothing(grabs, trigger, outcome):
    grabs(trigger, outcome, 'x')
    with mock.patch('routes.notifications.store_notification') as store:
        assert failed_pick.report({'id': 7}, 'Movie') is None
        assert failed_pick.reason(7) is None
    store.assert_not_called()


def test_history_rows_carry_the_reason(grabs, monkeypatch):
    from database.state_history import current_reason
    grabs('manual', 'failed', 'failed in cli_mount')
    monkeypatch.setattr('database.get_wake_count', lambda _id: 0)
    qm = QueueManager.__new__(QueueManager)
    seen = []
    qm._move_item_to_queue = lambda *a, **k: seen.append((a[2], current_reason()))
    with mock.patch('routes.notifications.store_notification'):
        qm.move_to_wanted({'id': 7, 'title': 'Movie', 'type': 'movie'}, 'Adding')
        qm.move_to_unreleased({'id': 7, 'title': 'Movie', 'type': 'movie'}, 'Wanted')
    assert seen == [
        ('Wanted', 'the release you picked failed: the mount could not download it'),
        ('Unreleased', 'the release you picked failed: the mount could not download it; '
                       'not released yet, so it waits for its release date')]


def test_picking_a_marked_nzb_again_takes_the_mark_off(tmp_path, monkeypatch):
    monkeypatch.setattr(nw, 'NOT_WANTED_NZB_SEGMENTS_FILE', str(tmp_path / 's.pkl'))
    monkeypatch.setattr(nw, 'NOT_WANTED_NZB_GUIDS_FILE', str(tmp_path / 'g.pkl'))
    monkeypatch.setattr(nw, 'get_setting', lambda s, k=None, d=None: d)
    url = 'https://idx/api?t=get&id=abc123'
    nw.add_to_not_wanted_nzb_segment('ABC@x')
    nw.add_to_not_wanted_nzb_segment('other@x')
    nw.add_to_not_wanted_nzb_guid(url)
    assert nw.is_nzb_segment_not_wanted(NZB)
    nw.allow_nzb_again(NZB, url)
    assert not nw.is_nzb_segment_not_wanted(NZB)
    assert not nw.is_nzb_guid_not_wanted(url)
    assert nw._cached_set(nw.NOT_WANTED_NZB_SEGMENTS_FILE)[0] == {'other@x'}
