"""Tools > Fix Episode Numbers leaves legitimately different numbering alone.

On a real library it flagged 528 'mismatches': 495 were Pokémon / DBZ Kai (chosen
episode orders) and Dragon Ball (anime absolute files mapped onto seasons), and
23 were Game of Thrones season-pack files ('...S06.1080p..._Game.of.Thrones.S06E01')
read as episode 1080. Running it un-dry would have renumbered them.
"""
import sqlite3
from unittest import mock

import database  # noqa: F401  (app import order)


def _db():
    conn = sqlite3.connect(':memory:', check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE media_items (id INTEGER PRIMARY KEY, title TEXT, type TEXT, season_number INT,
        episode_number INT, filled_by_file TEXT, location_on_disk TEXT, location_basename TEXT,
        filled_by_torrent_id TEXT, tmdb_id TEXT, imdb_id TEXT, collected_at TEXT, genres TEXT,
        ghostlisted INT, state TEXT, version TEXT)""")
    conn.execute("CREATE TABLE show_overrides (imdb_id TEXT, tmdb_id TEXT, series_type TEXT, episode_order TEXT, updated_at TEXT)")
    conn.execute("INSERT INTO show_overrides VALUES ('tt_poke', '1', NULL, 'tvdb:dvd', NULL)")
    rows = [
        (1, 'Pokemon', 2, 5, 'Pokemon.S01E57.mkv', 'tt_poke', '["Animation"]'),          # chosen order
        (2, 'Dragon Ball', 2, 1, 'Dragon Ball S01E014.mkv', 'tt_db', 'anime'),           # anime absolute
        (3, 'Game of Thrones', 6, 1, 'Game.of.Thrones.S06.1080p.AMZN.WEB-DL-playWEB_Game.of.Thrones.S06E01.The.Red.Woman.mkv', 'tt_got', '["Drama"]'),
        (4, 'High Potential', 1, 8, 'High.Potential.S01E01.2024.1080p.WEB-DL.mkv', 'tt_hp', '["Drama"]'),  # real mismatch
    ]
    for id_, title, s, e, f, imdb, genres in rows:
        conn.execute("INSERT INTO media_items (id, title, type, season_number, episode_number, filled_by_file, "
                     "imdb_id, tmdb_id, genres) VALUES (?, ?, 'episode', ?, ?, ?, ?, ?, ?)",
                     (id_, title, s, e, f, imdb, imdb, genres))
    return conn


def test_only_real_mismatches_reported():
    from flask import Flask
    from routes.debug_routes import duplicates as d
    real = _db()

    class _Conn:  # the tool closes its connection; keep the in-memory DB alive
        def __getattr__(self, name):
            return getattr(real, name)

        def close(self):
            pass
    conn = _Conn()
    view = d.fix_episode_numbers
    while hasattr(view, '__wrapped__'):
        view = view.__wrapped__
    app = Flask(__name__)
    with mock.patch('database.core.get_db_connection', return_value=conn), \
            app.test_request_context(method='POST', data={'dry_run': 'on'}):
        data = view().get_json()
    assert [m['title'] for m in data['mismatches']] == ['High Potential']
    assert data['skipped_custom_order'] == 1
    assert data['skipped_anime'] == 1
