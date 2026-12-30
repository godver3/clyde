"""Reconcile queues: user-initiated rows are exempt from dedup; Step 1 keeps the file holder.

Steps 2 and 3 deleted Wanted/Scraping/Unreleased rows that had a same-version Collected
(or Wanted) twin, including the Request-button / manual-magnet rows the wanted queue and
add_wanted_items deliberately keep. Step 1 promoted a Checking row that shared
filled_by_file and deleted the other row as the "duplicate" even when that other row was
the one holding location_on_disk / collected_at.
"""
import pytest

import database  # noqa: F401  (app import order; the runner first is circular)
from queues.run_program import ProgramRunner

SHOW = dict(imdb_id='tt0000001', tmdb_id='333', title='Some Show', type='episode')


def _add(conn, **row):
    cur = conn.execute(f"INSERT INTO media_items ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                       list(row.values()))
    conn.commit()
    return cur.lastrowid


@pytest.fixture
def reconcile(app_db, app_settings):
    def run():
        ProgramRunner.task_reconcile_queues(object())
        conn = app_db()
        return {r['id']: r['state'] for r in conn.execute("SELECT id, state FROM media_items")}
    return run


@pytest.mark.parametrize('source', ['content_requester', 'Magnet_Assigner'])
def test_step3_keeps_user_initiated_row_with_collected_twin(app_db, reconcile, source):
    conn = app_db()
    ep = dict(**SHOW, season_number=1, episode_number=1, version='1080p')
    _add(conn, **ep, state='Collected')
    user = _add(conn, **ep, state='Wanted', content_source=source)
    auto = _add(conn, **ep, state='Wanted', content_source='Trakt')
    legacy = _add(conn, **ep, state='Wanted')

    states = reconcile()

    assert states[user] == 'Wanted'
    assert auto not in states
    assert legacy not in states


def test_step2_never_deletes_user_initiated_duplicate(app_db, reconcile):
    conn = app_db()
    ep = dict(**SHOW, season_number=1, episode_number=1, version='1080p')
    auto = _add(conn, **ep, state='Wanted', content_source='Trakt')
    user_a = _add(conn, **ep, state='Wanted', content_source='content_requester')
    user_b = _add(conn, **ep, state='Wanted', content_source='Magnet_Assigner')

    states = reconcile()

    assert states[user_a] == 'Wanted' and states[user_b] == 'Wanted'
    assert auto not in states  # the automated twin is still deduplicated


MOVIE = dict(imdb_id='tt1234567', tmdb_id='111', title='Some Movie', type='movie', version='1080p')


def test_step1_keeps_matching_row_that_holds_the_file(app_db, reconcile):
    conn = app_db()
    holder = _add(conn, **MOVIE, state='Collected', filled_by_file='Some.Movie.mkv',
                  location_on_disk='/m/Some.Movie.mkv', collected_at='2025-01-01 00:00:00')
    checking = _add(conn, **MOVIE, state='Checking', filled_by_file='Some.Movie.mkv')

    states = reconcile()

    assert states == {holder: 'Collected'}
    assert checking not in states
    conn = app_db()
    row = conn.execute("SELECT location_on_disk, collected_at FROM media_items WHERE id=?", (holder,)).fetchone()
    assert row['location_on_disk'] == '/m/Some.Movie.mkv' and row['collected_at'] == '2025-01-01 00:00:00'


def test_step1_both_hold_file_keeps_old_behaviour(app_db, reconcile):
    conn = app_db()
    old = _add(conn, **MOVIE, state='Collected', filled_by_file='Some.Movie.mkv',
               location_on_disk='/m/Some.Movie.mkv', collected_at='2025-01-01 00:00:00')
    checking = _add(conn, **MOVIE, state='Checking', filled_by_file='Some.Movie.mkv',
                    location_on_disk='/m/Some.Movie.mkv', collected_at='2025-01-02 00:00:00')

    states = reconcile()

    assert states == {checking: 'Collected'}
    assert old not in states


def test_step1_pack_sibling_holding_file_is_not_deleted(app_db, reconcile):
    conn = app_db()
    pack = 'Some.Show.S01.mkv'
    show = dict(**SHOW, season_number=1, version='1080p')
    holder = _add(conn, **show, episode_number=2, state='Collected', filled_by_file=pack,
                  location_on_disk='/s/E02.mkv', collected_at='2025-01-01 00:00:00')
    checking = _add(conn, **show, episode_number=1, state='Checking', filled_by_file=pack)

    states = reconcile()

    assert states[holder] == 'Collected'
    assert states[checking] == 'Collected'


def test_step1_stale_file_columns_on_a_wanted_row_do_not_cost_the_checking_row(app_db, reconcile):
    # Review finding: the keep-the-file-holder branch only looked at location_on_disk /
    # collected_at, so a row sent back to Wanted with stale values won and the Checking
    # row (the download that was finishing) was deleted.
    conn = app_db()
    stale = _add(conn, **MOVIE, state='Wanted', filled_by_file='Some.Movie.mkv',
                 location_on_disk='/m/Some.Movie.mkv', collected_at='2025-01-01 00:00:00')
    checking = _add(conn, **MOVIE, state='Checking', filled_by_file='Some.Movie.mkv')

    states = reconcile()

    assert states.get(checking) == 'Collected'
    assert stale not in states


@pytest.mark.parametrize('extra', [{'content_source': 'content_requester'}, {'manual_replace': 1}])
def test_step1_user_replacement_in_checking_is_not_dropped(app_db, reconcile, extra):
    # Review finding: a Replace / re-request that re-grabbed the same filename lost
    # the new Checking row to the old Collected row.
    conn = app_db()
    old = _add(conn, **MOVIE, state='Collected', filled_by_file='Some.Movie.mkv',
               location_on_disk='/m/Some.Movie.mkv', collected_at='2025-01-01 00:00:00')
    new = _add(conn, **MOVIE, state='Checking', filled_by_file='Some.Movie.mkv', **extra)

    states = reconcile()

    assert states.get(new) == 'Collected'
    assert old not in states


def test_step1_file_holder_decision_wins_over_the_promote_path_for_the_same_checking_row(app_db, reconcile):
    # Review finding: one Checking row pairing with a Collected file holder (delete
    # the redundant row) AND with a stale Wanted row (old promote path: promote the
    # Checking row, delete the Wanted one) ended with both the promoted row and the
    # real holder Collected on the same file. The file-holder decision now wins.
    conn = app_db()
    holder = _add(conn, **MOVIE, state='Collected', filled_by_file='Some.Movie.mkv',
                  location_on_disk='/m/Some.Movie.mkv', collected_at='2025-01-01 00:00:00')
    checking = _add(conn, **MOVIE, state='Checking', filled_by_file='Some.Movie.mkv')
    stale = _add(conn, **MOVIE, state='Wanted', filled_by_file='Some.Movie.mkv')

    states = reconcile()

    assert states == {holder: 'Collected'}
    assert checking not in states
    assert stale not in states  # same-version Wanted twin of the Collected holder (Step 3)


def test_step1_file_holder_decision_drops_the_matching_deletes_the_promote_path_caused(app_db, reconcile):
    # The stale row is a user's own re-request, which Step 3 keeps — so only Step 1's
    # promote path could delete it, and that path lost to the file holder.
    conn = app_db()
    holder = _add(conn, **MOVIE, state='Collected', filled_by_file='Some.Movie.mkv',
                  location_on_disk='/m/Some.Movie.mkv', collected_at='2025-01-01 00:00:00')
    checking = _add(conn, **MOVIE, state='Checking', filled_by_file='Some.Movie.mkv')
    user = _add(conn, **MOVIE, state='Wanted', filled_by_file='Some.Movie.mkv',
                content_source='content_requester')

    states = reconcile()

    assert states[holder] == 'Collected'
    assert checking not in states
    assert states[user] == 'Wanted'
