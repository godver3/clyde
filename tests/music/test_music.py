import os

import pytest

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
