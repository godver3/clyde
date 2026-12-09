"""An import of something Clyde is still waiting for fills that row.

Before: the mount import (external-add scan and the rclone webhook) always
inserted a new Collected row. The Wanted row for the same movie/episode stayed,
was scraped and grabbed anyway -- a second copy added to the debrid account --
and then dropped by move_to_collected's duplicate check.
"""
import importlib

import pytest


def _rs():
    import database  # noqa: F401  (app import order)
    return importlib.import_module('routes.debug_routes.rclone_scan')


def _insert(conn, **row):
    base = {'imdb_id': 'tt0120737', 'tmdb_id': '120', 'title': 'The Lord of the Rings',
            'year': 2001, 'type': 'movie', 'state': 'Wanted', 'version': '1080p'}
    base.update(row)
    cols = ', '.join(base)
    cur = conn.execute(f"INSERT INTO media_items ({cols}) VALUES ({', '.join('?' * len(base))})",
                       list(base.values()))
    conn.commit()
    return cur.lastrowid


def _movie(**kw):
    item = {'imdb_id': 'tt0120737', 'tmdb_id': '120', 'type': 'movie', 'version': '1080p*'}
    item.update(kw)
    return item


@pytest.fixture
def rs(app_db):
    return _rs()


def test_finds_wanted_movie_of_same_version(rs, app_db):
    conn = app_db()
    rid = _insert(conn)
    assert rs._find_waiting_row(_movie()) == (rid, '1080p')


def test_other_version_is_not_taken(rs, app_db):
    conn = app_db()
    _insert(conn, version='2160p')
    _insert(conn, version='Remux')
    assert rs._find_waiting_row(_movie(version='1080p*')) is None


def test_unplaced_version_takes_the_only_waiting_row(rs, app_db):
    conn = app_db()
    rid = _insert(conn, version='2160p')
    assert rs._find_waiting_row(_movie(version='1080p**')) == (rid, '2160p')


def test_unplaced_version_with_two_waiting_rows_takes_neither(rs, app_db):
    conn = app_db()
    _insert(conn, version='2160p')
    _insert(conn, version='Remux')
    assert rs._find_waiting_row(_movie(version='1080p**')) is None


@pytest.mark.parametrize('state', ['Adding', 'Checking', 'Collected', 'Blacklisted', 'Upgrading'])
def test_rows_already_in_hand_or_rejected_are_left_alone(rs, app_db, state):
    conn = app_db()
    _insert(conn, state=state)
    assert rs._find_waiting_row(_movie()) is None


def test_ghostlisted_row_is_left_alone(rs, app_db):
    conn = app_db()
    _insert(conn, ghostlisted=1)
    assert rs._find_waiting_row(_movie()) is None


def test_episode_matches_on_season_and_episode(rs, app_db):
    conn = app_db()
    base = dict(imdb_id='tt4406178', type='episode', title='The Gilded Age', season_number=2)
    _insert(conn, episode_number=1, **base)
    e2 = _insert(conn, episode_number=2, state='Sleeping', **base)
    item = {'imdb_id': 'tt4406178', 'type': 'episode', 'season_number': 2, 'episode_number': 2,
            'version': '1080p'}
    assert rs._find_waiting_row(item) == (e2, '1080p')
    assert rs._find_waiting_row(dict(item, episode_number=None)) is None


def test_falls_back_to_tmdb_id(rs, app_db):
    conn = app_db()
    rid = _insert(conn, imdb_id=None)
    assert rs._find_waiting_row(_movie(imdb_id=None)) == (rid, '1080p')


def test_adopt_marks_collected_with_the_file(rs, app_db):
    conn = app_db()
    rid = _insert(conn)
    ok = rs._adopt_waiting_row(rid, {'location_on_disk': '/sym/LOTR.mkv',
                                     'original_path_for_symlink': '/mnt/__all__/LOTR/LOTR.mkv',
                                     'filled_by_file': 'LOTR.mkv', 'filled_by_title': 'LOTR'})
    assert ok
    row = conn.execute('SELECT * FROM media_items WHERE id = ?', (rid,)).fetchone()
    assert row['state'] == 'Collected'
    assert row['location_on_disk'] == '/sym/LOTR.mkv'
    assert row['original_path_for_symlink'] == '/mnt/__all__/LOTR/LOTR.mkv'
    assert row['filled_by_file'] == 'LOTR.mkv'
    assert row['collected_at'] and row['original_collected_at']
    assert row['version'] == '1080p'


def test_adopt_refuses_a_row_that_moved_on(rs, app_db):
    conn = app_db()
    rid = _insert(conn)
    conn.execute("UPDATE media_items SET state = 'Adding' WHERE id = ?", (rid,))
    conn.commit()
    assert not rs._adopt_waiting_row(rid, {'location_on_disk': '/x'})
    assert conn.execute('SELECT state FROM media_items WHERE id = ?', (rid,)).fetchone()[0] == 'Adding'


def test_old_file_of_a_row_being_replaced_is_not_imported(rs, app_db):
    from database.database_writing import move_to_wanted_for_replacement
    conn = app_db()
    old = '/mnt/clid/__all__/LOTR.2001.1080p/LOTR.2001.1080p.BluRay.mkv'
    rid = _insert(conn, state='Collected', original_path_for_symlink=old, filled_by_file='LOTR.2001.1080p.BluRay.mkv',
                  location_on_disk='/symlinks/Movies/LOTR (2001)/LOTR.2001.1080p.BluRay.mkv',
                  filled_by_torrent_id='nzb:old')
    move_to_wanted_for_replacement(conn.cursor(), "id = ?", [rid])
    conn.commit()
    assert rs._replacing_row(_movie(original_path_for_symlink=old)) == rid
    assert rs._find_waiting_row(_movie(original_path_for_symlink=old)) is None
    other = '/mnt/clid/__all__/LOTR.2001.1080p.WEB/LOTR.2001.1080p.WEB-DL.mkv'
    assert rs._replacing_row(_movie(original_path_for_symlink=other)) is None
    assert rs._find_waiting_row(_movie(original_path_for_symlink=other)) == (rid, '1080p')
