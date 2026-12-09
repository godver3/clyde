"""A Plex report or the Replace button jumps the queue for its one replacement scrape.

Reported 2026-12-09: with a backlog in Wanted, a reported file waited behind it.
move_to_wanted_for_replacement(priority=True) sets force_priority (skips the
Wanted limit, first in Scraping); the scrape's reset ends it. Repairs don't.
"""
import sqlite3
from pathlib import Path
from unittest import mock

import database  # noqa: F401  (app import order)

ROOT = Path(__file__).resolve().parent.parent.parent


def _real_schema(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    from database.schema_management import create_tables, migrate_schema
    create_tables()
    migrate_schema()
    conn = sqlite3.connect(tmp_path / 'media_items.db')
    conn.row_factory = sqlite3.Row
    return conn


def _collected(conn, item_id, force=0):
    conn.execute("INSERT INTO media_items (id, imdb_id, type, title, state, version, filled_by_magnet, "
                 "filled_by_file, force_priority) VALUES (?, 'tt1', 'movie', 'Pizza Movie', ?, '1080p', "
                 "'magnet:old', 'Pizza.Movie.2026.1080p.WEB-playWEB.mkv', ?)",
                 (item_id, 'Collected', force))
    conn.commit()


def _force(conn, item_id):
    return conn.execute('SELECT force_priority FROM media_items WHERE id = ?', (item_id,)).fetchone()[0]


def test_priority_only_when_asked(tmp_path, monkeypatch):
    from database.database_writing import move_to_wanted_for_replacement
    conn = _real_schema(tmp_path, monkeypatch)
    _collected(conn, 1)
    _collected(conn, 2)
    move_to_wanted_for_replacement(conn.cursor(), 'id = ?', [1], priority=True)
    move_to_wanted_for_replacement(conn.cursor(), 'id = ?', [2])  # a repair
    conn.commit()
    assert _force(conn, 1) and not _force(conn, 2)


def test_scrape_reset_ends_a_replacements_priority_only(tmp_path, monkeypatch):
    from database.database_writing import move_to_wanted_for_replacement
    from queues.scraping_queue import ScrapingQueue
    conn = _real_schema(tmp_path, monkeypatch)
    _collected(conn, 1)
    move_to_wanted_for_replacement(conn.cursor(), 'id = ?', [1], priority=True)
    # Forced by hand from the Database page, not being replaced: stays forced
    conn.execute("INSERT INTO media_items (id, imdb_id, type, title, state, version, force_priority) "
                 "VALUES (3, 'tt3', 'movie', 'Other', 'Scraping', '1080p', 1)")
    conn.commit()
    ScrapingQueue.reset_not_wanted_check(object(), 1)
    ScrapingQueue.reset_not_wanted_check(object(), 3)
    assert not _force(conn, 1)
    assert _force(conn, 3)


def test_report_and_replace_ask_for_priority_repairs_do_not():
    assert 'move_to_wanted_for_replacement(cursor, where, params, priority=True)' in \
        (ROOT / 'routes/statistics_routes.py').read_text()
    assert 'collected, priority=True)' in (ROOT / 'utilities/plex_reported_issues.py').read_text()
    assert 'priority=True' not in (ROOT / 'utilities/repair.py').read_text()


def test_forced_item_leaves_wanted_while_scraping_is_full():
    from queues import wanted_queue
    from queues.wanted_queue import WantedQueue
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE media_items (id INTEGER PRIMARY KEY, title TEXT, imdb_id TEXT, type TEXT, "
                 "state TEXT, season_number INTEGER, episode_number INTEGER, release_date TEXT, "
                 "ghostlisted INTEGER, force_priority INTEGER, content_source TEXT)")
    conn.executemany("INSERT INTO media_items VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     [(1, 'Backlog', 'tt1', 'movie', 'Wanted', None, None, '2020-01-01', 0, 0, 'x'),
                      (2, 'Pizza Movie', 'tt2', 'movie', 'Wanted', None, None, '2020-01-01', 0, 1, 'x')])

    class _Conn:
        def execute(self, *a):
            return conn.execute(*a)

        def close(self):
            pass

    qm = mock.MagicMock()
    full = [{}] * (wanted_queue.WANTED_THROTTLE_SCRAPING_SIZE + 5)
    qm.queues = {'Scraping': mock.MagicMock(get_contents=mock.MagicMock(return_value=full))}
    qm.generate_identifier.side_effect = lambda item: item['title']
    with mock.patch.object(wanted_queue, 'get_db_connection', side_effect=lambda: _Conn()), \
         mock.patch.object(wanted_queue, 'get_setting', side_effect=lambda s, k, d=None: d), \
         mock.patch.object(WantedQueue, 'move_blacklisted_items', return_value=0):
        WantedQueue().process(qm)
    moved = [c.args[0]['title'] for c in qm.move_to_scraping.call_args_list]
    assert moved == ['Pizza Movie']
