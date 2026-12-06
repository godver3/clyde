"""Plex collections for every content source type (database/plex_collections.py)."""
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
from database import plex_collections as pc
from utilities.settings_schema.content_sources import SECTIONS
from utilities.settings_schema.content_source_plex_collection import KEEP_TYPES, MIRROR_TYPES

SCHEMA = SECTIONS['Content Sources']['schema']
LIST_TYPES = ('MDBList', 'Trakt Lists', 'Scrob Lists', 'Floppy Lists', 'Adaptive List')


# ── Which types offer it ──────────────────────────────────────────────────────

def test_every_fetched_type_offers_a_collection():
    for t in SCHEMA:
        want = t not in ('Collected', 'Agregarr')
        assert pc.source_type_supports_collection(t) is want, t


def test_watchlists_and_requests_keep_lists_mirror():
    for t in KEEP_TYPES:
        assert pc.keep_when_removed({'type': t}) is True, t
    for t in MIRROR_TYPES + LIST_TYPES:
        assert pc.keep_when_removed({'type': t}) is False, t


def test_list_types_keep_their_own_sort_choices():
    trakt = SCHEMA['Trakt Lists']['plex_collection']['schema']
    assert 'rank' in trakt['sort_by']['choices']


def test_no_keep_setting_in_any_block():
    for t, fields in SCHEMA.items():
        if 'plex_collection' in fields:
            assert 'keep_when_removed' not in fields['plex_collection']['schema'], t


def test_unknown_type_is_not_supported():
    assert pc.source_type_supports_collection('Nope') is False
    assert pc.keep_when_removed({'type': 'Nope'}) is False


# ── Database helpers ──────────────────────────────────────────────────────────

def _add(conn, imdb, ms, source, state='Collected', typ='movie', tmdb=None, collected_at='2026-12-01 10:00:00', season=None, episode=None):
    conn.execute(
        """INSERT INTO media_items (imdb_id, tmdb_id, title, year, type, state, version,
                                    ms_item_id, content_source, collected_at, season_number, episode_number)
           VALUES (?, ?, ?, 2020, ?, ?, 'Default', ?, ?, ?, ?, ?)""",
        (imdb, tmdb, f'T {imdb}', typ, state, ms, source, collected_at, season, episode))
    conn.commit()


def test_member_keys_list_only(app_db):
    conn = app_db()
    _add(conn, 'tt1', 'r1', 'Other_1')
    _add(conn, 'tt2', 'r2', 'Src_1', state='Wanted')
    _add(conn, 'tt3', 'r3', 'Src_1')
    conn.close()
    assert pc._collected_member_keys('Src_1', [('tt1', None), ('tt2', None)], keep=False) == ['item:r1']
    # keep adds what this source collected, even off the list
    assert pc._collected_member_keys('Src_1', [('tt1', None)], keep=True) == ['item:r1', 'item:r3']
    assert pc._collected_member_keys('Src_1', [], keep=False) == []


def test_member_keys_match_tmdb_and_collapse_episodes(app_db):
    conn = app_db()
    _add(conn, None, 'r5', 'Src_1', tmdb=55)
    _add(conn, 'tt9', 'e1', 'Src_1', typ='episode', season=1, episode=1)
    _add(conn, 'tt9', 'e2', 'Src_1', typ='episode', season=1, episode=2)
    conn.close()
    assert pc._collected_member_keys('Src_1', [(None, '55'), ('tt9', None)]) == ['item:r5', 'show:tt9']


# ── Sync: which items go in ───────────────────────────────────────────────────

def _run_sync(source_data, ordered_pairs):
    added = []
    patches = [
        mock.patch.object(pc, '_get_plex_credentials', return_value=('http://plex', 'tok')),
        mock.patch.object(pc, '_get_machine_id', return_value='m'),
        mock.patch.object(pc, '_get_library_sections', return_value={'1': {'type': 'movie', 'title': 'Movies'}}),
        mock.patch.object(pc, '_get_ratingkey_for_section', return_value='c1'),
        mock.patch.object(pc, '_save_ratingkey_for_section'),
        mock.patch.object(pc, '_rename_collection'),
        mock.patch.object(pc, '_get_section_id_map', return_value={'tt1': 'p1', 'tt2': 'p2', 'tt3': 'p3', 'tt4': 'p4'}),
        mock.patch.object(pc, '_get_collection_items', return_value=['p4']),
        mock.patch.object(pc, '_add_items_to_collection', side_effect=lambda u, t, m, rk, items: added.extend(items)),
        mock.patch.object(pc, '_remove_item_from_collection'),
        mock.patch.object(pc, '_update_source_state'),
        mock.patch.object(pc, '_save_sync_state'),
        mock.patch.object(pc, '_get_source_state', return_value={}),
        mock.patch.object(pc.requests, 'get', side_effect=RuntimeError('no network')),
    ]
    for p in patches:
        p.start()
    try:
        pc.sync_collection_for_source(source_data['id'], source_data, [p[0] for p in ordered_pairs if p[0]], ordered_pairs)
        return added, pc._remove_item_from_collection.call_args_list
    finally:
        for p in reversed(patches):
            p.stop()


@pytest.fixture
def watchlist_db(app_db):
    conn = app_db()
    _add(conn, 'tt1', 'r1', 'My Plex Watchlist_1', collected_at='2026-12-01 10:00:00')
    _add(conn, 'tt2', 'r2', 'My Plex Watchlist_1', collected_at='2026-12-03 10:00:00')  # left the watchlist
    _add(conn, 'tt3', 'r3', 'Other_1')                                              # someone else's, on the list
    _add(conn, 'tt4', 'r4', 'My Plex Watchlist_1', state='Wanted')                  # not collected
    conn.close()


def test_keep_mode_keeps_items_that_left_the_source(watchlist_db):
    src = {'id': 'My Plex Watchlist_1', 'type': 'My Plex Watchlist', 'media_type': 'All',
           'plex_collection': {'enabled': True}}
    added, removed = _run_sync(src, [('tt3', None), ('tt1', None)])
    # list order first, then kept items newest first; tt4 is not collected so it is removed
    assert added == ['p3', 'p1', 'p2']
    assert [c.args[3] for c in removed] == ['p4']


def test_list_source_drops_items_that_left_it(watchlist_db):
    # same rows, but a list type: the collection mirrors the list
    src = {'id': 'My Plex Watchlist_1', 'type': 'MDBList', 'media_type': 'All',
           'plex_collection': {'enabled': True}}
    added, _ = _run_sync(src, [('tt3', None), ('tt1', None)])
    assert added == ['p3', 'p1']


def test_keep_mode_with_an_empty_watchlist(watchlist_db):
    src = {'id': 'My Plex Watchlist_1', 'type': 'My Plex Watchlist', 'media_type': 'All',
           'plex_collection': {'enabled': True}}
    added, _ = _run_sync(src, [])
    assert added == ['p2', 'p1']


# ── Skip check ────────────────────────────────────────────────────────────────

def _check(source_data, ordered_pairs, state, last_fp):
    with mock.patch('utilities.settings.get_all_settings',
                    return_value={'Content Sources': {source_data['id']: source_data}}), \
         mock.patch.object(pc, '_get_source_state', return_value=state), \
         mock.patch.object(pc, '_get_sync_state', return_value={'last_fingerprint': last_fp}), \
         mock.patch.object(pc, 'sync_collection_for_source') as sync:
        pc.check_and_sync_if_needed(source_data['id'], source_data,
                                    [p[0] for p in ordered_pairs if p[0]], ordered_pairs)
    return sync.called


def test_resyncs_when_a_list_item_finishes_collecting(app_db):
    src = {'id': 'MDBList_1', 'type': 'MDBList', 'plex_collection': {'enabled': True}}
    pairs = [('tt1', None), ('tt2', None)]
    state = {'ordered_pairs': [['tt1', None], ['tt2', None]], 'sort_option': 'default', 'sort_how': 'asc'}
    conn = app_db()
    _add(conn, 'tt1', 'r1', 'MDBList_1')
    conn.close()
    fp = pc._compute_fingerprint('MDBList_1', ['tt1', 'tt2'], pc._collected_member_keys('MDBList_1', pairs))
    assert _check(src, pairs, state, fp) is False
    conn = app_db()
    _add(conn, 'tt2', 'r2', 'MDBList_1')
    conn.close()
    assert _check(src, pairs, state, fp) is True


def test_empty_watchlist_does_not_resync_every_run(app_db):
    src = {'id': 'My Plex Watchlist_1', 'type': 'My Plex Watchlist', 'plex_collection': {'enabled': True}}
    conn = app_db()
    _add(conn, 'tt1', 'r1', 'My Plex Watchlist_1')
    conn.close()
    state = {'ordered_pairs': [['tt1', None]], 'sort_option': 'default', 'sort_how': 'asc'}
    pairs = [('tt1', None)]
    fp = pc._compute_fingerprint('My Plex Watchlist_1', ['tt1'], pc._collected_member_keys('My Plex Watchlist_1', pairs, keep=True))
    assert _check(src, [], state, fp) is False


def _check_sync_args(source_data, ordered_pairs, state):
    with mock.patch('utilities.settings.get_all_settings',
                    return_value={'Content Sources': {source_data['id']: source_data}}), \
         mock.patch.object(pc, '_get_source_state', return_value=state), \
         mock.patch.object(pc, '_get_sync_state', return_value={'last_fingerprint': 'stale'}), \
         mock.patch.object(pc, 'sync_collection_for_source') as sync:
        pc.check_and_sync_if_needed(source_data['id'], source_data,
                                    [p[0] for p in ordered_pairs if p[0]], ordered_pairs)
    return sync.call_args


def test_empty_fetch_builds_from_the_last_list_seen(app_db):
    # a failed or fully filtered fetch must not drop items collected through other sources
    src = {'id': 'MDBList_1', 'type': 'MDBList', 'plex_collection': {'enabled': True}}
    state = {'ordered_pairs': [['tt1', None], [None, '55']], 'sort_option': 'default', 'sort_how': 'asc'}
    args = _check_sync_args(src, [], state)
    assert args.args[2] == ['tt1']
    assert args.args[3] == [('tt1', None), (None, '55')]


def test_empty_fetch_without_a_saved_list_still_syncs(app_db):
    src = {'id': 'MDBList_1', 'type': 'MDBList', 'plex_collection': {'enabled': True}}
    args = _check_sync_args(src, [], {})
    assert args.args[3] == []


# ── Upgrading items are in the library too ────────────────────────────────────

def test_upgrading_items_count_as_members(app_db):
    conn = app_db()
    _add(conn, 'tt1', 'r1', 'Src_1', state='Upgrading')
    _add(conn, 'tt2', 'r2', 'Src_1', state='Upgrading')
    conn.close()
    assert pc._collected_member_keys('Src_1', [('tt1', None)], keep=False) == ['item:r1']
    assert pc._collected_member_keys('Src_1', [], keep=True) == ['item:r1', 'item:r2']


def test_item_moving_to_upgrading_does_not_resync(app_db):
    src = {'id': 'MDBList_1', 'type': 'MDBList', 'plex_collection': {'enabled': True}}
    pairs = [('tt1', None)]
    state = {'ordered_pairs': [['tt1', None]], 'sort_option': 'default', 'sort_how': 'asc'}
    conn = app_db()
    _add(conn, 'tt1', 'r1', 'MDBList_1')
    conn.close()
    fp = pc._compute_fingerprint('MDBList_1', ['tt1'], pc._collected_member_keys('MDBList_1', pairs))
    conn = app_db()
    conn.execute("UPDATE media_items SET state = 'Upgrading' WHERE imdb_id = 'tt1'")
    conn.commit()
    conn.close()
    assert _check(src, pairs, state, fp) is False


def test_upgrading_items_go_in_the_collection(app_db):
    conn = app_db()
    _add(conn, 'tt1', 'r1', 'MDBList_1', state='Upgrading')
    _add(conn, 'tt2', 'r2', 'MDBList_1')
    conn.close()
    src = {'id': 'MDBList_1', 'type': 'MDBList', 'media_type': 'All', 'plex_collection': {'enabled': True}}
    added, _ = _run_sync(src, [('tt1', None), ('tt2', None)])
    assert added == ['p1', 'p2']
