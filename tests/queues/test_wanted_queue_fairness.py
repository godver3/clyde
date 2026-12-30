"""Wanted candidates are LIMITed and ordered by title, so items that keep evaluating to
'wait'/'error' at the head used to starve every later title. Such items are now left out
of the candidate query for a while."""
import sqlite3
from unittest import mock

from queues import wanted_queue
from queues.wanted_queue import WantedQueue


class _Conn:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, *a):
        return self._conn.execute(*a)

    def close(self):
        pass


def _db(n):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE media_items (id INTEGER PRIMARY KEY, title TEXT, imdb_id TEXT, type TEXT, "
                 "state TEXT, season_number INTEGER, episode_number INTEGER, release_date TEXT, "
                 "ghostlisted INTEGER, force_priority INTEGER, content_source TEXT)")
    conn.executemany("INSERT INTO media_items VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     [(i, f"T{i:03d}", f"tt{i}", 'movie', 'Wanted', None, None, '2020-01-01', 0, 0, 'x')
                      for i in range(1, n + 1)])
    return conn


def _setup(n_waiting, total):
    conn = _db(total)
    qm = mock.MagicMock()
    qm.queues = {'Scraping': mock.MagicMock(get_contents=mock.MagicMock(return_value=[]))}
    qm.generate_identifier.side_effect = lambda item: item['title']

    def evaluate(item, now, manager):
        return {'status': 'wait' if item['id'] <= n_waiting else 'scrape', 'item_data': item}

    patches = [
        mock.patch.object(wanted_queue, 'get_db_connection', side_effect=lambda: _Conn(conn)),
        mock.patch.object(wanted_queue, 'get_setting', side_effect=lambda s, k, d=None: d),
        mock.patch.object(wanted_queue, 'SCRAPING_QUEUE_MAX_SIZE', 1),  # fetch limit 51
        mock.patch.object(WantedQueue, 'move_blacklisted_items', return_value=0),
        mock.patch.object(WantedQueue, '_evaluate_item_readiness_and_act', side_effect=evaluate),
    ]
    for p in patches:
        p.start()
    return qm, patches


def test_waiting_head_does_not_starve_later_titles():
    qm, patches = _setup(n_waiting=55, total=60)
    try:
        q = WantedQueue()
        q.process(qm)  # the 51 waiting titles at the head fill the whole LIMIT
        qm.move_to_scraping.assert_not_called()
        q.process(qm)  # they are left out now, so the pass reaches the later ones
        moved = [c.args[0]['id'] for c in qm.move_to_scraping.call_args_list]
        assert moved and all(i > 55 for i in moved)
    finally:
        for p in patches:
            p.stop()


def test_deferral_expires():
    q = WantedQueue()
    q._defer_item(7)
    assert q._deferred_ids() == [7]
    with mock.patch.object(wanted_queue.time, 'monotonic', return_value=10 ** 9):
        assert q._deferred_ids() == []


def test_defer_is_capped_and_uses_retry_hint():
    q = WantedQueue()
    now = wanted_queue.time.monotonic()
    q._defer_item(1, 86400)
    q._defer_item(2, 5)
    assert q._deferred_until[1] - now <= WantedQueue.WAIT_DEFER_SECONDS + 1
    assert q._deferred_until[2] - now < 10
