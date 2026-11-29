"""Reconcile queues, step 1b: debrid/Plex/file cleanup runs after the commit.

The replace backstop used to call the debrid provider (whose retries sleep for
seconds), Plex and os.unlink while the sqlite write transaction was open, so every
other writer hit "database is locked", and a rollback could not undo the deletions.
It also unlinked the old row's files with no check that the replacement uses the
same path.
"""
import os
import sqlite3

import pytest
from unittest import mock

import database  # noqa: F401  (app import order; the runner first is circular)
from queues.run_program import ProgramRunner

MOVIE = dict(imdb_id='tt1234567', tmdb_id='111', title='Some Movie', type='movie', version='1080p')


def _add(conn, **row):
    cols = ', '.join(row)
    cur = conn.execute(f"INSERT INTO media_items ({cols}) VALUES ({', '.join('?' * len(row))})",
                       list(row.values()))
    conn.commit()
    return cur.lastrowid


@pytest.fixture
def env(app_db, app_settings, tmp_path):
    app_settings['File Management'] = {'file_collection_management': 'Symlinked/Local'}
    provider = mock.Mock()
    plex_remove = mock.Mock(return_value=True)
    plex_scan = mock.Mock()
    with mock.patch('debrid.get_debrid_provider', return_value=provider), \
            mock.patch('utilities.plex_functions.remove_file_from_plex', plex_remove), \
            mock.patch('utilities.plex_functions.scan_and_empty_plex_trash', plex_scan):
        yield dict(db=app_db, provider=provider, plex_remove=plex_remove, plex_scan=plex_scan, tmp=tmp_path)


def _symlink(tmp, name, target='x'):
    path = tmp / name
    path.symlink_to(target)
    return str(path)


def _seed(conn, tmp, *, old_location, new_location):
    """A Checking row that reconciles onto a Collected twin, plus a manual_replace row to clean up."""
    twin = _add(conn, **MOVIE, state='Collected', filled_by_file='Some.Movie.mkv')
    new = _add(conn, **MOVIE, state='Checking', filled_by_file='Some.Movie.mkv',
               filled_by_torrent_id='NEW', location_on_disk=new_location,
               original_path_for_symlink=str(tmp / 'new_original.mkv'))
    old_original = tmp / 'old_original.mkv'
    old_original.write_text('old')
    old = _add(conn, **MOVIE, state='Collected', manual_replace=1, filled_by_file='Old.Movie.mkv',
               filled_by_torrent_id='OLD', location_on_disk=old_location,
               original_path_for_symlink=str(old_original))
    return twin, new, old


def test_side_effects_run_after_commit_with_write_lock_released(env):
    tmp = env['tmp']
    conn = env['db']()
    old_link = _symlink(tmp, 'old_link.mkv')
    _, new, old = _seed(conn, tmp, old_location=old_link, new_location=str(tmp / 'new_link.mkv'))
    db_path = str(tmp / 'media_items.db')
    seen = {}

    def remove_torrent(torrent_id, removal_reason=None):
        # A second writer must get the lock, and the old row must already be committed away.
        other = sqlite3.connect(db_path, timeout=0.2)
        try:
            other.execute("UPDATE media_items SET title = title WHERE id = ?", (new,))
            other.commit()
            seen['rows'] = other.execute("SELECT id FROM media_items WHERE id = ?", (old,)).fetchall()
            seen['writable'] = True
        except sqlite3.OperationalError as e:
            seen['writable'] = False
            seen['error'] = str(e)
        finally:
            other.close()

    env['provider'].remove_torrent.side_effect = remove_torrent
    ProgramRunner.task_reconcile_queues(object())

    assert seen.get('writable') is True, seen
    assert seen['rows'] == []  # the DELETE was committed before the provider was called
    env['provider'].remove_torrent.assert_called_once()
    assert env['provider'].remove_torrent.call_args.args[0] == 'OLD'
    env['plex_remove'].assert_called_once()
    env['plex_scan'].assert_called_once()
    assert not os.path.lexists(old_link)  # old symlink still cleaned up


def test_replacement_at_the_same_symlink_path_is_not_unlinked(env):
    tmp = env['tmp']
    conn = env['db']()
    shared = _symlink(tmp, 'shared_link.mkv')
    _, new, old = _seed(conn, tmp, old_location=shared, new_location=shared)

    ProgramRunner.task_reconcile_queues(object())

    assert os.path.islink(shared)  # the replacement's file survives
    assert not (tmp / 'old_original.mkv').exists()  # a different original is still removed
    check = env['db']()
    remaining = {r['id'] for r in check.execute("SELECT id FROM media_items").fetchall()}
    assert old not in remaining and new in remaining


def test_replacement_reusing_the_same_original_file_is_kept(env):
    tmp = env['tmp']
    conn = env['db']()
    old_link = _symlink(tmp, 'old_link.mkv')
    _, new, old = _seed(conn, tmp, old_location=old_link, new_location=str(tmp / 'new_link.mkv'))
    conn.execute("UPDATE media_items SET original_path_for_symlink = ? WHERE id = ?",
                 (str(tmp / 'old_original.mkv'), new))
    conn.commit()

    ProgramRunner.task_reconcile_queues(object())

    assert (tmp / 'old_original.mkv').exists()
    assert not os.path.lexists(old_link)


def test_failed_transaction_leaves_files_and_provider_alone(env):
    tmp = env['tmp']
    conn = env['db']()
    old_link = _symlink(tmp, 'old_link.mkv')
    _seed(conn, tmp, old_location=old_link, new_location=str(tmp / 'new_link.mkv'))

    with mock.patch('database.core.get_db_connection') as get_conn:
        real = env['db']()

        class Boom:
            def __getattr__(self, name):
                return getattr(real, name)

            def commit(self):
                raise sqlite3.OperationalError('database is locked')

        get_conn.return_value = Boom()
        ProgramRunner.task_reconcile_queues(object())

    env['provider'].remove_torrent.assert_not_called()
    env['plex_remove'].assert_not_called()
    assert os.path.lexists(old_link)
