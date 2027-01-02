"""A broken torrent whose folder on the mount is played by items filled by another
torrent of the same name (1.0.17 report: 222 of 274 skipped as "not added by Clyde",
41 as unclear). The item is found by its path instead of its hash."""
import os

import pytest

from tests.usenet.test_repair_send_to_wanted import db  # noqa: F401  (fixture)

ON_MOUNT = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
CLYDES = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
NAME = 'Bet.S01E03.1080p.WEB.H264-GRP'


@pytest.fixture
def eng(monkeypatch):
    from usenet import debrid_repair_engine as eng
    from utilities import repair
    # The release index is cached for a minute: don't leave this database's for the next test.
    monkeypatch.setattr(repair, '_index', {'at': 0.0, 'value': None})
    eng.deleted, eng.readded, eng.reads = [], [], []
    eng.plays = False
    monkeypatch.setattr(eng, '_delete_from_climount', lambda h, n='': eng.deleted.append(h) or True)
    monkeypatch.setattr(eng, '_readd_torrent', lambda *a: eng.readded.append(a) or {'outcome': 'reinserted'})
    monkeypatch.setattr('usenet.repair_engine._verify_file_readable',
                        lambda p, **k: eng.reads.append(p) or eng.plays)
    monkeypatch.setattr('usenet.repair_engine._junk_nzb_source_reason', lambda *a: None)
    return eng


@pytest.fixture
def add(db, tmp_path):  # noqa: F811
    def _add(episode, folder=NAME, file_name=None, magnet=CLYDES, **extra):
        file_name = file_name or f'{folder}.mkv'
        source = tmp_path / 'mnt' / '__all__' / folder / file_name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b'x')
        link = tmp_path / 'sym' / f'{folder}-{episode}-{extra.get("version", "1080p")}.mkv'
        link.parent.mkdir(exist_ok=True)
        os.symlink(source, link)
        row = dict(imdb_id='tt1', title='Bet', type='episode', season_number=1, episode_number=episode,
                   state='Collected', version='1080p', filled_by_torrent_id=f'RD{episode}',
                   filled_by_magnet=f'magnet:?xt=urn:btih:{magnet}' if magnet else None,
                   filled_by_file=file_name, original_path_for_symlink=str(source), location_on_disk=str(link))
        return db.add(**{**row, **extra})
    return _add


def _broken(*names, reason='empty_download_link'):
    return [{'file_name': n, 'reason': reason, 'info_hash': ON_MOUNT, 'cli_debrid_id': 0} for n in names]


def test_single_episode_under_another_hash_is_sent_back(db, eng, add):  # noqa: F811
    item = add(3)
    res = eng.replace_entry(NAME, ON_MOUNT, broken_files=_broken(f'{NAME}.mkv'))
    assert (res['outcome'], res['item_ids']) == ('sent_to_wanted', [item])
    assert db.row(item)['state'] == 'Wanted' and eng.deleted == []
    # Reported again before the replacement arrives: nothing more happens.
    assert eng.replace_entry(NAME, ON_MOUNT, broken_files=_broken(f'{NAME}.mkv'))['outcome'] == 'waiting'
    assert eng._torrent_sibling_count(ON_MOUNT, NAME, set()) == 1


def test_file_that_still_plays_is_left_alone(db, eng, add):  # noqa: F811
    item = add(3)
    eng.plays = True
    files = _broken(f'{NAME}.mkv')
    assert eng.replace_entry(NAME, ON_MOUNT, broken_files=files)['outcome'] == 'still_plays'
    assert eng.reinsert_entry(NAME, ON_MOUNT, broken_files=files)['outcome'] == 'still_plays'
    assert db.row(item)['state'] == 'Collected' and eng.readded == []


def test_same_hash_needs_no_read(db, eng, add):  # noqa: F811
    item = add(3, magnet=ON_MOUNT)
    assert eng.replace_entry(NAME, ON_MOUNT, broken_files=_broken(f'{NAME}.mkv'))['item_ids'] == [item]
    assert eng.reads == []


def test_missing_mount_is_not_a_dead_file(db, eng, add, tmp_path):  # noqa: F811
    import shutil
    item = add(3)
    shutil.rmtree(tmp_path / 'mnt' / '__all__' / NAME)
    assert eng.replace_entry(NAME, ON_MOUNT, broken_files=_broken(f'{NAME}.mkv'))['outcome'] == 'still_plays'
    (tmp_path / 'mnt' / '__all__' / 'Other.Release').mkdir()  # the mount is there, only this release is gone
    assert eng.replace_entry(NAME, ON_MOUNT, broken_files=_broken(f'{NAME}.mkv'))['item_ids'] == [item]


def test_only_the_broken_episode_of_a_pack_moves(db, eng, add):  # noqa: F811
    pack = 'Bet.S01.1080p'
    ids = [add(n, folder=pack, file_name=f'Bet.S01E0{n}.mkv') for n in (1, 2, 3)]
    res = eng.replace_entry(pack, ON_MOUNT, broken_files=_broken('Bet.S01E02.mkv'))
    assert res['item_ids'] == [ids[1]]
    assert [db.row(i)['state'] for i in ids] == ['Collected', 'Wanted', 'Collected']
    # The folder is in use, so neither repair nor the Delete button may remove it.
    assert eng._delete_torrent_if_unshared(ON_MOUNT, pack, set()) is False
    from routes.debrid_manager import repair as routes
    assert routes._delete_unused('debrid', pack, ON_MOUNT) == (False, 'a library item still uses it')
    assert eng.deleted == []


def test_two_versions_on_one_file_move_together(db, eng, add):  # noqa: F811
    ids = [add(3), add(3, version='2160p')]
    assert sorted(eng.replace_entry(NAME, ON_MOUNT, broken_files=_broken(f'{NAME}.mkv'))['item_ids']) == ids


def test_symlink_that_moved_on_wins_over_the_recorded_path(db, eng, add, tmp_path):  # noqa: F811
    item = add(3)
    link = db.row(item)['location_on_disk']
    os.remove(link)
    os.symlink(tmp_path / 'mnt' / '__all__' / 'Bet.S01E03.PROPER' / 'x.mkv', link)
    res = eng.replace_entry(NAME, ON_MOUNT, broken_files=_broken('another-name.mkv'))
    assert 'item_ids' not in res and db.row(item)['state'] == 'Collected'


def test_usenet_item_in_a_folder_of_that_name_is_not_touched(db, eng, add):  # noqa: F811
    item = add(3, filled_by_torrent_id='nzb:job-1', magnet=None,
               filled_by_file='other.mkv')
    eng.replace_entry(NAME, ON_MOUNT, broken_files=_broken(f'{NAME}.mkv'))
    assert db.row(item)['state'] == 'Collected'


def test_missing_link_torrent_known_by_name_is_readded(db, eng, add):  # noqa: F811
    add(3)
    files = _broken(f'{NAME}.mkv', reason='missing_provider_link')
    assert eng.reinsert_entry(NAME, ON_MOUNT, broken_files=files)['outcome'] == 'reinserted'


def test_listed_release_can_be_deleted_when_nothing_uses_it(db, eng, add):  # noqa: F811
    """Counted as Clyde's by its name, so Delete must accept it too."""
    from routes.debrid_manager import repair as routes
    from utilities import repair
    add(3, state='Wanted', filled_by_title=NAME, location_on_disk=None, original_path_for_symlink=None)
    assert repair.is_clydes({'entry_name': NAME, 'info_hash': ON_MOUNT}, repair.clyde_release_index(refresh=True))
    assert routes._delete_unused('debrid', NAME, ON_MOUNT) == (True, '')
    assert routes._delete_unused('debrid', 'Sonarr.Grab', ON_MOUNT)[0] is False
    assert eng.deleted == [ON_MOUNT]
