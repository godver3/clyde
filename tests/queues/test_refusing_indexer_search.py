"""An item whose only release is refused by its indexer is searched for again.

Yongary (1967) had one release left, and its indexer answered 429 to every download:
Adding retried that one release every 30 minutes for hours and never looked elsewhere.
"""
import os
import time
from unittest import mock

import pytest

import database  # noqa: F401  (app import order; the queues first is circular)
from queues import adding_queue as aq
from queues import refusal_wait as rw
from queues.queue_manager import QueueManager
from queues.scraping_queue import ScrapingQueue
from queues.torrent_processor import NZB_COOLDOWN_WAIT_KEY

HOUR = 3600
OLD = {'title': 'Yongary.2160p-BLoz', 'nzb_url': 'https://digitalcarnage.info/getnzb?id=1', 'protocol': 'nzb'}
NEW = {'title': 'Yongary.2160p-OTHER', 'nzb_url': 'https://other.example/getnzb?id=2', 'protocol': 'nzb'}


@pytest.fixture(autouse=True)
def clock(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    now = [time.time()]
    monkeypatch.setattr(rw.time, 'time', lambda: now[0])
    rw.reset()
    aq._cooldown_wake.clear()
    yield now
    rw.reset()
    aq._cooldown_wake.clear()
    aq._cooldown_notes.clear()


class Rig:
    """Real Adding and Scraping queues and queue manager over a dict standing in for the DB."""

    def __init__(self, monkeypatch, **item):
        self.row = {'id': 7, 'title': 'Yongary', 'type': 'movie', 'state': 'Adding', 'version': '2160p',
                    'release_date': '1972-09-01', 'filled_by_torrent_id': None, 'scrape_results': [dict(OLD)], **item}
        self.notified = []
        a = self.adding = aq.AddingQueue.__new__(aq.AddingQueue)
        a.items = [dict(self.row)]
        a._adding_ticks, a._nzb_submitted_ids, a._nzb_downloading_job_ids = {}, set(), set()
        a._held_summary, a._held_summary_at = None, 0.0
        a.torrent_processor = mock.Mock()
        a.torrent_processor.process_results.side_effect = self._refuse
        a.media_matcher, a.debrid_provider = mock.Mock(), mock.Mock()
        self.scraping = ScrapingQueue()
        self.scraping.reset_not_wanted_check = mock.Mock()
        qm = self.qm = QueueManager.__new__(QueueManager)
        qm.queues = {'Adding': a, 'Scraping': self.scraping}
        qm.upgrade_process_locks = set()
        qm.queue_timer, qm.item_tracker = mock.Mock(), mock.Mock()
        qm.queue_timer.get_item_timing.return_value = {}
        qm.move_to_sleeping = mock.Mock()
        qm.move_to_blacklisted = mock.Mock()
        self.refused = 0

        def update_state(item_id, state, **fields):
            self.row.update(fields, state=state)
            return dict(self.row)
        monkeypatch.setattr('queues.queue_manager.update_media_item_state', update_state)
        monkeypatch.setattr('database.get_media_item_by_id', lambda _id: dict(self.row))
        monkeypatch.setattr('database.database_reading.get_media_item_by_id',
                            lambda _id: self.notified.append(self.row['state']))
        monkeypatch.setattr('debrid.get_grab_providers', lambda *a: [])
        monkeypatch.setattr('utilities.acquisition_health.usable_results', lambda rs, *a, **k: rs)
        monkeypatch.setattr(aq, 'accepts_uncached_now', lambda *a: False)
        monkeypatch.setattr(aq, 'get_setting', lambda s, k=None, d=None: d)

    def _refuse(self, results, *args, item=None, **kwargs):
        self.refused += 1
        item[NZB_COOLDOWN_WAIT_KEY] = 1800
        return None, None, None

    def tick(self):
        aq._cooldown_wake.clear()  # the cooldown ended
        self.adding.process(self.qm)


def test_searched_again_after_an_hour_without_notifying(monkeypatch, clock):
    rig = Rig(monkeypatch)
    for _ in range(2):
        rig.tick()
        assert rig.row['state'] == 'Adding'
        clock[0] += HOUR / 2
    rig.tick()
    assert rig.row['state'] == 'Scraping'
    assert rig.adding.items == [] and rig.scraping.contains_item_id(7)
    assert rig.notified == []


def test_new_release_goes_first_and_the_refused_one_stays(monkeypatch, clock):
    rig = Rig(monkeypatch)
    rig.tick()
    clock[0] += HOUR
    rig.tick()
    rig.qm.move_to_adding(dict(rig.row), 'Scraping', NEW['title'], [dict(NEW)])
    assert [r['title'] for r in rig.row['scrape_results']] == [NEW['title'], OLD['title']]
    assert rig.notified == []


def test_same_release_found_again_is_not_listed_twice(monkeypatch, clock):
    rig = Rig(monkeypatch)
    rig.tick()
    clock[0] += HOUR
    rig.tick()
    rig.qm.move_to_adding(dict(rig.row), 'Scraping', NEW['title'], [dict(NEW), dict(OLD, score=1)])
    assert [r['title'] for r in rig.row['scrape_results']] == [NEW['title'], OLD['title']]


def test_nothing_found_returns_to_adding_instead_of_blacklisting(monkeypatch, clock):
    rig = Rig(monkeypatch)
    rig.tick()
    clock[0] += HOUR
    rig.tick()
    rig.scraping.handle_no_results(dict(rig.row), rig.qm)
    assert rig.row['state'] == 'Adding' and [r['nzb_url'] for r in rig.row['scrape_results']] == [OLD['nzb_url']]
    assert not rig.scraping.contains_item_id(7)
    rig.qm.move_to_blacklisted.assert_not_called()
    rig.qm.move_to_sleeping.assert_not_called()


def test_three_searches_then_sleeping_across_restarts(monkeypatch, clock):
    rig = Rig(monkeypatch)
    start, searched_at = clock[0], []
    while not rig.qm.move_to_sleeping.called:
        assert clock[0] - start <= 12 * HOUR
        rig.tick()
        if rig.row['state'] == 'Scraping':
            searched_at.append((clock[0] - start) / HOUR)
            rw.reset()  # restart while it is being searched
            rig.scraping.handle_no_results(dict(rig.row), rig.qm)
        rw.reset()  # and while it waits
        clock[0] += HOUR / 2
    assert searched_at == [1, 3, 7]
    assert clock[0] - start == 12.5 * HOUR
    assert '7' not in rw._load()


def test_ordinary_no_results_is_unchanged(monkeypatch, clock):
    rig = Rig(monkeypatch, state='Scraping')
    rig.scraping.add_item(dict(rig.row))
    rig.scraping.handle_no_results(dict(rig.row), rig.qm)
    rig.qm.move_to_blacklisted.assert_called_once()


@pytest.mark.parametrize('fields', [
    {'upgrading': True}, {'upgrading_from': 'Old.1080p'},
    {'content_source': 'Magnet_Assigner'}, {'manual_replace': 1}])
def test_upgrades_and_picked_releases_just_wait(monkeypatch, clock, fields):
    rig = Rig(monkeypatch, **fields)
    rig.tick()
    clock[0] += HOUR
    rig.tick()
    assert rig.row['state'] == 'Adding' and rig.refused == 2


def test_outside_the_scrape_window_it_waits(monkeypatch, clock):
    rig = Rig(monkeypatch)
    rig.scraping._is_within_alternate_scrape_window = lambda item, now=None: False
    rig.tick()
    clock[0] += HOUR
    rig.tick()
    assert rig.row['state'] == 'Adding'
    rig.scraping._is_within_alternate_scrape_window = lambda item, now=None: True
    rig.tick()
    assert rig.row['state'] == 'Scraping'


def test_wait_starts_over_after_a_long_break_or_a_real_attempt(clock):
    rw.note_refused(7)
    clock[0] += 5 * HOUR
    assert rw.note_refused(7) == 5 * HOUR
    clock[0] += 7 * HOUR  # the program was off
    assert rw.note_refused(7) == 0
    clock[0] += HOUR
    rw.clear(7)
    assert rw.note_refused(7) == 0


def test_damaged_file_starts_over(clock):
    with open(rw._path(), 'w') as f:
        f.write('{"7": {"since": "x"')
    assert rw.note_refused(7) == 0
    assert os.path.exists(rw._path())
