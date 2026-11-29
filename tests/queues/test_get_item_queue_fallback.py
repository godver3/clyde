"""QueueManager.get_item_queue checks every temporary queue, not only the first.

The "not found" return sat inside the fallback loop, so when the DB state's queue
did not hold the item, only the first of Scraping/Adding/Checking/Upgrading (in
dict order) was ever consulted.
"""
from unittest import mock

import database  # noqa: F401  (app import order)
from queues.queue_manager import QueueManager


def _manager(**queues):
    qm = QueueManager.__new__(QueueManager)
    qm.queues = {name: mock.Mock(**{'contains_item_id.return_value': has}) for name, has in queues.items()}
    return qm


def _lookup(qm, db_state):
    with mock.patch('database.database_reading.get_media_item_by_id', return_value={'id': 5, 'state': db_state}):
        return qm.get_item_queue({'id': 5})


def test_item_held_by_a_later_queue_is_found():
    qm = _manager(Wanted=False, Scraping=False, Adding=False, Checking=True, Upgrading=False)
    assert _lookup(qm, 'Wanted') == 'Checking'


def test_item_in_no_queue_returns_none():
    qm = _manager(Wanted=False, Scraping=False, Adding=False, Checking=False, Upgrading=False)
    assert _lookup(qm, 'Wanted') is None


def test_item_in_its_own_state_queue_is_returned_directly():
    qm = _manager(Wanted=True, Scraping=False)
    assert _lookup(qm, 'Wanted') == 'Wanted'
