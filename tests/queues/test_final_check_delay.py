"""Final_Check delay (Queue.blacklist_final_scrape_delay_hours).

Nothing stamped final_check_add_timestamp when an item entered Final_Check; it
was backfilled once from last_updated and then kept, so an item reaching
Final_Check a second time skipped the delay. A strict '%S.%f' parse also left
items whose timestamp had no microseconds stuck there for good.
"""
from datetime import datetime, timedelta
from unittest import mock

import database  # noqa: F401  (app import order)
from queues import final_check_queue as fcq
from queues import queue_manager as qm


def test_entering_final_check_stamps_now():
    manager = qm.QueueManager.__new__(qm.QueueManager)
    item = {'id': 7, 'type': 'movie', 'title': 'X', 'final_check_add_timestamp': '2020-01-01 00:00:00.000000'}
    with mock.patch.object(qm, 'get_setting', return_value=6), \
            mock.patch('database.database_writing.update_media_item') as upd, \
            mock.patch.object(qm.QueueManager, '_move_item_to_queue') as move, \
            mock.patch.object(qm.QueueManager, 'generate_identifier', return_value='movie_X'):
        qm.QueueManager.initiate_final_check_or_blacklist.__wrapped__(manager, item, 'Scraping')
    stamped = upd.call_args.kwargs['final_check_add_timestamp']
    assert datetime.now() - stamped < timedelta(seconds=5)
    assert item['final_check_add_timestamp'] == stamped
    move.assert_called_once()


def _process(ts, delay=2):
    queue = fcq.FinalCheckQueue.__new__(fcq.FinalCheckQueue)
    queue.items = [{'id': 1, 'type': 'movie', 'title': 'X', 'final_check_add_timestamp': ts}]
    queue._item_ids = {1}
    manager = mock.Mock()
    manager.generate_identifier.return_value = 'movie_X'
    scraper = mock.Mock()
    scraper.scrape_with_fallback.return_value = ([], [])
    with mock.patch.object(fcq, 'get_setting', return_value=delay), \
            mock.patch.object(fcq, 'ScrapingQueue', return_value=scraper):
        queue.process(manager)
    return scraper.scrape_with_fallback.called


def test_timestamps_with_and_without_microseconds_are_read():
    old = datetime.now() - timedelta(hours=3)
    assert _process(old.strftime('%Y-%m-%d %H:%M:%S.%f'))
    assert _process(old.strftime('%Y-%m-%d %H:%M:%S'))   # used to stay stuck
    assert _process(old.isoformat())


def test_delay_not_elapsed_waits():
    recent = datetime.now() - timedelta(minutes=10)
    assert not _process(recent.strftime('%Y-%m-%d %H:%M:%S'))
