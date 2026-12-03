import os

import pytest

import database  # noqa: F401  (app import order)
from music import match, store, worker


@pytest.mark.parametrize('release,artist,album,ok', [
    ('Nine Inch Nails-Ghosts I-IV-2CD-FLAC-2008-REETKEVER', 'Nine Inch Nails', 'Ghosts I–IV', True),
    ('Nine.Inch.Nails-The.Slip.2008.FLAC-AsmoFuscated', 'Nine Inch Nails', 'The Slip', True),
    ('[02/15] "Nine_Inch_Nails-The_Slip-LTD_EDITION-CD-FLAC-2008-GP-FLAC.part1.rar"', 'Nine Inch Nails', 'The Slip', True),
    ('Nine Inch Nails - 2020 - Ghosts V & VI [FLAC]', 'Nine Inch Nails', 'Ghosts I–IV', False),
    ('Nine Inch Nails-Ghosts V-Together [2020] [WEB] [FLAC 24Bit-48kHz]', 'Nine Inch Nails', 'Ghosts', False),
    ('Nine.Inch.Nails.The.Slip.Bonus.2008.DVDrip.x264', 'Nine Inch Nails', 'The Slip', False),
    ('Godspeed You Black Emperor - Slow Riot for Zero Canada -- here is Nine Inch Nails - The Slip', 'Nine Inch Nails',
     'The Slip', False),
    ('Weezer-Weezer-CD-FLAC-1994-GRP', 'Weezer', 'Weezer', True),
    ('Weezer-Pinkerton-CD-FLAC-1996-GRP', 'Weezer', 'Weezer', False),
    ('Beyonce-Lemonade-WEB-2016-GRP', 'Beyoncé', 'Lemonade', True),
])
def test_matches(release, artist, album, ok):
    assert match.matches(release, artist, album) is ok


def test_rank_prefers_quality_and_drops_tiny_and_tried_posts():
    def r(name, mb):
        return {'name': name, 'bytes': mb * 1e6}
    found = [r('A Band-Disc-2008-X', 70), r('A Band-Disc-FLAC-2008-X', 300), r('A Band-Disc-FLAC-2008-Y', 28),
             r('A Band-Disc [2008] [FLAC 24Bit-96kHz]', 1000)]
    assert [x['quality'] for x in match.rank(found, 'A Band', 'Disc', 10)] == ['flac', 'hires', 'mp3']
    assert match.rank(found, 'A Band', 'Disc', 10, 'mp3')[0]['quality'] == 'mp3'
    tried = ['A Band-Disc-FLAC-2008-X|300']
    assert match.rank(found, 'A Band', 'Disc', 10, tried=tried)[0]['quality'] == 'hires'


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    monkeypatch.setattr(worker, 'scan_plex', lambda folder: None)
    return tmp_path


def test_link_and_remove_only_touch_symlinks(db):
    mount, root = db / 'mount', db / 'lib'
    mount.mkdir(), root.mkdir()
    for n in ('01.flac', '02.flac'):
        (mount / n).write_text('x')
    assert store.add('m1', artist='AC/DC', title='Back', year='1980')
    assert not store.add('m1', artist='AC/DC', title='Back')
    real = root / 'AC_DC' / 'Back (1980)' / '02.flac'
    real.parent.mkdir(parents=True)
    real.write_text('mine')
    folder, links = worker.link(store.get('m1'), [str(mount / '01.flac'), str(mount / '02.flac')], str(root))
    assert [os.path.basename(p) for p in links] == ['01.flac']
    store.update('m1', state=store.READY, folder=folder, files=links)
    worker.remove('m1')
    assert store.get('m1') is None and real.read_text() == 'mine' and not os.path.lexists(links[0])
    assert (mount / '01.flac').exists()


def test_safe_name_cannot_leave_the_library():
    assert worker.safe_name('..') == '_' and '/' not in worker.safe_name('../../etc')


def test_pick_songs():
    files = ['/m/01-nin-999999.flac', '/m/02-nin-letting_you.flac', '/m/03-nin-letting_you_go.flac']
    tracks = [{'title': '999,999'}, {'title': 'Letting You'}, {'title': 'Letting You Go'}]
    assert match.pick_songs(files, tracks, ['Letting You']) == [files[1]]
    assert match.pick_songs(files, tracks, ['999,999']) == [files[0]]  # by position
    assert match.pick_songs(files[:2], tracks, ['Other']) is None


class _RD:
    """RealDebridProvider.add_music against a scripted API."""

    def __init__(self, monkeypatch, statuses, files):
        from debrid.real_debrid import client as rd
        self.calls, self.removed, self.added = [], [], []
        p = rd.RealDebridProvider.__new__(rd.RealDebridProvider)
        p._api_key = 'k'
        statuses = iter(statuses)

        def make_request(method, path, key, data=None, **kw):
            self.calls.append((path, data))
            if path == '/torrents/addMagnet':
                return {'id': 'T1'}
            if '/info/' in path:
                return {'status': next(statuses), 'files': files}
            return {}
        monkeypatch.setattr(rd, 'make_request', make_request)
        monkeypatch.setattr(rd.time, 'sleep', lambda s: None)
        monkeypatch.setattr(rd.rd_blocked_hashes, 'is_blocked', lambda h: False)
        monkeypatch.setattr(rd.RealDebridProvider, 'remove_torrent', lambda s, tid, *a, **k: self.removed.append(tid))
        self.result = p.add_music('magnet:?xt=urn:btih:' + 'a' * 40, self.added.append)


_FILES = [{'id': 1, 'path': '/cover.jpg'}, {'id': 2, 'path': '/01.flac'}, {'id': 3, 'path': '/02.FLAC'}]


def test_rd_selects_audio_files_and_keeps_cached(monkeypatch):
    r = _RD(monkeypatch, ['waiting_files_selection', 'downloaded'], _FILES)
    assert r.result == 'T1' and r.removed == [] and r.added == ['T1']
    assert ('/torrents/selectFiles/T1', {'files': '2,3'}) in r.calls


@pytest.mark.parametrize('statuses,files', [(['waiting_files_selection', 'downloading'], _FILES),
                                            (['waiting_files_selection'], _FILES[:1])])
def test_rd_removes_uncached_or_audioless_torrents(monkeypatch, statuses, files):
    r = _RD(monkeypatch, statuses, files)
    assert r.result is None and r.removed == ['T1']


def test_failed_addition_keeps_the_old_release(db, monkeypatch):
    store.add('m1', artist='A', title='B', only=['One'])
    store.update('m1', job_id='old', release_name='Old', files=['/x'], only=['One', 'Two'], before=['One'])
    dropped = []
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: None)
    monkeypatch.setattr(worker, 'search_indexers', lambda a, b: [{'name': 'A-B-FLAC-2008-X', 'bytes': 3e8, 'url': 'u'}])
    monkeypatch.setattr(worker, '_submit', lambda c, m, r: 'new')
    monkeypatch.setattr(worker, '_finish', lambda *a: False)
    monkeypatch.setattr(worker, '_drop', lambda c, job: dropped.append(job))
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'tracks': [], 'min_tracks': 1})
    monkeypatch.setattr('usenet.builtin_client.BuiltinClient.is_enabled', lambda self: True)
    worker._fetch('m1')
    a = store.get('m1')
    assert (a['state'], a['job_id'], a['only']) == (store.READY, 'old', ['One']) and dropped == ['new']
