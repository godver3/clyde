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
        mock.patch.object(pc.requests, 'put', return_value=mock.Mock(status_code=200)),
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


# ── Per-friend collections (Plex Friends Watchlist) ───────────────────────────

FW = 'Plex Friends Watchlist_1'


def test_per_friend_option_only_on_friends_watchlist():
    for t, fields in SCHEMA.items():
        block = fields.get('plex_collection')
        if block:
            assert ('per_friend' in block['schema']) is (t == 'Plex Friends Watchlist'), t
    assert SCHEMA['Plex Friends Watchlist']['plex_collection']['schema']['per_friend']['default'] is False


def test_friend_pairs_give_a_shared_title_to_each_friend():
    items = [
        {'imdb_id': 'tt1', 'content_source_detail': 'Alice', 'watchlisted_by': ['Alice', 'bob']},
        {'imdb_id': 'tt2', 'content_source_detail': 'bob', 'watchlisted_by': ['bob']},
        {'imdb_id': None, 'tmdb_id': '55', 'content_source_detail': 'Alice'},   # older item without the list
        {'imdb_id': 'tt1', 'content_source_detail': 'Alice', 'watchlisted_by': ['Alice']},  # duplicate
        {'imdb_id': None, 'tmdb_id': None, 'watchlisted_by': ['Alice']},          # no id
    ]
    assert pc.friend_pairs_from_items(items) == {
        'Alice': [('tt1', None), (None, '55')],
        'bob': [('tt1', None), ('tt2', None)],
    }


def test_friend_collection_names():
    assert pc._friend_names({}, 'Alice')['collection_name'] == "Alice's Watchlist"
    cfg = pc._friend_names({'collection_name': 'Friends', 'collection_name_movies': 'Films',
                            'collection_name_shows': ''}, 'Alice')
    assert (cfg['collection_name'], cfg['collection_name_movies'], cfg['collection_name_shows']) == \
        ('Friends (Alice)', 'Films (Alice)', '')


def test_friend_source_ids_round_trip():
    sid = pc.friend_source_id(FW, 'Alice')
    assert pc._split_source_id(sid) == (FW, 'Alice')
    assert pc._split_source_id(FW) == (FW, None)


def test_friend_collection_keeps_only_that_friends_items(app_db):
    conn = app_db()
    _add(conn, 'tt1', 'r1', FW)
    _add(conn, 'tt2', 'r2', FW)
    conn.execute("UPDATE media_items SET content_source_detail = 'Alice' WHERE imdb_id = 'tt1'")
    conn.execute("UPDATE media_items SET content_source_detail = 'bob' WHERE imdb_id = 'tt2'")
    conn.commit()
    conn.close()
    alice = pc.friend_source_id(FW, 'alice')   # names match case-insensitively
    assert pc._collected_member_keys(alice, [], keep=True) == ['item:r1']
    assert pc._collected_member_keys(FW, [], keep=True) == ['item:r1', 'item:r2']
    src = {'id': alice, 'type': 'Plex Friends Watchlist', 'media_type': 'All', '_friend': 'alice',
           'plex_collection': {'enabled': True}}
    added, _ = _run_sync(src, [])
    assert added == ['p1']


def test_private_label_goes_on_before_any_item(app_db):
    conn = app_db()
    _add(conn, 'tt1', 'r1', FW)
    conn.close()
    adds_before_label = []
    src = {'id': pc.friend_source_id(FW, 'Alice'), 'type': 'Plex Friends Watchlist', 'media_type': 'All',
           '_friend': 'Alice', '_private_label': 'clyde-rec-42', 'plex_collection': {'enabled': True}}
    # _add_items_to_collection is _run_sync's mock at call time: count its calls when the label goes on
    with mock.patch('database.plex_clyde_recommends.ensure_label',
                    side_effect=lambda *a: adds_before_label.append((a[-1], pc._add_items_to_collection.call_count))):
        added, _ = _run_sync(src, [('tt1', None)])
    assert adds_before_label == [('clyde-rec-42', 0)]
    assert added == ['p1']


def test_label_failure_adds_nothing(app_db):
    conn = app_db()
    _add(conn, 'tt1', 'r1', FW)
    conn.close()
    src = {'id': pc.friend_source_id(FW, 'Alice'), 'type': 'Plex Friends Watchlist', 'media_type': 'All',
           '_friend': 'Alice', '_private_label': 'clyde-rec-42', 'plex_collection': {'enabled': True}}
    with mock.patch('database.plex_clyde_recommends.ensure_label', side_effect=RuntimeError('plex down')):
        added, _ = _run_sync(src, [('tt1', None)])
    assert added == []


def _per_friend(friend_pairs, shared, known=None, protect=(True, []), per_friend=True):
    live = {'type': 'Plex Friends Watchlist', 'display_name': 'Friends',
            'plex_collection': {'enabled': True, 'per_friend': per_friend}}
    saved = {}
    with mock.patch('utilities.settings.get_all_settings', return_value={'Content Sources': {FW: live}}), \
         mock.patch.object(pc, '_get_source_state', return_value={'friend_uids': known or {}}), \
         mock.patch.object(pc, '_update_source_state', side_effect=lambda sid, u: saved.update(u)), \
         mock.patch.object(pc, '_get_plex_credentials', return_value=('http://plex', 'tok')), \
         mock.patch('database.plex_clyde_recommends.fetch_friends', return_value=shared), \
         mock.patch('database.plex_clyde_recommends.protect_private_ids', return_value=protect) as prot, \
         mock.patch.object(pc, 'check_and_sync_if_needed') as sync:
        pc.sync_per_friend(FW, live, friend_pairs)
    return sync.call_args_list, saved, prot


SHARED = [{'id': '42', 'name': 'Alice A', 'username': 'Alice'}, {'id': '7', 'name': 'bob', 'username': 'bob'}]


def test_each_shared_friend_gets_a_private_collection():
    calls, saved, prot = _per_friend({'Alice': [('tt1', None)], 'carol': [('tt2', None)]}, SHARED)
    assert len(calls) == 1                                  # carol isn't shared with the server
    sid, data, ids, pairs = calls[0].args
    assert sid == pc.friend_source_id(FW, 'Alice')
    assert data['_private_label'] == 'clyde-rec-42'
    assert data['plex_collection']['collection_name'] == "Alice's Watchlist"
    assert (ids, pairs) == (['tt1'], [('tt1', None)])
    assert saved == {'friend_uids': {'Alice': '42'}}
    assert prot.call_args.args[0] == ['42']


def test_friends_seen_before_stay_protected():
    calls, saved, prot = _per_friend({'Alice': [('tt1', None)]}, SHARED, known={'bob': '7'})
    assert saved == {'friend_uids': {'bob': '7', 'Alice': '42'}}
    assert sorted(prot.call_args.args[0]) == ['42', '7']
    assert [c.args[0] for c in calls] == [pc.friend_source_id(FW, 'Alice')]


def test_nothing_synced_when_a_user_cant_be_filtered():
    calls, _, _ = _per_friend({'Alice': [('tt1', None)]}, SHARED, protect=(False, ['kid profile']))
    assert calls == []


def test_empty_read_refreshes_known_friends_from_their_saved_lists():
    calls, _, _ = _per_friend({}, SHARED, known={'Alice': '42'})
    assert [(c.args[0], c.args[3]) for c in calls] == [(pc.friend_source_id(FW, 'Alice'), [])]


def test_option_off_does_nothing():
    calls, saved, prot = _per_friend({'Alice': [('tt1', None)]}, SHARED, per_friend=False)
    assert calls == [] and saved == {} and not prot.called


def test_private_friend_uids_reads_every_state_entry(tmp_path, monkeypatch):
    import json
    path = tmp_path / 'plex_collection_state.json'
    monkeypatch.setattr(pc, '_STATE_FILE', str(path))
    assert pc.private_friend_uids() == []
    path.write_text(json.dumps({FW: {'friend_uids': {'Alice': '42', 'bob': '7'}},
                                'Old_1': {'friend_uids': {'Alice': '42'}}, 'MDBList_1': {}}))
    assert sorted(pc.private_friend_uids()) == ['42', '7']
    path.write_text('{broken')
    with pytest.raises(ValueError):
        pc.private_friend_uids()


def test_protect_private_ids_keeps_recommends_users(monkeypatch):
    from database import plex_clyde_recommends as pcr
    from utilities import clyde_recommends as cr
    seen = {}
    monkeypatch.setattr(pc, '_get_plex_credentials', lambda: ('http://plex', 'tok'))
    monkeypatch.setattr(cr, 'load_state', lambda: {})
    monkeypatch.setattr(cr, 'save_state', lambda s: seen.update(saved=True))
    monkeypatch.setattr(cr, 'selected_viewers', lambda: [{'id': 'plex:9', 'source': 'plex'},
                                                          {'id': 'jellyfin:x', 'source': 'jellyfin'}])
    monkeypatch.setattr(pcr, 'fetch_friends', lambda tok: [])
    monkeypatch.setattr(pcr, 'apply_filters', lambda state, tok, friends, ids, msgs: seen.update(ids=ids) or True)
    assert pcr.protect_private_ids(['42', '9']) == (True, [])
    assert seen == {'ids': ['9', '42'], 'saved': True}
