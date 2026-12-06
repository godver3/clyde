"""The one repair action (utilities/repair.py) against the real schema.

A broken file sends its item back to Wanted through the same reset Replace
uses: the old file is kept in replaced_files (so it stays in the library and
the media server until a replacement is collected), the NZB is blocked, the
activity is logged, and the release counts as "waiting" so the mount's next
report of it changes nothing.
"""
import json
import shutil
import sys
import types

import pytest

NZB_ROW = dict(
    imdb_id='tt0903747', title='Breaking Bad', type='episode', season_number=5, episode_number=14,
    state='Collected', version='1080p', filled_by_torrent_id='nzb:job-1',
    filled_by_magnet='https://indexer.example/getnzb/abc123.nzb', nzb_segment_id='seg-1@news',
    filled_by_file='Breaking.Bad.S05E14.1080p.mkv', filled_by_title='Breaking.Bad.S05.1080p',
    location_on_disk='/sym/Breaking Bad/Season 05/Breaking Bad - S05E14 - Ozymandias.mkv',
)
TORRENT_ROW = dict(
    imdb_id='tt0386676', title='The Office (US)', type='episode', season_number=4, episode_number=1,
    state='Collected', version='1080p', filled_by_torrent_id='RDID123',
    filled_by_magnet='magnet:?xt=urn:btih:6643f623b8ef54d91bcc9a64a4c930cb9f46ab73&dn=The.Office',
    filled_by_file='S04E01 Fun Run.mkv', location_on_disk='/sym/The Office/S04E01.mkv',
)


@pytest.fixture
def db(_schema_template, tmp_path, monkeypatch):
    shutil.copy(_schema_template, tmp_path / 'media_items.db')
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    synced = []
    monkeypatch.setitem(sys.modules, 'routes.database_routes._common', types.SimpleNamespace(
        sync_queues_after_rescrape=lambda ids: synced.append(list(ids))))
    blocked = []
    import database.not_wanted_magnets as nwm
    monkeypatch.setattr(nwm, 'add_to_not_wanted_nzb_guid', lambda v: blocked.append(('guid', v)))
    monkeypatch.setattr(nwm, 'add_to_not_wanted_urls', lambda v: blocked.append(('url', v)))
    monkeypatch.setattr(nwm, 'add_to_not_wanted_nzb_segment', lambda v: blocked.append(('segment', v)))
    monkeypatch.setattr(nwm, 'add_to_not_wanted', lambda v, *a, **k: blocked.append(('magnet', v)))
    from database.core import get_db_connection

    class DB:
        def add(self, **row):
            conn = get_db_connection()
            try:
                cur = conn.execute(f"INSERT INTO media_items ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                                   list(row.values()))
                conn.commit()
                return cur.lastrowid
            finally:
                conn.close()

        def row(self, item_id):
            conn = get_db_connection()
            try:
                return dict(conn.execute('SELECT * FROM media_items WHERE id = ?', (item_id,)).fetchone())
            finally:
                conn.close()

        def activity(self):
            conn = get_db_connection()
            try:
                return [dict(r) for r in conn.execute('SELECT * FROM nzb_repair_activity ORDER BY id')]
            finally:
                conn.close()

    out = DB()
    out.synced, out.blocked = synced, blocked
    return out


def test_broken_nzb_goes_back_to_wanted_and_keeps_its_file(db):
    from utilities import repair
    item_id = db.add(**NZB_ROW)
    moved = repair.send_broken_to_wanted([db.row(item_id)], broken_id='job-1', broken_title='Breaking.Bad.S05.1080p',
                                         reason='missing usenet articles', triggered_by='auto_detected')
    assert moved == [item_id]
    row = db.row(item_id)
    assert row['state'] == 'Wanted'
    assert row['filled_by_torrent_id'] is None and row['location_on_disk'] is None
    assert row['excluded_release_id'] == NZB_ROW['filled_by_magnet']
    saved = json.loads(row['replaced_files'])
    assert [s['location_on_disk'] for s in saved] == [NZB_ROW['location_on_disk']]
    assert saved[0]['filled_by_torrent_id'] == 'nzb:job-1'
    assert ('guid', NZB_ROW['filled_by_magnet']) in db.blocked
    assert ('segment', 'seg-1@news') in db.blocked
    assert db.synced == [[item_id]]
    [log] = db.activity()
    assert (log['outcome'], log['item_id'], log['broken_nzb_id']) == ('sent_to_wanted', item_id, 'job-1')
    assert log['replacement_title'] == 'missing usenet articles'


def test_torrent_is_not_blocked_for_good(db):
    from utilities import repair
    item_id = db.add(**TORRENT_ROW)
    repair.send_broken_to_wanted([db.row(item_id)], broken_id='debrid:6643f623', broken_title='The.Office',
                                 reason='file unreadable', triggered_by='debrid_repair')
    assert db.blocked == []  # only skipped on the next scrape (excluded_release_id)
    assert db.row(item_id)['excluded_release_id'] == TORRENT_ROW['filled_by_magnet']


def test_torrent_that_breaks_again_for_the_same_item_is_blocked(db):
    # The first break only skips it once; a later scrape picked the same cached
    # torrent again, it broke again: now it's blocked, so the loop ends.
    from utilities import repair
    item_id = db.add(**TORRENT_ROW)
    repair.send_broken_to_wanted([db.row(item_id)], broken_id='debrid:6643f623b8ef54d91bcc9a64a4c930cb9f46ab73',
                                 broken_title='The.Office', reason='file unreadable', triggered_by='debrid_repair')
    assert db.blocked == []
    from database.core import get_db_connection
    conn = get_db_connection()
    conn.execute("UPDATE media_items SET state = 'Collected', filled_by_magnet = ?, replaced_files = NULL "
                 "WHERE id = ?", (TORRENT_ROW['filled_by_magnet'], item_id))
    conn.commit()
    conn.close()
    repair.send_broken_to_wanted([db.row(item_id)], broken_id='debrid:6643F623B8EF54D91BCC9A64A4C930CB9F46AB73',
                                 broken_title='The.Office', reason='file unreadable', triggered_by='debrid_repair')
    assert db.blocked == [('magnet', '6643f623b8ef54d91bcc9a64a4c930cb9f46ab73')]


def test_other_item_breaking_on_the_same_torrent_does_not_block_it(db):
    from utilities import repair
    first = db.add(**TORRENT_ROW)
    second = db.add(**dict(TORRENT_ROW, episode_number=2, filled_by_file='S04E02.mkv'))
    for item_id in (first, second):
        repair.send_broken_to_wanted([db.row(item_id)], broken_id='debrid:6643f623b8ef54d91bcc9a64a4c930cb9f46ab73',
                                     broken_title='The.Office', reason='file unreadable', triggered_by='debrid_repair')
    assert db.blocked == []


def test_rows_not_in_the_library_are_left_alone(db):
    from utilities import repair
    item_id = db.add(**dict(NZB_ROW, state='Scraping'))
    assert repair.send_broken_to_wanted([db.row(item_id)], broken_id='job-1', broken_title='x',
                                        reason='r', triggered_by='t') == []
    assert db.row(item_id)['state'] == 'Scraping'
    assert db.activity() == []


def test_sent_back_release_is_waiting_for_that_file_only(db):
    from utilities import repair
    item_id = db.add(**NZB_ROW)
    repair.send_broken_to_wanted([db.row(item_id)], broken_id='job-1', broken_title='x',
                                 reason='r', triggered_by='t')
    assert repair.rows_waiting_on('job-1') == [item_id]
    assert repair.rows_waiting_on('nzb:job-1', 'Breaking.Bad.S05E14.1080p.mkv') == [item_id]
    # Another broken file of the same pack is still repaired.
    assert repair.rows_waiting_on('job-1', 'Breaking.Bad.S05E15.1080p.mkv') == []
    assert repair.rows_waiting_on('job-2') == []


def test_debrid_release_is_found_by_its_hash(db):
    from utilities import repair
    item_id = db.add(**TORRENT_ROW)
    repair.send_broken_to_wanted([db.row(item_id)], broken_id='debrid:x', broken_title='x',
                                 reason='r', triggered_by='t')
    assert repair.rows_waiting_on('debrid:6643F623B8EF54D91BCC9A64A4C930CB9F46AB73', 'S04E01 Fun Run.mkv') == [item_id]


def test_collected_replacement_ends_the_wait(db):
    from utilities import repair
    from database.core import get_db_connection
    item_id = db.add(**NZB_ROW)
    repair.send_broken_to_wanted([db.row(item_id)], broken_id='job-1', broken_title='x',
                                 reason='r', triggered_by='t')
    # cleanup_files_replaced_by_move_to_wanted claims the list when the replacement is collected.
    conn = get_db_connection()
    conn.execute("UPDATE media_items SET replaced_files = NULL WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    assert repair.rows_waiting_on('job-1') == []


def test_skips_are_logged_once_a_day(db):
    from utilities import repair
    assert repair.log_once(broken_id='job-9', outcome='ambiguous', broken_nzb_title='Pack', triggered_by='t')
    assert not repair.log_once(broken_id='job-9', outcome='ambiguous', broken_nzb_title='Pack', triggered_by='t')
    assert repair.log_once(broken_id='job-9', outcome='not_found', broken_nzb_title='Pack', triggered_by='t')
    assert [a['outcome'] for a in db.activity()] == ['ambiguous', 'not_found']


def test_log_shows_what_replaced_a_sent_back_item(db):
    from utilities import repair
    from database.core import get_db_connection
    from database.nzb_repair_activity import get_repair_activity, get_repair_stats
    item_id = db.add(**NZB_ROW)
    repair.send_broken_to_wanted([db.row(item_id)], broken_id='job-1', broken_title='x',
                                 reason='r', triggered_by='t')
    [row], total = get_repair_activity()
    assert (total, row['current_item_state']) == (1, 'Wanted')
    assert 'current_replacement_title' not in row
    conn = get_db_connection()
    conn.execute("UPDATE media_items SET state='Collected', filled_by_title='Breaking.Bad.S05.REPACK' WHERE id=?",
                 (item_id,))
    conn.commit()
    conn.close()
    [row], _ = get_repair_activity(source='usenet')
    assert row['current_replacement_title'] == 'Breaking.Bad.S05.REPACK'
    assert get_repair_activity(source='debrid') == ([], 0)
    assert get_repair_stats()['sent_to_wanted'] == 1


def _pack(db, episodes, state='Collected', job='nzb:pack-job'):
    return [db.add(**dict(NZB_ROW, episode_number=e, state=state, filled_by_torrent_id=job,
                          filled_by_file=f'Breaking.Bad.S05E{e:02d}.1080p.mkv',
                          location_on_disk=f'/sym/Breaking Bad/S05E{e:02d}.mkv')) for e in episodes]


class _Usenet:
    def __init__(self):
        self.removed = []

    def remove_nzb(self, info_hash, name):
        self.removed.append(info_hash)
        return True


def test_first_replacement_keeps_the_pack_job_another_waiting_episode_plays(db, monkeypatch):
    """Two episodes of one pack sent back: when the first one's replacement is
    collected, its cleanup must not delete the job the second still plays from."""
    from utilities import repair
    from utilities.deletion_manager import DeletionManager
    import usenet
    e14, e15 = _pack(db, (14, 15))
    for item_id in (e14, e15):
        repair.send_broken_to_wanted([db.row(item_id)], broken_id='pack-job', broken_title='x',
                                     reason='r', triggered_by='t')
    client = _Usenet()
    monkeypatch.setattr(usenet, 'get_usenet_client', lambda: client)
    monkeypatch.setattr(usenet, 'reset_usenet_client', lambda: None)
    old = json.loads(db.row(e14)['replaced_files'])[0]
    manager = DeletionManager(debrid_provider=None)
    manager.delete_single_item(e14, delete_from_debrid=True, delete_from_media_server=False,
                               delete_files=False, delete_symlinks=False, clear_cache=False,
                               skip_database=True, item=dict(old, state='Collected'))
    assert client.removed == []  # e15 is still waiting on pack-job

    # Once e15 has its replacement too (its list claimed), the job goes.
    from database.core import get_db_connection
    conn = get_db_connection()
    conn.execute("UPDATE media_items SET replaced_files = NULL WHERE id IN (?, ?)", (e14, e15))
    conn.commit()
    conn.close()
    manager.delete_single_item(e15, delete_from_debrid=True, delete_from_media_server=False,
                               delete_files=False, delete_symlinks=False, clear_cache=False,
                               skip_database=True, item=dict(old, id=e15, state='Collected'))
    assert client.removed == ['pack-job']


def test_debrid_sibling_count_includes_waiting_items(db):
    from utilities import repair
    from usenet import debrid_repair_engine as eng
    item_id = db.add(**TORRENT_ROW)
    other = db.add(**dict(TORRENT_ROW, episode_number=2, filled_by_file='S04E02.mkv'))
    repair.send_broken_to_wanted([db.row(item_id)], broken_id='debrid:x', broken_title='x',
                                 reason='r', triggered_by='t')
    h = '6643f623b8ef54d91bcc9a64a4c930cb9f46ab73'
    assert eng._torrent_sibling_count(h, 'The.Office', {other}) == 1    # the waiting one
    assert eng._torrent_sibling_count(h, 'The.Office', {item_id}) == 1  # the live one
    assert eng._torrent_sibling_count(h, 'The.Office', {item_id, other}) == 0


def test_usenet_double_episode_file_sends_both_rows_back(db, monkeypatch):
    from usenet import repair_engine
    a = db.add(**dict(NZB_ROW, episode_number=1, filled_by_torrent_id='nzb:dbl',
                      filled_by_file='Show.S01E01E02.mkv', location_on_disk='/sym/S01E01.mkv'))
    b = db.add(**dict(NZB_ROW, episode_number=2, filled_by_torrent_id='nzb:dbl',
                      filled_by_file='Show.S01E01E02.mkv', location_on_disk='/sym/S01E02.mkv'))
    c = db.add(**dict(NZB_ROW, episode_number=3, filled_by_torrent_id='nzb:dbl',
                      filled_by_file='Show.S01E03.mkv', location_on_disk='/sym/S01E03.mkv'))
    rows = repair_engine._with_rows_on_the_same_file([db.row(a)], 'dbl', 'Show.S01E01E02.mkv')
    assert sorted(r['id'] for r in rows) == [a, b]
    assert c not in [r['id'] for r in rows]


class _Debrid:
    def __init__(self):
        self.removed = []

    def remove_torrent(self, torrent_id, removal_reason=''):
        self.removed.append(torrent_id)


def _cleanup(item_id, snapshot, debrid, monkeypatch):
    from utilities.deletion_manager import DeletionManager
    import debrid as debrid_pkg
    monkeypatch.setattr(debrid_pkg, 'provider_for_item', lambda item, default: debrid, raising=False)
    DeletionManager(debrid_provider=debrid).delete_single_item(
        item_id, delete_from_debrid=True, delete_from_media_server=False, delete_files=False,
        delete_symlinks=False, clear_cache=False, skip_database=True, item=snapshot)


@pytest.mark.parametrize('sibling', [
    dict(state='Collected'),                                   # same debrid id
    dict(state='Collected', filled_by_torrent_id='OTHERID'),   # same hash, its own debrid id
    dict(state='Collected', filled_by_torrent_id='OTHERID', filled_by_magnet='',
         debrid_folder_name='The.Office.S04.1080p'),           # same folder, no magnet
    dict(state='Adding'),                                      # still being added
])
def test_replaced_episode_cleanup_keeps_a_debrid_pack_others_play(db, monkeypatch, sibling):
    from utilities import repair
    pack = dict(TORRENT_ROW, debrid_folder_name='The.Office.S04.1080p')
    e1 = db.add(**pack)
    db.add(**dict(pack, episode_number=2, filled_by_file='S04E02.mkv', **sibling))
    repair.send_broken_to_wanted([db.row(e1)], broken_id='debrid:x', broken_title='x', reason='r', triggered_by='t')
    old = json.loads(db.row(e1)['replaced_files'])[0]
    debrid = _Debrid()
    _cleanup(e1, dict(old, state='Collected'), debrid, monkeypatch)
    assert debrid.removed == []


def test_replaced_episode_cleanup_removes_a_pack_nobody_plays(db, monkeypatch):
    from utilities import repair
    pack = dict(TORRENT_ROW, debrid_folder_name='The.Office.S04.1080p')
    e1 = db.add(**pack)
    db.add(**dict(pack, episode_number=2, filled_by_file='S04E02.mkv', state='Collected',
                  filled_by_torrent_id='nzb:elsewhere', filled_by_magnet='https://idx/nzb/1'))  # moved on
    repair.send_broken_to_wanted([db.row(e1)], broken_id='debrid:x', broken_title='x', reason='r', triggered_by='t')
    old = json.loads(db.row(e1)['replaced_files'])[0]
    debrid = _Debrid()
    _cleanup(e1, dict(old, state='Collected'), debrid, monkeypatch)
    assert debrid.removed == ['RDID123']


@pytest.mark.parametrize('on_mount', [True, False])
def test_cleanup_never_deletes_a_file_on_the_mount(db, tmp_path, monkeypatch, on_mount):
    """mounted_file_location can be stale (live: /mnt/zurg/__all__ while files sit on the
    built-in mount elsewhere). A prefix match on it alone let the cleanup delete the old
    file straight off the mount, out of a pack other episodes play."""
    from utilities.deletion_manager import DeletionManager
    mount = tmp_path / 'mnt'
    local = tmp_path / 'downloads'
    folder = (mount if on_mount else local) / 'The.Office.S04.1080p'
    folder.mkdir(parents=True)
    old_file = folder / 'S04E01.mkv'
    old_file.write_bytes(b'x')
    manager = DeletionManager(debrid_provider=None)
    manager.using_symlinks = True
    manager.limited_env = False
    monkeypatch.setattr(manager, '_mount_roots', lambda location: [str(mount)])
    monkeypatch.setattr('utilities.deletion_manager.time.sleep', lambda *_: None, raising=False)
    manager.delete_single_item(
        1, delete_from_debrid=False, delete_from_media_server=False, delete_files=True,
        delete_symlinks=False, clear_cache=False, skip_database=True,
        item=dict(TORRENT_ROW, id=1, original_path_for_symlink=str(old_file),
                  location_on_disk=str(tmp_path / 'sym' / 'S04E01.mkv')))
    assert old_file.exists() is on_mount


OTHER_HASH = 'ffffffffffffffffffffffffffffffffffffffff'


def test_ownership_comes_from_clydes_own_records(db):
    from utilities import repair
    from database.core import get_db_connection
    h = '6643f623b8ef54d91bcc9a64a4c930cb9f46ab73'
    assert not repair.added_by_clyde(h, 'debrid')
    assert repair.added_by_clyde(h, 'debrid', {'broken_files': [{'cli_debrid_id': 5}]})  # registered by Clyde
    conn = get_db_connection()
    conn.execute("INSERT INTO torrent_additions (torrent_hash, trigger_source, rationale, item_data) "
                 "VALUES (?, 'queue_add', 'r', '{}')", (h.upper(),))
    conn.commit()
    conn.close()
    assert repair.added_by_clyde(h, 'debrid')                      # Clyde's addition history
    db.add(**dict(NZB_ROW, state='Blacklisted', filled_by_torrent_id='nzb:old-job'))
    assert repair.added_by_clyde('old-job', 'usenet')               # any state counts
    assert not repair.added_by_clyde('someone-elses-job', 'usenet')
    assert not repair.added_by_clyde(OTHER_HASH, 'debrid')


def test_other_apps_debrid_torrent_is_never_touched(db, monkeypatch):
    from usenet import debrid_repair_engine as eng
    deleted, added = [], []
    monkeypatch.setattr(eng, '_delete_from_climount', lambda *a, **k: deleted.append(a) or True)
    monkeypatch.setattr(eng, '_find_db_items_by_entry_name', lambda *a, **k: [])
    files = [{'file_name': 'Cops.S01E01.mkv', 'reason': 'hoster_unavailable'}]
    assert eng.replace_entry('Cops Seasons 1-10', OTHER_HASH, broken_files=files)['outcome'] == 'not_clyde'
    assert eng.replace_entry('Cops Seasons 1-10', OTHER_HASH, broken_files=None)['outcome'] == 'not_clyde'
    import debrid
    monkeypatch.setattr(debrid, 'get_debrid_provider', lambda: added.append(1))
    assert eng.reinsert_entry('Cops Seasons 1-10', OTHER_HASH, force=True)['outcome'] == 'not_clyde'
    assert (deleted, added) == ([], [])
    assert [a['outcome'] for a in db.activity()] == ['not_clyde']  # once a day


def test_clydes_torrent_nothing_uses_any_more_is_listed_not_deleted(db, monkeypatch):
    from usenet import debrid_repair_engine as eng
    deleted = []
    monkeypatch.setattr(eng, '_delete_from_climount', lambda *a, **k: deleted.append(a) or True)
    monkeypatch.setattr(eng, '_find_db_items_by_entry_name', lambda *a, **k: [])
    from database.core import get_db_connection
    conn = get_db_connection()
    conn.execute("INSERT INTO torrent_additions (torrent_hash, trigger_source, rationale, item_data) "
                 "VALUES (?, 'queue_add', 'r', '{}')", (OTHER_HASH,))
    conn.commit()
    conn.close()
    files = [{'file_name': 'Ted.Lasso.S01E01.mkv', 'reason': 'hoster_unavailable'}]
    assert eng.replace_entry('Ted.Lasso.S01.1080p', OTHER_HASH, broken_files=files)['outcome'] == 'not_found'
    assert eng.replace_entry('Ted.Lasso.S01.1080p', OTHER_HASH, broken_files=None)['outcome'] == 'not_found'
    assert deleted == []


def test_other_apps_nzb_job_is_not_removed_from_the_mount(db, monkeypatch):
    from usenet import repair_engine
    deleted = []
    monkeypatch.setattr(repair_engine, '_delete_from_provider', lambda h, n: deleted.append(h) or True)
    entry = {'entry_name': 'Sonarr.Grab.S01E01', 'info_hash': 'someone-elses-job',
             'failure_reason': 'usenet_segment_missing', 'hash_is_authoritative': True}
    summary = repair_engine._run_repair_inner(triggered_by='scheduled', broken_entries=[entry])
    assert deleted == []
    assert summary['not_clyde'] == 1


def test_only_clydes_releases_are_scanned_counted_and_listed(db, monkeypatch):
    """Built-in mount entries carry a hash/job id; cli_mount's healthy entries only
    a folder name. Other apps' entries are left out of every list."""
    from utilities import repair
    db.add(**dict(TORRENT_ROW, debrid_folder_name='The.Office.S04.1080p', filled_by_torrent_id='K4SDSHEV34C46'))
    db.add(**dict(NZB_ROW, filled_by_torrent_id='nzb:9c3e8489-job', debrid_folder_name='Breaking.Bad.S05.1080p',
                  original_path_for_symlink='/mnt/__all__/Breaking.Bad.S05.REPACK/e14.mkv'))
    idx = repair.clyde_release_index(refresh=True)
    ours = [
        {'protocol': 'torrent', 'entry_name': 'x', 'info_hash': '6643F623B8EF54D91BCC9A64A4C930CB9F46AB73'},
        {'protocol': 'torrent', 'entry_name': 'x', 'job_id': 'rd-K4SDSHEV34C46'},   # built-in debrid job
        {'protocol': 'nzb', 'entry_name': 'x', 'job_id': '9c3e8489-job'},
        {'protocol': '', 'entry_name': 'The.Office.S04.1080p'},                      # cli_mount, name only
        {'protocol': '', 'entry_name': 'Breaking.Bad.S05.REPACK'},                    # folder on the mount
        {'protocol': 'torrent', 'entry_name': 'Pack', 'broken_files': [{'cli_debrid_id': 3}]},
    ]
    theirs = [
        {'protocol': 'torrent', 'entry_name': 'Cops Seasons 1-10', 'info_hash': OTHER_HASH, 'job_id': 'rd-OTHER'},
        {'protocol': 'nzb', 'entry_name': 'Sonarr.Grab.S01E01', 'job_id': 'someone-elses-job'},
        {'protocol': '', 'entry_name': 'Friends.S05E01-24.1080p'},
    ]
    assert all(repair.is_clydes(e, idx) for e in ours)
    assert not any(repair.is_clydes(e, idx) for e in theirs)
    assert repair.only_clydes(ours + theirs) == ours


def test_counts_and_scan_snapshot_leave_other_apps_out(db, monkeypatch):
    from usenet import repair_engine, debrid_repair_engine
    db.add(**dict(TORRENT_ROW, filled_by_torrent_id='K4SDSHEV34C46'))
    db.add(**dict(NZB_ROW, filled_by_torrent_id='nzb:our-job'))
    from utilities import repair
    repair.clyde_release_index(refresh=True)
    listing = [
        {'protocol': 'nzb', 'entry_name': 'Ours.NZB', 'job_id': 'our-job', 'status': 'healthy'},
        {'protocol': 'nzb', 'entry_name': 'Theirs.NZB', 'job_id': 'their-job', 'status': 'unknown'},
        {'protocol': 'torrent', 'entry_name': 'Ours.T', 'job_id': 'rd-K4SDSHEV34C46', 'status': 'broken'},
        {'protocol': 'torrent', 'entry_name': 'Theirs.T', 'info_hash': OTHER_HASH, 'status': 'broken'},
        {'protocol': 'torrent', 'entry_name': 'Theirs.T2', 'info_hash': OTHER_HASH[:-1] + 'e', 'status': 'unknown'},
    ]

    class Client:
        def list_repair_health(self, timeout=60, status=''):
            return [dict(e) for e in listing]
    monkeypatch.setattr(repair_engine, '_client', lambda: Client())
    monkeypatch.setattr(debrid_repair_engine, '_client', lambda: Client())
    monkeypatch.setattr(debrid_repair_engine, '_backend_enabled', lambda: True)
    monkeypatch.setattr(debrid_repair_engine, '_mount_entry_names', lambda c: set())
    assert repair_engine.get_health_summary() == {'healthy': 1}
    assert debrid_repair_engine.get_health_summary() == {'broken': 1}
    assert [e['entry_name'] for e in debrid_repair_engine.fetch_broken_items()] == ['Ours.T']
    assert set(repair_engine._scan_health_snapshot(Client())) == {('nzb', 'Ours.NZB'), ('torrent', 'Ours.T')}


def test_check_pass_checks_only_stale_entries_and_writes_no_nightly_history(db, monkeypatch):
    from usenet import repair_engine
    seen = {}

    def fake_run(self, sources, window_open, *, window_start, between_checks=None):
        seen.update(sources=set(sources), cutoff=window_start, history=self._write_history(lambda: 'row'))
        return True
    monkeypatch.setattr(repair_engine.RollingRepairScan, 'run', fake_run)
    monkeypatch.setattr(repair_engine, '_check_pass_sources', lambda protocols=None: {'nzb': (object(), None)})
    import time
    assert repair_engine.run_check_pass(full=False)
    assert abs(seen['cutoff'] - (time.time() - repair_engine.CHECK_PASS_STALE_SECONDS)) < 5
    assert seen['history'] is None
    repair_engine.run_check_pass(full=True)
    assert abs(seen['cutoff'] - time.time()) < 5


def test_check_pass_per_protocol_queues_behind_a_running_one(monkeypatch):
    """The monthly usenet check must not be lost when it fires during a debrid pass:
    it runs right after, and each pass repairs only the protocol it checked."""
    import threading
    from usenet import repair_engine, debrid_repair_engine
    release = threading.Event()
    checked, repaired = [], []

    def fake_check(full, should_continue, protocols=None):
        checked.append((tuple(protocols), full))
        if len(checked) == 1:
            release.wait(5)
        return True
    monkeypatch.setattr(repair_engine, 'run_check_pass', fake_check)
    monkeypatch.setattr(repair_engine, 'run_repair', lambda triggered_by: repaired.append('nzb') or {})
    monkeypatch.setattr(debrid_repair_engine, 'run_repair', lambda triggered_by: repaired.append('torrent') or {})
    assert repair_engine.start_check_pass(full=False, triggered_by='scheduled', protocols=('torrent',), queue=True)
    # A manual Run Health Scan while busy still says "already running"
    assert not repair_engine.start_check_pass(full=True)
    assert repair_engine.start_check_pass(full=True, triggered_by='scheduled', protocols=('nzb',), queue=True)
    thread = repair_engine._check_pass['thread']
    release.set()
    thread.join(5)
    assert checked == [(('torrent',), False), (('nzb',), True)]
    assert repaired == ['torrent', 'nzb']
    assert not repair_engine.check_pass_running()
    # Next one starts its own thread
    assert repair_engine.start_check_pass(protocols=('nzb',))
    repair_engine._check_pass['thread'].join(5)


def test_active_files_replace_sends_only_the_playing_episode(db, monkeypatch):
    import routes.models as models
    from flask import Flask
    from routes.debrid_manager_routes import debrid_manager_bp
    monkeypatch.setattr(models, 'is_user_system_enabled', lambda: False)
    app = Flask(__name__)
    app.register_blueprint(debrid_manager_bp, url_prefix='/debrid_manager')
    client = app.test_client()
    e14, e15, e16 = _pack(db, (14, 15, 16))
    from database.core import get_db_connection
    conn = get_db_connection()
    conn.execute("UPDATE media_items SET debrid_folder_name = 'Breaking.Bad.S05.1080p'")
    conn.commit()
    conn.close()

    r = client.post('/debrid_manager/api/active_files/delete',
                    json={'entry_name': 'Breaking.Bad.S05.1080p', 'cli_debrid_id': e15})
    assert r.get_json()['success']
    assert [db.row(i)['state'] for i in (e14, e15, e16)] == ['Collected', 'Wanted', 'Collected']

    # The pack's name alone can't say which episode is playing: nothing is sent back.
    r = client.post('/debrid_manager/api/active_files/delete', json={'entry_name': 'Breaking.Bad.S05.1080p'})
    assert r.status_code == 409
    assert [db.row(i)['state'] for i in (e14, e16)] == ['Collected', 'Collected']


def test_repair_manager_broken_list_and_delete_all_not_in_library(db, monkeypatch):
    """A dead extra file in a pack whose episodes play is hidden; a broken file an
    episode plays is shown and never deletable; only leftovers nothing uses are
    deleted by "Delete all not in library"."""
    import routes.models as models
    from flask import Flask
    from routes.debrid_manager_routes import debrid_manager_bp
    from routes.debrid_manager import repair as rp
    from usenet import debrid_repair_engine as eng
    from database.core import get_db_connection
    monkeypatch.setattr(models, 'is_user_system_enabled', lambda: False)
    pack_hash = '6643f623b8ef54d91bcc9a64a4c930cb9f46ab73'
    pack = dict(TORRENT_ROW, debrid_folder_name='The.Office.S04.1080p')
    db.add(**dict(pack, episode_number=1, filled_by_file='S04E01.mkv'))
    db.add(**dict(pack, episode_number=2, filled_by_file='S04E02.mkv'))
    conn = get_db_connection()
    conn.execute("INSERT INTO torrent_additions (torrent_hash, trigger_source, rationale, item_data) "
                 "VALUES (?, 'queue_add', 'r', '{}')", (OTHER_HASH,))  # a Clyde leftover
    conn.commit()
    conn.close()

    def broken(name, h, file_name):
        return {'entry_name': name, 'info_hash': h, 'protocol': 'torrent', 'status': 'broken',
                'failure_reason': 'hoster_unavailable',
                'broken_files': [{'file_name': file_name, 'info_hash': h, 'reason': 'hoster_unavailable'}]}
    listing = [
        broken('The.Office.S04.1080p', pack_hash, 'S04E09.Extras.mkv'),   # nobody plays it; pack works
        broken('The.Office.S04.1080p', pack_hash, 'S04E02.mkv'),          # an episode plays it
        broken('Ted.Lasso.S01.1080p', OTHER_HASH, 'Ted.Lasso.S01E04.mkv'),  # leftover
    ]
    deleted = []

    class Engine:
        @staticmethod
        def fetch_broken_items():
            return [dict(e) for e in listing]

        @staticmethod
        def get_health_summary():
            return {'healthy': 10, 'broken': 2}
    monkeypatch.setattr(rp, '_engines', lambda: [('debrid', Engine)])
    monkeypatch.setattr(eng, '_delete_from_climount', lambda h, name='': deleted.append(h) or True)
    app = Flask(__name__)
    app.register_blueprint(debrid_manager_bp, url_prefix='/debrid_manager')
    client = app.test_client()

    items = client.get('/debrid_manager/api/repairs/broken').get_json()['items']
    assert [(i['entry_name'], i['file_name'] or i['broken_files'][0]['file_name'], i['in_library']) for i in items] == [
        ('The.Office.S04.1080p', 'S04E02.mkv', True),
        ('Ted.Lasso.S01.1080p', 'Ted.Lasso.S01E04.mkv', False),
    ]
    # Same rule in the counts: the pack with the dead extra file isn't counted twice as broken.
    assert client.get('/debrid_manager/api/repairs/summary').get_json()['health']['debrid'] == {'healthy': 10, 'broken': 2}

    # A pack with working episodes is never deleted, even when asked for directly.
    r = client.post('/debrid_manager/api/repairs/delete_unused',
                    json={'protocol': 'debrid', 'entry_name': 'The.Office.S04.1080p', 'info_hash': pack_hash})
    assert r.get_json()['deleted'] == 0 and deleted == []

    r = client.post('/debrid_manager/api/repairs/delete_unused', json={'all': True}).get_json()
    assert r['deleted'] == 1 and deleted == [OTHER_HASH]


def test_junk_broken_files_are_not_shown_or_counted(db, monkeypatch):
    import routes.models as models
    from flask import Flask
    from routes.debrid_manager_routes import debrid_manager_bp
    from routes.debrid_manager import repair as rp
    from usenet import repair_engine
    monkeypatch.setattr(models, 'is_user_system_enabled', lambda: False)
    real = db.add(**dict(NZB_ROW, filled_by_torrent_id='nzb:real-job'))
    junk = db.add(**dict(NZB_ROW, episode_number=18, filled_by_torrent_id='nzb:junk-job',
                         filled_by_file='CSI.S03E18.info.avi', location_on_disk='/sym/csi.avi'))
    monkeypatch.setattr(repair_engine, '_junk_nzb_source_reason',
                        lambda item, loc: 'relative junk (11 MiB)' if item['id'] == junk else None)
    listing = [
        {'entry_name': 'Show.S01.Sample', 'info_hash': 'sample-job', 'file_name': 'sample-show.s01e01.1080p.mkv'},
        {'entry_name': 'CSI.S03E18', 'info_hash': 'junk-job', 'file_name': 'CSI.S03E18.info.avi', 'cli_debrid_id': junk},
        {'entry_name': 'Breaking.Bad.S05', 'info_hash': 'real-job', 'file_name': 'Breaking.Bad.S05E14.1080p.mkv',
         'cli_debrid_id': real},
    ]

    class Engine:
        @staticmethod
        def fetch_broken_items():
            return [dict(e) for e in listing]

        @staticmethod
        def get_health_summary():
            return {'healthy': 5, 'broken': 3}
    monkeypatch.setattr(rp, '_engines', lambda: [('usenet', Engine)])
    app = Flask(__name__)
    app.register_blueprint(debrid_manager_bp, url_prefix='/debrid_manager')
    client = app.test_client()
    items = client.get('/debrid_manager/api/repairs/broken').get_json()['items']
    assert [i['entry_name'] for i in items] == ['Breaking.Bad.S05']
    assert client.get('/debrid_manager/api/repairs/summary').get_json()['health']['usenet'] == {'healthy': 7, 'broken': 1}


def test_clear_log_hides_rows_but_repair_still_remembers(db):
    """Clearing the Repairs page log used to delete the rows repair reads to
    remember a re-add this week or an item that already broke on a torrent."""
    from utilities import repair
    from database.nzb_repair_activity import (clear_repair_activity, get_repair_activity, get_repair_stats,
                                              log_repair_activity)
    item_id = db.add(**TORRENT_ROW)
    torrent = '6643f623b8ef54d91bcc9a64a4c930cb9f46ab73'
    log_repair_activity(broken_nzb_id=f'debrid:{torrent}', outcome='reinserted', triggered_by='debrid_repair')
    repair.send_broken_to_wanted([db.row(item_id)], broken_id=f'debrid:{torrent}', broken_title='The.Office',
                                 reason='file unreadable', triggered_by='debrid_repair')
    assert clear_repair_activity() == 2
    assert get_repair_activity() == ([], 0)
    assert get_repair_stats()['total'] == 0
    assert repair.logged_recently(f'debrid:{torrent}', 'reinserted', hours=7 * 24)
    assert repair._sent_back_before(item_id, torrent)
    # New activity after the clear shows as usual
    log_repair_activity(broken_nzb_id='job-2', outcome='not_found', triggered_by='t')
    assert get_repair_activity()[1] == 1


def test_waiting_rows_that_gave_up_are_logged_once(db, monkeypatch):
    """A row sent back that found nothing and was blacklisted keeps its old file, so
    the release stays "waiting": the repair log says so (once a day), not silence."""
    from utilities import repair
    logged = []
    monkeypatch.setattr(repair, 'rows_waiting_on', lambda *a, **k: [7, 8])
    monkeypatch.setattr(repair, 'log_once', lambda **kw: logged.append(kw) or True)
    db.add(id=7, state='Blacklisted', title='Show', type='episode', season_number=1, episode_number=2)
    db.add(id=8, state='Wanted', title='Show', type='episode', season_number=1, episode_number=3)
    assert repair.note_waiting_given_up('abc', broken_id='debrid:abc', broken_title='Show.S01',
                                        triggered_by='debrid_repair') == 1
    assert logged[0]['outcome'] == 'no_replacement' and logged[0]['item_id'] == 7


def test_cleared_log_shows_a_repeated_skip_again_but_repair_still_remembers(db):
    from utilities import repair
    from database.nzb_repair_activity import clear_repair_activity, log_repair_activity
    log_repair_activity(broken_nzb_id='debrid:abc', outcome='reinserted', triggered_by='debrid_repair')
    log_repair_activity(broken_nzb_id='debrid:abc', outcome='ambiguous', triggered_by='debrid_repair')
    clear_repair_activity()
    assert repair.logged_recently('debrid:abc', 'reinserted', hours=7 * 24)
    assert repair.log_once(broken_id='debrid:abc', outcome='ambiguous', triggered_by='debrid_repair')
    assert not repair.log_once(broken_id='debrid:abc', outcome='ambiguous', triggered_by='debrid_repair')
