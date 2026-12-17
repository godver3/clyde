"""A row whose episode already has a sibling in Adding/Checking is deferred, not re-scraped.

It used to scrape fully, find the sibling afterwards, bounce to Wanted and repeat
every minute.
"""
import sqlite3
import time
from unittest import mock

import database
from queues.scraping_queue import ScrapingQueue


class _Conn:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, *a):
        return self._conn.execute(*a)

    def close(self):
        pass


def _db(rows):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE media_items (id INTEGER PRIMARY KEY, imdb_id TEXT, season_number INTEGER, "
                 "episode_number INTEGER, type TEXT, state TEXT, version TEXT, filled_by_torrent_id TEXT)")
    # Rows without a torrent ID get one: a Checking row without it is not in flight.
    rows = [r if len(r) == 8 else r + ('tid',) for r in rows]
    conn.executemany("INSERT INTO media_items VALUES (?,?,?,?,?,?,?,?)", rows)
    return conn


ITEM = {'id': 1, 'imdb_id': 'tt1', 'type': 'episode', 'season_number': 1, 'episode_number': 2,
        'version': '1080p', 'state': 'Scraping', 'release_date': '2020-01-01', 'title': 'Show',
        'content_source': 'x'}


def _find(rows, item=ITEM):
    conn = _db(rows)
    with mock.patch.object(database, 'get_db_connection', return_value=_Conn(conn)):
        return ScrapingQueue._find_inflight_sibling(item)


def test_finds_sibling_in_adding_or_checking_same_version():
    assert _find([(1, 'tt1', 1, 2, 'episode', 'Scraping', '1080p'),
                  (2, 'tt1', 1, 2, 'episode', 'Adding', '1080p*')]) == 2
    assert _find([(3, 'tt1', 1, 2, 'episode', 'Checking', '1080p')]) == 3


def test_ignores_other_episode_version_or_state():
    assert _find([(2, 'tt1', 1, 3, 'episode', 'Adding', '1080p'),
                  (3, 'tt1', 1, 2, 'episode', 'Adding', '2160p'),
                  (4, 'tt1', 1, 2, 'episode', 'Collected', '1080p')]) is None


def test_checking_row_without_torrent_id_is_not_in_flight():
    # Such a row has nothing downloading; deferring behind it held the episode
    # in Scraping for good, and a full Scraping queue then paused Wanted.
    assert _find([(3, 'tt1', 1, 2, 'episode', 'Checking', '1080p', None)]) is None
    assert _find([(3, 'tt1', 1, 2, 'episode', 'Checking', '1080p', '')]) is None
    # Adding rows have no torrent ID yet and still count.
    assert _find([(2, 'tt1', 1, 2, 'episode', 'Adding', '1080p', None)]) == 2


def test_movies_have_no_sibling_check():
    assert _find([(2, 'tt1', None, None, 'movie', 'Adding', '1080p')], dict(ITEM, type='movie')) is None


def test_process_defers_item_before_scraping():
    q = ScrapingQueue()
    q.items = [dict(ITEM)]
    q._item_ids = {1}
    qm = mock.MagicMock()
    qm.queues = {}
    qm.generate_identifier.return_value = 'Show S01E02'
    conn = _db([(1, 'tt1', 1, 2, 'episode', 'Scraping', '1080p'),
                (2, 'tt1', 1, 2, 'episode', 'Adding', '1080p')])
    with mock.patch.object(database, 'get_db_connection', return_value=_Conn(conn)), \
            mock.patch.object(database, 'get_media_item_by_id', return_value=dict(ITEM)), \
            mock.patch.object(ScrapingQueue, '_is_within_alternate_scrape_window', return_value=True), \
            mock.patch.object(ScrapingQueue, 'scrape_with_fallback') as scrape, \
            mock.patch('queues.scraping_queue.DirectAPI') as direct_api:
        q.process(qm)
    scrape.assert_not_called()
    direct_api.get_show_metadata.assert_not_called()
    qm.move_to_wanted.assert_not_called()
    assert q._deferred_until[1] > time.monotonic()
    # deferred, so the next pass skips it instead of looping on it
    assert q._next_item() is None
