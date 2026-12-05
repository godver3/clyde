"""The media server library sync fills a waiting row instead of adding a second one.

Direct Mount's external-add scan only asks the media server to scan a folder;
the library sync (add_collected_items) then collects the file. It inserted a new
Collected row, so the Wanted row for the same movie/episode was still scraped and
grabbed, adding a second copy to the debrid account.
"""
from unittest import mock

import database  # noqa: F401  (app import order)


def _insert(conn, **row):
    base = {'imdb_id': 'tt0371746', 'tmdb_id': '1726', 'title': 'Iron Man', 'year': 2008,
            'type': 'movie', 'state': 'Wanted', 'version': '1080p'}
    base.update(row)
    cur = conn.execute(f"INSERT INTO media_items ({', '.join(base)}) VALUES ({', '.join('?' * len(base))})",
                       list(base.values()))
    conn.commit()
    return cur.lastrowid


def _sync(items, version='1080p*'):
    from database import collected_items as ci
    with mock.patch.object(ci, 'parser_approximation', return_value={'version': version}), \
         mock.patch.object(ci, 'handle_state_change', create=True):
        ci.add_collected_items(items, recent=True)


PLEX_MOVIE = {'title': 'Iron Man', 'year': 2008, 'imdb_id': 'tt0371746', 'tmdb_id': '1726',
              'location': '/mnt/clid/__all__/Iron.Man.2008.1080p/Iron.Man.2008.1080p.BluRay.mkv',
              'addedAt': 1764800000, 'ratingKey': '555', 'type': 'movie'}


def test_wanted_movie_is_filled(app_db, app_settings):
    conn = app_db()
    rid = _insert(conn)
    _sync([dict(PLEX_MOVIE)])
    rows = conn.execute("SELECT id, state, location_on_disk, filled_by_file, version FROM media_items").fetchall()
    assert [tuple(r) for r in rows] == [(rid, 'Collected', PLEX_MOVIE['location'],
                                         'Iron.Man.2008.1080p.BluRay.mkv', '1080p')]


def test_other_version_still_inserts(app_db, app_settings):
    conn = app_db()
    _insert(conn, version='4k')
    _insert(conn, version='Remux')
    _sync([dict(PLEX_MOVIE)])
    states = sorted(r[0] for r in conn.execute("SELECT state FROM media_items"))
    assert states == ['Collected', 'Wanted', 'Wanted']


def test_row_in_checking_is_left_alone(app_db, app_settings):
    conn = app_db()
    rid = _insert(conn, state='Checking')
    _sync([dict(PLEX_MOVIE)])
    assert conn.execute("SELECT state FROM media_items WHERE id = ?", (rid,)).fetchone()[0] == 'Checking'
