"""Database page episode_order / plex_ordering columns: a show's episode order
in Clyde and its ordering in Plex (recorded by the Plex snapshot)."""
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import database  # noqa: F401  (app import order)
from routes.database_routes import _common as c

COLS = ['id', 'imdb_id', 'type']
ROWS = [(1, 'tt1', 'episode'), (2, 'tt1', 'episode'), (3, 'tt2', 'episode'), (4, 'tt3', 'movie'), (5, 'tt4', 'episode')]


class EpisodeOrderFilterTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute('CREATE TABLE media_items (id INTEGER, imdb_id TEXT, type TEXT)')
        self.conn.executemany('INSERT INTO media_items VALUES (?,?,?)', ROWS)
        c.ensure_order_tables(self.conn)
        self.conn.execute("INSERT INTO show_overrides (imdb_id, episode_order, updated_at) VALUES ('tt1', 'tvdb:dvd', 'x')")
        self.conn.execute("INSERT INTO show_overrides (imdb_id, series_type, updated_at) VALUES ('tt2', 'anime', 'x')")

    def ids(self, operator, value):
        clause, params = c.order_filter_clause('episode_order', COLS, operator, value)
        return [r[0] for r in self.conn.execute(f'SELECT id FROM media_items WHERE {clause} ORDER BY id', params)]

    def test_values(self):
        got = [r[0] for r in self.conn.execute(f'SELECT {c.episode_order_sql(COLS)} FROM media_items ORDER BY id')]
        # tt2 has an override row without an order: default; the movie has none
        self.assertEqual(got, ['tvdb:dvd', 'tvdb:dvd', 'default', '', 'default'])

    def test_filters(self):
        self.assertEqual(self.ids('equals', 'tvdb:dvd'), [1, 2])
        self.assertEqual(self.ids('equals', 'default'), [3, 5])
        self.assertEqual(self.ids('not_equals', 'default'), [1, 2, 4])
        self.assertEqual(self.ids('contains', 'tvdb'), [1, 2])
        self.assertEqual(self.ids('is_null', ''), [4])


class PlexOrderingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, 'snap.db')
        conn = sqlite3.connect(self.db)
        conn.execute('CREATE TABLE snapshots (id INTEGER PRIMARY KEY)')
        conn.execute('CREATE TABLE shows (snapshot_id INTEGER, imdb_id TEXT, data TEXT)')
        conn.executemany('INSERT INTO snapshots (id) VALUES (?)', [(4,), (5,)])
        # Snapshot 4 predates recorded orderings; 5 has them
        conn.execute("INSERT INTO shows VALUES (4, 'tt1', ?)", (json.dumps({'title': 'A'}),))
        conn.execute("INSERT INTO shows VALUES (5, 'tt1', ?)",
                     (json.dumps({'show_ordering': 'tvdbDvd', 'library_ordering': 'aired'}),))
        conn.execute("INSERT INTO shows VALUES (5, 'tt2', ?)",
                     (json.dumps({'show_ordering': None, 'library_ordering': 'aired'}),))
        conn.commit()
        conn.close()
        for p in (mock.patch('utilities.plex_snapshot._db_path', return_value=self.db),
                  mock.patch('utilities.plex_snapshot.in_use', return_value=4)):
            p.start()
            self.addCleanup(p.stop)
        self.mem = sqlite3.connect(':memory:')
        self.mem.execute('CREATE TABLE media_items (id INTEGER, imdb_id TEXT, type TEXT)')
        self.mem.executemany('INSERT INTO media_items VALUES (?,?,?)', ROWS)

    def ids(self, operator, value):
        clause, params = c.order_filter_clause('plex_ordering', COLS, operator, value)
        return [r[0] for r in self.mem.execute(f'SELECT id FROM media_items WHERE {clause} ORDER BY id', params)]

    def test_labels_from_newest_snapshot_with_orderings(self):
        self.assertEqual(c.plex_ordering_by_imdb(), {'tt1': 'tvdbDvd', 'tt2': 'library default (aired)'})

    def test_filters(self):
        self.assertEqual(self.ids('equals', 'tvdbDvd'), [1, 2])
        self.assertEqual(self.ids('contains', 'library'), [3])
        self.assertEqual(self.ids('not_equals', 'tvdbDvd'), [3, 4, 5])   # unrecorded rows match "not"
        self.assertEqual(self.ids('is_null', ''), [4, 5])
        self.assertEqual(self.ids('equals', 'tmdbAiring'), [])

    def test_no_snapshot(self):
        with mock.patch('utilities.plex_snapshot._db_path', return_value=os.path.join(self.tmp, 'none.db')):
            self.assertEqual(c.plex_ordering_by_imdb(), {})
            self.assertEqual(self.ids('equals', 'tvdbDvd'), [])


if __name__ == '__main__':
    unittest.main()
