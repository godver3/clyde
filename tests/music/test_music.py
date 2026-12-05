import io
import os
import zipfile
from types import SimpleNamespace

import pytest

import database  # noqa: F401  (app import order)
from music import importer, match, store, worker


@pytest.mark.parametrize('release,artist,album,ok', [
    ('Nine Inch Nails-Ghosts I-IV-2CD-FLAC-2008-REETKEVER', 'Nine Inch Nails', 'Ghosts I–IV', True),
    ('Nine.Inch.Nails-The.Slip.2008.FLAC-AsmoFuscated', 'Nine Inch Nails', 'The Slip', True),
    ('[02/15] "Nine_Inch_Nails-The_Slip-LTD_EDITION-CD-FLAC-2008-GP-FLAC.part1.rar"', 'Nine Inch Nails', 'The Slip', True),
    ('Nine Inch Nails - 2020 - Ghosts V & VI [FLAC]', 'Nine Inch Nails', 'Ghosts I–IV', False),
    ('Nine Inch Nails-Ghosts V-Together [2020] [WEB] [FLAC 24Bit-48kHz]', 'Nine Inch Nails', 'Ghosts', False),
    ('Nine.Inch.Nails.The.Slip.Bonus.2008.DVDrip.x264', 'Nine Inch Nails', 'The Slip', False),
    ('Godspeed You Black Emperor - Slow Riot for Zero Canada -- here is Nine Inch Nails - The Slip', 'Nine Inch Nails',
     'The Slip', False),
    ('Myles Smith - Stargazing-SINGLE-WEB-2024-iDC', 'Myles Smith', 'Stargazing', True),
    ('4 Non Blondes-Bigger Better Faster More-756792112-2-CD-FLAC-1992-2Eleven', '4 Non Blondes', 'Bigger, Better, Faster, More !', True),
    ('[02/15] "4 Non Blondes - 4 Non Blondes - Bigger, Better, Faster, More! (1992) [FLAC].part1.rar"', '4 Non Blondes',
     'Bigger, Better, Faster, More !', True),
    ('Bad Meets Evil Featuring Bruno Mars - Hell: The Sequel (2011) MP3', 'Bad Meets Evil', 'Hell: The Sequel', True),
    ('Bad Meets Evil â€“ Hell The Sequel (Deluxe Edition) (2011) [FLAC', 'Bad Meets Evil', 'Hell: The Sequel', True),
    ('BAD MEETS EVIL - HELL THE SEQUEL (SCREWED)', 'Bad Meets Evil', 'Hell: The Sequel', False),
    ('sub urban - cradles (slowed reverb)', 'Sub Urban', 'Cradles', False),
    ('Marshmello & Bastille - Happier - Single (2018) MP3', 'Marshmello', 'Happier', True),
    ('Ed.Sheeran-Shape.Of.You-B01N308TZ9-WEB-2017-ZzZz', 'Ed Sheeran', 'Shape of You', True),
    ('Ed Sheeran-Divide-Deluxe Edition-CD-FLAC-2017-PERFECT', 'Ed Sheeran', '÷', True),
    ('Ed Sheeran-No.6 Collaborations Project-24BIT-WEB-FLAC-2019-TVRf', 'Ed Sheeran', '÷', False),
    ('Alok And Ava Max - Car Keys Ayla Extended Mix-SINGLE-WEB-2023-FMC', 'Alok', 'Car Keys', False),
    ('(Thrash Metal) [16/44] [WEB] Metallica - Death Magnetic - 2008, FLAC (tracks+.cue), lossless', 'Metallica', 'Death Magnetic', True),
    ('(Electronic-Dance, House) Avicii - Stories - 2015, FLAC, LossLess', 'Avicii', 'Stories', True),
    ('(Rock) VA - The Metallica Blacklist (4 CD) - 2021, MP3', 'Metallica', 'Metallica', False),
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
    monkeypatch.setattr(worker, '_useless', {})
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
    assert match.pick_songs(files, tracks, ['Letting You', '999,999']) == {'Letting You': files[1], '999,999': files[0]}
    assert match.pick_songs(files[:2], tracks, ['Other']) == {}


def test_song_on():
    tracks = [{'title': 'Heroes'}, {'title': 'Sons of the Silent Age'}]
    assert match.song_on(tracks, 'Heroes - 2017 Remaster') == 'Heroes'
    assert match.song_on(tracks, 'Heroes (feat. X)') == 'Heroes' and match.song_on(tracks, 'Blackout') == ''


_APP = ('Track URI,Track Name,Artist URI(s),Artist Name(s),Album URI,Album Name,Album Artist URI(s),Album Artist Name(s),ISRC\n'
        'u,"Song, One",a,"Tyler\\\\, The Creator, Other",b,Igor,c,"Tyler\\\\, The Creator",USQX91901234\n'
        'u,"Song, One",a,"Tyler\\\\, The Creator, Other",b,Igor,c,"Tyler\\\\, The Creator",USQX91901234\n').replace('\\\\', '\\')
_NET = 'Track URI,ISRC,Track Name,Album Name,Artist Name(s)\nu,USQX91901234,Two,Igor,"Tyler, The Creator;Other"\n'


def test_parse_both_exportify_formats_and_zip():
    (name, songs), = importer.parse(b'\xef\xbb\xbf' + _APP.encode(), 'liked_songs.csv').items()
    assert name == 'Liked Songs' and len(songs) == 1
    assert (songs[0]['title'], songs[0]['artist'], songs[0]['album_artist']) == ('Song, One', 'Tyler, The Creator', 'Tyler, The Creator')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('a/road_trip.csv', _NET)
        z.writestr('saved_albums.csv', 'Album Name\nX\n')
    out = importer.parse(buf.getvalue(), 'x.zip')
    assert list(out) == ['Road Trip'] and out['Road Trip'][0]['artist'] == 'Tyler, The Creator'
    with pytest.raises(importer.BadFile):
        importer.parse(b'a,b\n1,2\n', 'x.csv')


def _song(title, **k):
    return {'title': title, 'artist': 'A', 'album': 'B (Deluxe Edition)', 'album_artist': '', 'isrc': '', 'track': 0, 'disc': 0,
            'cover': '', 'year': '2001', **k}


@pytest.fixture
def quiet_import(db, monkeypatch):
    monkeypatch.setattr(importer, 'build_playlist', lambda i: True)
    monkeypatch.setattr(importer, '_from_packs', lambda s: ('', ''))
    monkeypatch.setattr(importer.time, 'sleep', lambda s: None)
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, 'out_of_quota', lambda: False)
    monkeypatch.setattr(worker, 'adopt', lambda *a, **k: None)
    monkeypatch.setattr(importer.catalog, 'details', lambda m: {'artist': 'Other', 'title': 'Other'})
    monkeypatch.setattr(worker, '_useless', {})


def test_import_waits_for_start_searches_directly_and_uses_musicbrainz_as_backup(quiet_import, monkeypatch):
    iid = store.add_import('Liked Songs', [_song('One'), _song('Two'), _song('Gone')])
    assert store.get_import(iid)['state'] == 'matched' and store.get_import(iid)['albums'] == 1
    importer._run(iid)
    assert store.all_albums() == []  # not started
    looked_up = []

    def fetch(aid):  # the direct release has only "One"
        assert aid.startswith(worker.DIRECT)
        store.update(aid, state=store.READY, songs=[['One', '/l/1.flac']])
    monkeypatch.setattr(worker, 'fetch_now', fetch)
    monkeypatch.setattr(importer, '_find_album', lambda s: looked_up.append(s['title']) or (('m1', 'Two') if s['title'] == 'Two' else ('', '')))
    monkeypatch.setattr(importer, '_add', lambda mbid, titles: {'Two'})
    store.set_import(iid, state='fetching')
    importer._run(iid)
    songs = {s['title']: (s['state'], s['mbid']) for s in store.import_songs(iid)}
    assert looked_up == ['Two', 'Gone'] and store.get_import(iid)['state'] == 'done'
    assert songs['One'][0] == 'ready' and songs['Two'] == ('ready', 'm1') and songs['Gone'][0] == 'failed'


def test_old_import_keeps_its_matches(quiet_import, monkeypatch):
    iid = store.add_import('Old', [_song('One'), _song('Two')])
    store.set_songs(iid, [0], 'matched', 'm1', 'One')
    store.set_songs(iid, [1], 'new')
    store.set_import(iid, state='matching')
    importer._run(iid)
    assert store.get_import(iid)['state'] == 'matched' and store.get_import(iid)['counts'] == {'matched': 2}
    added = []
    monkeypatch.setattr(importer, '_direct', lambda songs: {s['pos']: ('x-1', s['title']) for s in songs if s['title'] == 'Two'})
    monkeypatch.setattr(importer, '_find_album', lambda s: 1 / 0)  # already matched: not looked up again
    monkeypatch.setattr(importer, '_add', lambda mbid, titles: added.append(mbid) or set(titles))
    store.set_import(iid, state='fetching')
    importer._run(iid)
    assert added == ['m1'] and store.get_import(iid)['counts'] == {'ready': 2}


def test_pick_exact_never_takes_another_song():
    files = ['/m/01 - Here We Go.flac', '/m/02 - Go (Live).flac', '/m/03 - A - Stay.flac', '/m/04 - Heroes.flac']
    assert match.pick_exact(files, [{'title': 'Go'}], 'A B') == {}
    got = match.pick_exact(files, [{'title': 'Stay (feat. C)'}, {'title': 'Heroes - 2017 Remaster'}], 'A B')
    assert got == {'Stay (feat. C)': files[2], 'Heroes - 2017 Remaster': files[3]}
    scene = ['/m/101-ab-one-grp.mp3', '/m/102-ab-two-grp.mp3', '/m/103-ab-two_more-grp.mp3']
    assert match.pick_exact(scene, [{'title': 'Two'}], 'Artist Album') == {'Two': scene[1]}
    bare = ['/m/Track 01.flac', '/m/Track 02.flac', '/m/Track 03.flac']
    assert match.pick_exact(bare, [{'title': 'X', 'n': 2}], 'A B') == {'X': bare[1]}
    assert match.pick_exact(files, [{'title': 'X', 'n': 1}], 'A B') == {}  # the name says it is another song


def test_the_mounts_other_suffix_is_ignored():
    files = ['/m/01 - Intro-other.flac', '/m/02 - Song.flac']
    assert match.pick_songs(files, [], ['Intro']) == {'Intro': files[0]} == match.pick_exact(files, [{'title': 'Intro'}], '')


def test_plain():
    assert match.plain('Silver Side Up (Deluxe Edition)') == 'Silver Side Up' and match.plain('Song - EP') == 'Song'
    assert match.plain('Go (Live)') == 'Go (Live)' and match.plain('Go - X Remix') == 'Go - X Remix'


def test_second_source_is_searched_only_when_the_first_fails(db, monkeypatch):
    asked = []
    r = {'name': 'A-B-FLAC-2008-X', 'bytes': 3e8, 'url': 'u'}
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: object())
    monkeypatch.setattr(worker, 'settings', lambda: {'source': 'debrid', 'quality': 'flac', 'library_path': '/l'})
    for name in ('search_torrents', 'search_indexers'):
        def search(a, b, name=name):
            asked.append(name)
            return [r] if name == 'search_torrents' or not good else []
        search.__name__ = name
        monkeypatch.setattr(worker, name, search)
    monkeypatch.setattr(worker, '_submit', lambda c, m, rel: 'job')
    monkeypatch.setattr(worker, '_drop', lambda c, job: None)
    monkeypatch.setattr(worker, '_finish', lambda *a: good)
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'tracks': [], 'min_tracks': 1})
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: True))
    for good, want in ((True, ['search_torrents']), (False, ['search_torrents', 'search_indexers'])):
        asked.clear()
        store.delete('m1')
        store.add('m1', artist='A', title='B')
        worker._fetch('m1')
        assert asked == want


def test_forget_in_plex_deletes_only_gone_tracks_of_this_album(tmp_path, monkeypatch):
    from types import SimpleNamespace as N
    there = tmp_path / 'there.flac'
    there.write_text('x')
    deleted = []

    def track(*files):
        return N(media=[N(parts=[N(file=f) for f in files])], delete=lambda: deleted.append(files))
    gone, other = str(tmp_path / 'gone.flac'), str(tmp_path / 'other.flac')
    monkeypatch.setattr(worker, 'plex_configured', lambda: True)
    monkeypatch.setattr(worker, 'plex_tracks', lambda root: (None, [track(gone), track(str(there)), track(other), track(gone, other)]))
    worker.forget_in_plex({gone, str(there)})
    assert deleted == [(gone,)]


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


def test_rd_keeps_a_disc_images_cue_sheet(monkeypatch):
    files = [{'id': 1, 'path': '/Album.flac'}, {'id': 2, 'path': '/Album.cue'}, {'id': 3, 'path': '/Album.log'}]
    r = _RD(monkeypatch, ['waiting_files_selection', 'downloaded'], files)
    assert ('/torrents/selectFiles/T1', {'files': '1,2'}) in r.calls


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
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: True))
    worker._fetch('m1')
    a = store.get('m1')
    assert (a['state'], a['job_id'], a['only']) == (store.READY, 'old', ['One']) and dropped == ['new']


def test_link_library_adds_the_folder_only_when_missing(monkeypatch):
    from types import SimpleNamespace as N
    added = []
    s = N(key=7, title='Music', locations=['/m/Music'], addLocations=added.append)
    monkeypatch.setattr(worker, 'plex_sections', lambda: (object(), [s]))
    assert worker.link_library('7', '/m/Music') == '7' and added == []
    assert worker.link_library('7', '/m/Music2') == '7' and added == ['/m/Music2']
    with pytest.raises(ValueError):
        worker.link_library('8', '/m/Music')


def test_artist_pages_and_groups(monkeypatch):
    from music import catalog
    calls = []

    def mb(path, **params):
        calls.append((path, params.get('offset')))
        if path.startswith('artist/'):
            return {'name': 'A', 'type': 'Group', 'area': {'name': 'X'}, 'life-span': {'begin': '1988-01'}}
        n = params['offset']
        return {'release-group-count': 101, 'release-groups': [
            {'id': f'g{n}', 'title': 'T', 'primary-type': 'Album', 'first-release-date': f'200{n // 100}',
             'secondary-types': ['Live'] if n else [], 'artist-credit': [{'name': 'A', 'artist': {'id': 'a1'}}]}]}
    monkeypatch.setattr(catalog, '_mb', mb)
    catalog._cache.clear()
    a = catalog.artist('a1')
    assert a['about'] == 'Group · X · 1988' and calls == [('artist/a1', None), ('release-group', 0), ('release-group', 100)]
    assert [(x['mbid'], x['group'], x['artist_mbid']) for x in a['albums']] == [('g100', 'other', 'a1'), ('g0', 'album', 'a1')]


def test_adopt_turns_the_import_album_into_the_musicbrainz_one(db):
    store.add('x-1', artist='A', title='B (Deluxe Edition)', only=['One - 2017 Remaster'])
    store.update('x-1', state=store.READY, tracks=[{'title': 'One - 2017 Remaster'}], songs=[['One - 2017 Remaster', '/l/1.flac']])
    iid = store.add_import('L', [_song('One - 2017 Remaster')])
    store.set_songs(iid, [0], 'ready', 'x-1', 'One - 2017 Remaster')
    info = {'artist': 'A', 'title': 'B', 'year': '2001', 'cover': '', 'kind': 'Album', 'tracks': [{'title': 'One'}, {'title': 'Two'}]}
    worker._active.add('x-1')
    with pytest.raises(RuntimeError):
        worker.adopt('m1', info)
    worker._active.discard('x-1')
    worker.adopt('m1', info)
    (a,), (s,) = store.all_albums(), store.import_songs(iid)
    assert (a['mbid'], a['only'], a['songs']) == ('m1', ['One'], [['One', '/l/1.flac']]) and (s['mbid'], s['song']) == ('m1', 'One')
    assert 'x-1' not in worker._active


def test_discover_lists_survive_restarts_and_refresh_in_the_background(db, monkeypatch):
    import threading
    from music import catalog
    monkeypatch.setattr(catalog, '_kept', None)

    def settle():
        for t in threading.enumerate():
            if t.name == 'music-discover':
                t.join(5)
    assert catalog._listed('k', 60, lambda: ['slow'], quick=lambda: ['quick']) == ['quick']
    settle()
    assert catalog._listed('k', 60, lambda: 1 / 0) == ['slow']
    monkeypatch.setattr(catalog, '_kept', None)  # a restart
    assert catalog._listed('k', 60, lambda: 1 / 0) == ['slow']
    assert catalog._listed('k', -1, lambda: 1 / 0) == ['slow']  # old, and the source is down
    settle()
    assert catalog._listed('k', -1, lambda: ['new']) == ['slow']
    settle()
    assert catalog._listed('k', 60, lambda: 1 / 0) == ['new'] and not catalog._refreshing


def test_failed_import_albums_do_not_stay_in_the_library(db, monkeypatch):
    monkeypatch.setattr(importer.catalog, 'details', lambda m: {'artist': 'A', 'title': 'B', 'year': '', 'kind': '', 'cover': ''})
    monkeypatch.setattr(worker, 'fetch_now', lambda m: store.update(m, state=store.FAILED))
    assert importer._add('m1', ['One']) == set() and store.all_albums() == []


def test_the_plain_version_wins_over_live_and_remixes():
    files = ['/m/05 - Far Away.flac', '/m/13 - Far Away (Live).flac', '/m/14 - Far Away (Remix).flac', '/m/06 Godzilla (feat. Juice WRLD).flac',
             '/m/mp3/05 - Far Away.mp3']
    got = match.pick_songs(files, [], ['Far Away', 'Godzilla'])
    assert got == {'Far Away': files[0], 'Godzilla': files[3]}
    assert match.pick_exact(files, [{'title': 'Far Away'}], '') == {'Far Away': files[0]}


def test_bad_flacs_leave_tries_for_mp3(db, monkeypatch):
    found = [{'name': f'A-B-FLAC-2008-X{n}', 'bytes': 3e8, 'url': 'u'} for n in range(9)] + [{'name': 'A-B-2008-Y', 'bytes': 8e7, 'url': 'u'}]
    tried = []
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: None)
    monkeypatch.setattr(worker, 'search_indexers', lambda a, b: found)
    worker.search_indexers.__name__ = 'search_indexers'
    monkeypatch.setattr(worker, '_submit', lambda c, m, r: tried.append(r['quality']) or '')
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'tracks': [], 'min_tracks': 1})
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: True))
    for fallback, want in ((True, ['flac'] * 3 + ['mp3']), (False, ['flac'] * 3)):
        monkeypatch.setattr(worker, 'settings', lambda: {'source': 'usenet', 'quality': 'flac', 'library_path': '/l', 'fallback': fallback})
        tried.clear()
        worker.forget_skips()
        store.delete('m1')
        store.add('m1', artist='A', title='B')
        worker._fetch('m1')
        assert tried == want


def test_log_lines_and_share(tmp_path, monkeypatch):
    import gzip
    from routes import log_viewer_routes, music_routes
    monkeypatch.setenv('USER_LOGS', str(tmp_path))
    (tmp_path / 'music.log.1').write_text('1 | INFO | [a] old\n')
    (tmp_path / 'music.log').write_text('2 | WARNING | [a] https://x/api?apikey=0123456789abcdef0123456789abcdef\n3 | INFO | [a] new\n')
    assert [x[0] for x in music_routes._log_lines(10)] == ['1', '2', '3'] and music_routes._log_lines(1)[0][0] == '3'
    assert [x[0] for x in music_routes._log_lines(10, 'WARNING')] == ['2']
    sent = []
    monkeypatch.setattr(log_viewer_routes, 'upload_to_paste_cnet', lambda data, *a, **k: sent.append(gzip.decompress(data).decode()) or 'https://paste/x')
    log_viewer_routes.upload_tasks['t'] = {}
    music_routes._upload_log('t')
    assert log_viewer_routes.upload_tasks.pop('t')['url'] == 'https://paste/x'
    assert 'old' in sent[0] and '0123456789abcdef' not in sent[0]


def test_interrupted_work_resumes_only_when_music_is_used(db, monkeypatch):
    from routes import music_routes
    calls, on = [], [True]
    monkeypatch.setattr(worker, 'resume', lambda: calls.append(1))
    monkeypatch.setattr(worker, 'enabled', lambda: on[0])
    music_routes._resume()
    assert calls == [] and not os.path.exists(store._path())  # no database made for people who do not use music
    store.all_albums()
    music_routes._resume()
    on[0] = False
    music_routes._resume()
    assert calls == [1]


_MB = '5990b23f-6412-3eaf-989c-a4831f4f95f7'


@pytest.fixture
def seerr_on(db, monkeypatch):
    from music import seerr
    conf = {'Overseerr_1': {'enabled': True, 'music_requests': True, 'url': 'http://s', 'api_key': 'k', 'allowed_requesters': ['Ann']}}
    started = []
    monkeypatch.setattr(worker, 'enabled', lambda: True)
    monkeypatch.setattr(seerr, 'get_setting', lambda s, *a: conf)
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, 'start', started.append)
    monkeypatch.setattr(seerr.catalog, 'details', lambda m: {'artist': 'A', 'title': 'B', 'year': '', 'kind': '', 'cover': '', 'tracks': []})

    def settle():
        for t in __import__('threading').enumerate():
            if t.name == 'music-seerr':
                t.join(5)
        return started
    return seerr, conf, settle


def test_seerr_webhook_takes_approved_album_requests_once(seerr_on):
    seerr, conf, settle = seerr_on

    def hook(kind='MEDIA_AUTO_APPROVED', user='Ann', rid='7'):
        seerr.webhook({'notification_type': kind, 'media': {'media_type': 'music', 'mbId': _MB}, 'request': {'request_id': rid, 'requestedBy_username': user}})
        return len(settle())
    assert hook('MEDIA_PENDING') == 0 and hook(user='Bob') == 0
    assert hook() == 1 and hook() == 1  # the same request again
    worker.remove(_MB)
    assert hook() == 1 and hook(rid='8') == 2  # removed stays removed until a new request
    conf['Overseerr_1']['music_requests'] = False
    assert hook(rid='9') == 2


def test_seerr_source_run_takes_music_only_when_switched_on(seerr_on, monkeypatch):
    seerr, conf, settle = seerr_on
    from content_checkers import overseerr
    rows = [{'id': 7, 'media': {'mediaType': 'music', 'mbId': _MB}, 'requestedBy': {'displayName': 'Ann'}},
            {'id': 8, 'media': {'mediaType': 'movie', 'tmdbId': 5}, 'requestedBy': {'displayName': 'Ann'}}]
    monkeypatch.setattr(overseerr, 'get_all_settings', lambda: {'Content Sources': conf})
    monkeypatch.setattr(overseerr, 'fetch_overseerr_wanted_content', lambda *a: rows)
    monkeypatch.setattr(overseerr, '_clear_overseerr_auth_failure', lambda *a: None)
    for on, want in ((False, 0), (True, 1), (True, 1)):
        conf['Overseerr_1']['music_requests'] = on
        ((items, _),) = overseerr.get_wanted_from_overseerr({'Default': True}, 'Overseerr_1')
        assert [i['tmdb_id'] for i in items] == [5] and len(settle()) == want


def test_cli_mount_finds_the_audio_of_usenet_and_debrid_jobs(tmp_path, monkeypatch):
    from music import mounts
    for d, f in (('Artist.Album-GRP', '01.flac'), ('Torrent Name', 'CD1/01.mp3')):
        os.makedirs(os.path.dirname(tmp_path / d / f))
        (tmp_path / d / f).write_text('x')
    (tmp_path / 'Artist.Album-GRP' / 'cover.jpg').write_text('x')
    m = mounts.CliMount.__new__(mounts.CliMount)
    m.since = {}
    state = {'state': 'downloading'}
    m.client = SimpleNamespace(get_job_status=lambda job: state, _call=lambda *a, **k: (200, {'allowed_file_types': ['mkv']}))
    monkeypatch.setattr(mounts, 'get_setting', lambda s, k=None, d=None: str(tmp_path) if k == 'original_files_path' else d)
    monkeypatch.setattr(mounts, '_torrent', lambda job: (SimpleNamespace(mount_files=lambda i: ('Torrent Name.zip', [])), '1') if job == 'rd-1' else (None, ''))
    assert m.files('j', 'Artist Album-GRP') == (mounts.WAITING, [])
    state.update(state='unknown', name='')  # cli_mount's pausedUP
    assert m.files('j', 'Artist Album-GRP') == (mounts.READY, [str(tmp_path / 'Artist.Album-GRP' / '01.flac')])
    assert m.files('rd-1') == (mounts.READY, [str(tmp_path / 'Torrent Name' / 'CD1' / '01.mp3')])
    assert m.files('j', '..') == (mounts.WAITING, []) and 'hides audio' in m.problem()
    (tmp_path / 'Only.Rar').mkdir()
    (tmp_path / 'Only.Rar' / 'a.rar').write_text('x')
    assert m.files('k', 'Only.Rar')[0] == mounts.WAITING
    m.since['k'] -= 20
    assert m.files('k', 'Only.Rar')[0] == mounts.GONE and m.files('l', 'missing')[0] == mounts.WAITING
    state['state'] = 'failed'
    assert m.files('j', 'x')[0] == mounts.GONE


def test_music_switch(db, monkeypatch):
    from flask import Flask
    from routes import music_routes
    conf = {}
    monkeypatch.setattr(worker, 'get_setting', lambda s, k=None, d=None: conf.get(k, d))
    app = Flask('t')
    app.register_blueprint(music_routes.music_bp, url_prefix='/music')
    assert not worker.enabled() and app.test_client().get('/music/api/imports').status_code == 404 and 'switched off' in worker.unavailable()
    conf['library_path'] = '/m'
    assert worker.enabled()  # set up before the switch existed
    conf['enabled'] = False
    assert not worker.enabled()


def test_clyde_as_lidarr(db, monkeypatch):
    from flask import Flask
    from routes import lidarr_routes as lr
    conf, started = {'lidarr_key': 'k'}, []
    monkeypatch.setattr(lr, 'get_setting', lambda s, k, d=None: conf.get(k, d))
    monkeypatch.setattr(worker, 'enabled', lambda: conf.get('on', True))
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, 'start', started.append)
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'mbid': m, 'artist': 'A', 'artist_mbid': 'a1', 'title': 'B', 'year': '2008', 'kind': 'Album / Live',
                                                              'cover': 'https://c', 'tracks': [{'title': 'One'}, {'title': 'Two'}]})
    app = Flask('t')
    app.register_blueprint(lr.lidarr_bp, url_prefix='/lidarr')

    def call(path, method='GET', key='k', **kw):
        r = app.test_client().open('/lidarr/api/v1' + path, method=method, headers={'X-Api-Key': key}, **kw)
        return r.status_code, r.get_json()
    assert call('/album', key='x')[0] == call('/album', key='')[0] == 401
    conf['on'] = False
    assert call('/album')[0] == 401
    conf['on'] = True
    assert call('/system/status')[1]['appName'] == 'Lidarr' and call('/metadataProfile')[1][0]['id'] == 1
    (found,) = call('/search?term=lidarr:' + _MB)[1]
    assert found['album']['foreignAlbumId'] == _MB and found['album']['artist']['foreignArtistId'] == 'a1' and found['album']['secondaryTypes'] == ['Live']
    assert call('/album?foreignAlbumId=' + _MB)[1] == [] and call('/album', 'POST', json={'foreignAlbumId': 'nope'})[0] == 400
    code, album = call('/album', 'POST', json={'foreignAlbumId': _MB, 'monitored': True})
    assert code == 201 and started == [_MB] and album['monitored'] and album['statistics']['trackFileCount'] == 0
    store.update(_MB, state=store.READY, files=['/1', '/2'], tracks=[{'title': 'One'}, {'title': 'Two'}], songs=[['One', '/1']])
    (mine,) = call('/album')[1]
    assert mine['statistics']['trackFileCount'] == mine['statistics']['totalTrackCount'] == 2
    store.update(_MB, only=['One'], files=['/1'])
    part = call(f"/album/{mine['id']}")[1]
    assert not part['monitored'] and part['statistics']['trackFileCount'] < part['statistics']['totalTrackCount']
    assert call(f"/album/{mine['id']}", 'PUT', json={'monitored': True})[0] == 201 and started == [_MB, _MB] and store.get(_MB)['only'] == []
    assert call('/album/5')[0] == 404 and call('/nothing')[0] == 404


def test_songs_show_as_playing_only_with_music_on(db, monkeypatch):
    from utilities import mount_now_playing as np
    target = db / 'mnt' / '__all__' / 'Rel-FLAC' / '01.flac'
    target.parent.mkdir(parents=True)
    target.write_text('x')
    link = db / 'lib' / '01.flac'
    link.parent.mkdir()
    link.symlink_to(target)
    other = db / 'own.flac'
    other.write_text('x')
    store.add('m1', artist='A', title='B')
    store.update('m1', state=store.READY, job_id='rd-9', files=[str(link)])
    monkeypatch.setattr(worker.mounts, '_torrent', lambda job: (object(), '9') if job.startswith('rd-') else (None, ''))

    def session(path, title):
        return {'sessionKey': '5', 'type': 'track', 'title': title, 'grandparentTitle': 'A', 'parentTitle': 'B', 'duration': 200, 'viewOffset': 50,
                'Media': [{'Part': [{'file': str(path)}]}]}
    both = [session(link, 'One'), session(other, 'Mine')]
    assert np.now_playing(both, [], str(db / 'mnt')) == []
    (row,) = np.now_playing(both, [], str(db / 'mnt'), music=True)
    assert (row['title'], row['subtitle'], row['protocol'], row['source'], row['progress']) == ('One', 'A · B', 'debrid', 'Rel-FLAC', 25.0)
    assert row['music'] and row['buffered'] and not np.has_remembered()


def test_pick_tagged_uses_title_and_length():
    p = [{'file': 'a.flac', 'title': 'Levels', 'ms': 337000}, {'file': 'b.flac', 'title': 'Levels (Radio Edit)', 'ms': 199000},
         {'file': 'c.flac', 'title': 'Blue (Da Ba Dee)', 'ms': 284000}, {'file': 'd.mp3', 'title': 'Cooler Than Me', 'ms': 213000},
         {'file': 'e.flac', 'title': 'Demons', 'ms': 177000}]

    def pick(title, ms=0):
        return match.pick_tagged(p, [{'title': title, 'ms': ms}]).get(title)
    assert pick('Levels - Radio Edit', 199900) == 'b.flac' and pick('Levels', 338000) == 'a.flac'
    assert pick('Cooler Than Me - Single Mix', 213900) == 'd.mp3' and pick('Cooler Than Me - Single Mix', 250000) is None
    assert pick('Demons - Live London Sessions', 240000) is None and pick('Demons') == 'e.flac' and pick('Demons', 240000) is None


def test_pick_tagged_takes_the_flac_when_it_is_also_an_mp3():
    p = [{'file': 'a.flac', 'title': 'Cradles', 'ms': 210000}, {'file': 'a.mp3', 'title': 'Cradles', 'ms': 210000}]
    for ms in (0, 210500):
        assert match.pick_tagged(p, [{'title': 'Cradles', 'ms': ms}]) == {'Cradles': 'a.flac'}


def test_pick_tagged_forgives_spelling_only_with_the_right_length():
    p = [{'file': 'a', 'title': 'Ooh Aah', 'ms': 252000}, {'file': 'b', 'title': 'Runnin', 'ms': 240000}]
    assert match.pick_tagged(p, [{'title': 'Ooh Ahh (My Life Be Like) [feat. Tobymac]', 'ms': 251000}]) != {}
    for ms in (0, 270000):
        assert match.pick_tagged(p, [{'title': 'Ooh Ahh', 'ms': ms}]) == {}
    assert match.plain('Artist - Song ft X', file_name=True) == 'Artist - Song ft X' and match.plain('Song - feat. X') == 'Song'
    assert match.plain('Nas - Deluxe Love', file_name=True) == 'Nas - Deluxe Love' and match.plain('A - S - 2017 Remaster', file_name=True) == 'A - S'
    assert match.plain('Song - Deluxe Edition') == 'Song'


def test_verify_drops_another_version_and_looks_inside_the_files(monkeypatch):
    tags = {'/1.flac': ('Song', 400000), '/2.flac': ('Song', 200000)}
    monkeypatch.setattr(worker, 'probe', lambda files: [{'file': f, 'title': tags[f][0], 'ms': tags[f][1]} for f in files])
    assert worker._verify(list(tags), {'Song': '/1.flac'}, [{'title': 'Song', 'ms': 201000}]) == {'Song': '/2.flac'}
    assert worker._verify(list(tags), {'Song': '/1.flac'}, [{'title': 'Song', 'ms': 0}]) == {'Song': '/1.flac'}


def test_usenet_gets_its_own_tries_after_uncached_torrents(db, monkeypatch):
    tor = [{'name': f'A-B-FLAC-2008-T{n}', 'bytes': 3e8, 'magnet': 'm', 'indexer': 'j'} for n in range(9)]
    nzb = [{'name': 'A-B-FLAC-2008-N', 'bytes': 3e8, 'url': 'u', 'indexer': 'n'}]
    tried = []
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: object())
    monkeypatch.setattr(worker, 'settings', lambda: {'source': 'debrid', 'quality': 'flac', 'library_path': '/l', 'fallback': True})
    for name, found in (('search_torrents', tor), ('search_indexers', nzb)):
        def search(a, b, found=found):
            return found
        search.__name__ = name
        monkeypatch.setattr(worker, name, search)
    monkeypatch.setattr(worker, '_submit', lambda c, m, r: tried.append(r['name'][-2:]) or '')
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'tracks': [], 'min_tracks': 1})
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: True))
    store.add('m1', artist='A', title='B')
    worker._fetch('m1')
    assert tried == ['T0', 'T1', 'T2', 'T3', 'T4', 'T5', '-N']


def test_guest_before_or_after_the_title():
    files = ['/m/01. Avicii feat. Sandro Cavazza - Without You.mp3', '/m/02 - Avicii - Lonely Together ft Rita Ora.mp3', '/m/03_avicii_feat._x_-_you_be_love.mp3']
    got = match.pick_exact(files, [{'title': t} for t in ('Without You (feat. Sandro Cavazza)', 'Lonely Together', 'You Be Love')], 'Avicii (01)')
    assert list(got.values()) == files


def test_debrid_rate_limit_is_waited_out(monkeypatch):
    waits, answers = [], [RuntimeError('429 Too Many Requests'), 'T1']
    monkeypatch.setattr(worker.time, 'sleep', waits.append)

    def call():
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    assert worker._patiently(call) == 'T1' and waits == [10]
    answers[:] = [RuntimeError('404')]
    with pytest.raises(RuntimeError):
        worker._patiently(call)


def test_found_songs_follow_their_album_to_its_musicbrainz_id(quiet_import, monkeypatch):
    def direct(songs):
        if not store.get('x-1'):
            store.add('x-1', artist='A', title='B')
            store.update('x-1', state=store.READY, songs=[['One', '/1']])
        return {s['pos']: ('x-1', 'One') for s in songs if s['title'] == 'One'}

    def backup(s):
        store.rekey('x-1', 'm1', {'One': 'One'}, title='B')
        return 'm1', s['title']
    monkeypatch.setattr(importer, '_direct', direct)
    monkeypatch.setattr(importer, '_single', lambda s: ('', ''))
    monkeypatch.setattr(importer, '_find_album', backup)
    monkeypatch.setattr(importer, '_add', lambda mbid, titles: set(titles))
    iid = store.add_import('L', [_song('Missing'), _song('One')])
    store.set_import(iid, state='fetching')
    importer._run(iid)
    assert {s['title']: s['mbid'] for s in store.import_songs(iid)} == {'Missing': 'm1', 'One': 'm1'}


def test_song_length_is_the_middle_one(monkeypatch):
    from music import catalog
    catalog._cache.clear()
    monkeypatch.setattr(catalog, '_mb', lambda *a, **k: {'recordings': [{'length': 247000}, {'length': 206000}, {}, {'length': 246000}]})
    assert catalog.song_ms('SEUM71301326') == 246000 and catalog.song_ms('') == 0


def test_seeders_only_count_for_downloads(db, monkeypatch):
    rows = [{'Title': 'A - B', 'Size': 1, 'Seeders': n, 'InfoHash': 'h' * 40} for n in (0, None, 5)] + [{'Title': 'no link', 'Seeders': 9}]
    monkeypatch.setattr(worker, 'get_setting', lambda s, *a: {'Jackett_1': {'type': 'Jackett', 'enabled': True, 'url': 'http://j', 'api': 'k'}} if s == 'Scrapers' else None)
    from routes import api_tracker
    monkeypatch.setattr(api_tracker.api, 'get', lambda *a, **k: SimpleNamespace(json=lambda: {'Results': rows}))
    found = worker.search_torrents('A', 'B')
    assert [r['seeders'] for r in found] == [0, 0, 5]  # none are dropped for having no seeders
    ranked = match.rank([{**r, 'name': f'A-B-FLAC-2008-{n}', 'bytes': 3e8} for n, r in enumerate(found)], 'A', 'B', 1)
    assert [r['seeders'] for r in ranked] == [0, 0, 5]  # and the ranking does not look at them


def test_a_tracker_without_magnets_is_fetched_only_when_tried(db, monkeypatch):
    import bencodepy
    import hashlib
    info = {b'name': b'A - B', b'piece length': 1, b'pieces': b''}
    torrent = bencodepy.encode({b'announce': b'http://bt.t-ru.org/ann?pk=x', b'info': info})
    hash_ = hashlib.sha1(bencodepy.encode(info)).hexdigest()
    rows = [{'Title': 'A - B [FLAC]', 'Size': 1, 'Seeders': 6, 'MagnetUri': None, 'Link': 'http://j/dl/rutracker/?x=1'},
            {'Title': 'A - B (Live)', 'Size': 1, 'Seeders': 2, 'MagnetUri': None, 'Link': 'http://j/dl/rutracker/?x=2'}]
    fetched, answers = [], {'http://j/dl/rutracker/?x=1': (200, torrent), 'http://j/dl/rutracker/?x=2': (404, b'')}

    def get(url, **k):
        if 'params' in k:  # the search
            return SimpleNamespace(json=lambda: {'Results': rows})
        fetched.append(url)
        code, body = answers[url]
        return SimpleNamespace(status_code=code, content=body, headers={})
    monkeypatch.setattr(worker, 'get_setting', lambda s, *a: {'Jackett_1': {'type': 'Jackett', 'enabled': True, 'url': 'http://j', 'api': 'k'}} if s == 'Scrapers' else None)
    monkeypatch.setattr(worker, '_magnets', {})
    from routes import api_tracker
    monkeypatch.setattr(api_tracker.api, 'get', get)
    found = worker.search_torrents('A', 'B')
    assert [r['magnet'] for r in found] == ['', ''] and fetched == []  # a search downloads no .torrent
    good, bad = sorted(match.packs(found, 'A'), key=lambda r: r['link'])
    magnet = worker._magnet(good)
    assert magnet.startswith(f'magnet:?xt=urn:btih:{hash_}') and 't-ru.org' in magnet and good['hash'] == hash_
    assert worker._magnet(bad) == '' and worker._magnet(bad) == '' and len(fetched) == 2  # a failure is not asked again at once
    assert worker._magnet(good) == magnet and len(fetched) == 2
    again = worker.search_torrents('A', 'B')  # fetched before: the next search has the magnet, so the listing is known
    assert again[0]['magnet'] == magnet and again[1]['magnet'] == ''
    monkeypatch.setattr(worker, 'MAGNET_RETRY', -1)
    assert worker._magnet(dict(again[1])) == '' and len(fetched) == 3


def test_a_tracker_release_is_downloaded_once_by_its_link(quiet_import, monkeypatch):
    added = []

    class P:
        def download_music(self, magnet, on_added, wanted):
            added.append(magnet)
            return None  # not the song
    monkeypatch.setattr(worker, '_debrid', lambda: P())
    monkeypatch.setattr(worker, 'ADD_EVERY', 0)
    monkeypatch.setattr(worker, '_magnets', {})
    monkeypatch.setattr(worker, '_magnet', lambda r: r.update(magnet='magnet:?xt=urn:btih:' + 'c' * 40, hash='c' * 40) or r['magnet'])
    monkeypatch.setattr(worker, 'search_torrents', lambda q, a: [
        {'name': 'A - One [FLAC]', 'bytes': 1, 'magnet': '', 'link': 'http://j/dl/1', 'indexer': 'j', 'seeders': 9}])
    album = {'mbid': 'x', 'artist': 'A', 'only': ['One'], 'year': '', 'tried': []}
    store.add('x', artist='A', title='One', only=['One'], tried=[])
    assert worker._start_download(P(), album) is False and added == ['magnet:?xt=urn:btih:' + 'c' * 40]
    album = store.get('x')
    assert worker._download_candidates(album) == []  # tried: by the name it had before its .torrent was fetched
    monkeypatch.setattr(worker, 'search_torrents', lambda q, a: [  # and once a later search knows its hash
        {'name': 'A - One [FLAC]', 'bytes': 1, 'magnet': 'magnet:?xt=urn:btih:' + 'c' * 40, 'link': 'http://j/dl/1', 'indexer': 'j', 'seeders': 9}])
    assert worker._download_candidates(album) == []


def test_rd_downloads_only_the_wanted_song_and_keeps_it(monkeypatch):
    from debrid.real_debrid import client as rd
    for want, kept in ((['/02.FLAC'], True), ([], False)):
        calls, removed = [], []
        states = iter(['magnet_conversion', 'waiting_files_selection'])

        def make_request(method, path, key, data=None, **kw):
            calls.append((path, data))
            return {'id': 'T1'} if path == '/torrents/addMagnet' else {'status': next(states), 'files': _FILES} if '/info/' in path else {}
        p = rd.RealDebridProvider.__new__(rd.RealDebridProvider)
        p._api_key = 'k'
        monkeypatch.setattr(rd, 'make_request', make_request)
        monkeypatch.setattr(rd.time, 'sleep', lambda s: None)
        monkeypatch.setattr(rd.rd_blocked_hashes, 'is_blocked', lambda h: False)
        monkeypatch.setattr(rd.RealDebridProvider, 'remove_torrent', lambda s, tid, *a, **k: removed.append(tid))
        got = p.download_music('magnet:?xt=urn:btih:' + 'a' * 40, lambda t: None, lambda paths: want)
        assert (got == 'T1') is kept and (removed == []) is kept and (('/torrents/selectFiles/T1', {'files': '3'}) in calls) is kept


def test_a_song_no_one_has_cached_is_downloaded_by_the_debrid_account(quiet_import, monkeypatch):
    added, removed, status, finished = [], [], {}, []
    lists = {'few': ['/A - One.flac'], 'pack': ['/A Discography/01 - One.flac', '/A Discography/02 - Two.flac'],
             'single': ['/A - One (Live).flac'], 'other': ['/A Discography 2/05 - Five.flac']}

    class P:
        def download_music(self, magnet, on_added, wanted):
            h = magnet.rsplit(':', 1)[1]
            added.append(h)
            on_added('T' + h)
            return 'T' + h if wanted(lists[h]) else None

        def get_torrent_info(self, tid):
            return {'status': status.get(tid, 'downloading'), 'progress': 40}

        def mount_files(self, tid):
            return 'f', []

        def remove_torrent(self, tid, *a):
            removed.append(tid)
    store.keep_listing('other', lists['other'])  # looked into before: known not to have it
    monkeypatch.setattr(worker, '_debrid', lambda: P())
    monkeypatch.setattr(worker, 'settings', lambda: {'download': True, 'quality': 'flac', 'library_path': '/m'})
    monkeypatch.setattr(worker, 'ADD_EVERY', 0)
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(add_torrent=lambda *a: True, drop=lambda j: None))
    monkeypatch.setattr(importer, '_direct', lambda songs: {})
    monkeypatch.setattr(importer, '_single', lambda s: ('', ''))
    monkeypatch.setattr(importer, '_find_album', lambda s: ('', ''))
    monkeypatch.setattr(importer, '_ms', lambda s: 0)
    monkeypatch.setattr(worker, 'search_torrents', lambda q, a: [
        {'name': n, 'bytes': 1, 'magnet': f'magnet:?xt=urn:btih:{h}', 'indexer': 'j', 'seeders': seeds} for n, h, seeds in
        (('A - One', 'few', 2), ('A Discography', 'pack', 40), ('A - One (Live)', 'single', 9), ('A Discography 2', 'other', 99))])

    def finish(m, album, job, info, cfg):
        finished.append(job)
        store.update(album['mbid'], state=store.READY, songs=[[album['only'][0], '/1.flac']])
        return True
    monkeypatch.setattr(worker, '_finish', finish)
    iid = store.add_import('L', [_song('One')])
    store.set_import(iid, state='fetching')
    importer._run(iid)
    (a,) = store.all_albums()
    assert store.get_import(iid)['counts'] == {'downloading': 1} and a['state'] == store.DOWNLOADING
    worker.check_downloads()  # named after the song first, then the most seeders; 2 seeders and a known listing are skipped
    assert added == ['single', 'pack'] and store.get(a['mbid'])['job_id'].endswith('-Tpack')
    worker.check_downloads()
    assert finished == [] and store.downloads()[0]['started']  # still downloading
    status['Tpack'] = 'downloaded'
    worker.check_downloads()
    assert len(finished) == 1 and store.downloads() == [] and store.get_import(iid)['counts'] == {'ready': 1}


def test_a_download_that_never_finishes_is_replaced_then_given_up(quiet_import, monkeypatch):
    class P:
        def download_music(self, magnet, on_added, wanted):
            return 'T1'

        def get_torrent_info(self, tid):
            return {'status': 'dead'}

        def remove_torrent(self, *a):
            pass
    monkeypatch.setattr(worker, '_debrid', lambda: P())
    monkeypatch.setattr(worker, 'settings', lambda: {'download': True})
    monkeypatch.setattr(worker, 'ADD_EVERY', 0)
    monkeypatch.setattr(worker, 'DOWNLOAD_TRIES', 2)
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(drop=lambda j: None))
    monkeypatch.setattr(importer, '_ms', lambda s: 0)
    monkeypatch.setattr(worker, 'search_torrents', lambda q, a: [
        {'name': f'A - One {h}', 'bytes': 1, 'magnet': f'magnet:?xt=urn:btih:{h}', 'indexer': 'j', 'seeders': 9} for h in 'abc'])
    iid = store.add_import('L', [_song('One')])
    (s,) = store.import_songs(iid)
    assert importer._download(s)
    for _ in range(4):  # start, dead, the next one, dead
        worker.check_downloads()
    assert len(store.get(store.downloads()[0]['mbid'])['tried']) == 2 and store.get_import(iid)['counts'] == {'downloading': 1}
    worker.check_downloads()  # no more tries
    assert store.all_albums() == [] and store.downloads() == [] and store.get_import(iid)['counts'] == {'failed': 1}


def test_the_backup_does_not_repeat_the_search(quiet_import, monkeypatch):
    asked = []
    monkeypatch.setattr(importer, '_direct', lambda songs: {})
    monkeypatch.setattr(importer, '_find_album', lambda s: ('m1' if s['title'] == 'Same' else 'm2', s['title']))
    monkeypatch.setattr(importer.catalog, 'details', lambda m: {'artist': 'A', 'title': 'B' if m == 'm1' else 'Greatest Hits'})
    monkeypatch.setattr(importer, '_add', lambda mbid, titles: asked.append(mbid) or set())
    iid = store.add_import('L', [_song('Same'), _song('Else')])
    store.set_import(iid, state='fetching')
    importer._run(iid)
    assert asked == ['m2'] and store.get_import(iid)['counts'] == {'failed': 2}


def test_useless_releases_are_not_tried_again_for_an_hour(db, monkeypatch):
    tried = []
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: None)
    monkeypatch.setattr(worker, 'search_indexers', lambda a, b: [{'name': 'A-B-FLAC-2008-X', 'bytes': 3e8, 'url': 'u', 'indexer': 'n'}])
    monkeypatch.setattr(worker, '_submit', lambda c, m, r: tried.append(r['name']) or '')
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'tracks': [], 'min_tracks': 1})
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: True))
    for mbid in ('m1', 'm2'):
        store.add(mbid, artist='A', title='B')
        worker._fetch(mbid)
    assert len(tried) == 1


def test_song_files_of_a_pack():
    paths = ['/Redbone Discography/1973 - Wovoka/02 Come and Get Your Love.mp3', '/Redbone Discography/1974/01 - Redbone - Come and Get Your Love.flac',
             '/Redbone Discography/1973 - Wovoka/05 Come and Get Your Love (Live).mp3', '/Redbone Discography/1973 - Wovoka/03 Wovoka.mp3']
    assert match.song_files(paths, 'Redbone', 'Come and Get Your Love') == [paths[1], paths[0]]
    chart = ['/Billboard 2015/002. Wiz Khalifa feat. Charlie Puth - See You Again.mp3', '/Billboard 2015/050. Somebody - See You Again.mp3']
    assert match.song_files(chart, 'Wiz Khalifa', 'See You Again') == chart[:1]


def test_packs_put_discographies_first():
    r = [{'name': n, 'bytes': b, 'magnet': f'magnet:?xt=urn:btih:{h}'} for n, b, h in [
        ('Redbone Wovoka 1973 FLAC', 3e8, 'a'), ('Redbone Discography [FLAC]', 3e9, 'b'), ('Redbone Discography [FLAC] copy', 3e9, 'b'),
        ('Redbone Live 1080p x264', 3e9, 'c'), ('Various - 70s hits with more people than Redbone', 1e9, 'd')]]
    assert [x['name'] for x in match.packs(r, 'Redbone')] == ['Redbone Discography [FLAC]', 'Redbone Wovoka 1973 FLAC']
    charts = [{'name': n, 'bytes': b} for n, b in (('Billboard JAPAN Hot 100 2015', 1), ('Billboard Hot 100 15 June 2024', 9), ('Billboard Hot 100 May 2015', 9),
                                                   ('VA - Billboard Hot 100 Year End 2015', 1))]
    assert [x['name'] for x in match.packs(charts, 'X', '2015')] == ['VA - Billboard Hot 100 Year End 2015', 'Billboard Hot 100 May 2015']


def test_rd_selects_only_the_wanted_song(monkeypatch):
    from debrid.real_debrid import client as rd
    for want, kept in ((['/02.FLAC'], True), ([], False)):
        calls, removed = [], []
        states = iter(['waiting_files_selection', 'downloaded'])

        def make_request(method, path, key, data=None, **kw):
            calls.append((path, data))
            return {'id': 'T1'} if path == '/torrents/addMagnet' else {'status': next(states), 'files': _FILES} if '/info/' in path else {}
        p = rd.RealDebridProvider.__new__(rd.RealDebridProvider)
        p._api_key = 'k'
        monkeypatch.setattr(rd, 'make_request', make_request)
        monkeypatch.setattr(rd.time, 'sleep', lambda s: None)
        monkeypatch.setattr(rd.rd_blocked_hashes, 'is_blocked', lambda h: False)
        monkeypatch.setattr(rd.RealDebridProvider, 'remove_torrent', lambda s, tid, *a, **k: removed.append(tid))
        got = p.add_music('magnet:?xt=urn:btih:' + 'a' * 40, lambda t: None, lambda paths: want)
        assert (got == 'T1') is kept and (removed == []) is kept and (('/torrents/selectFiles/T1', {'files': '3'}) in calls) is kept


def test_a_song_comes_out_of_a_pack_and_packs_are_opened_once(db, monkeypatch):
    opened, lists = [], {'0': ['/A Discography/09 - Other.flac'], '1': ['/A Discography/01 - One.flac', '/A Discography/02 - Two.flac'], '2': []}

    class P:
        def add_music(self, magnet, on_added, wanted):
            n = magnet[-1]
            opened.append(n)
            on_added(n)
            return n if wanted(lists[n]) else None

        def mount_files(self, tid):
            return 'f', []

        def remove_torrent(self, *a):
            pass
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: P())
    monkeypatch.setattr(worker, 'ADD_EVERY', 0)
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(add_torrent=lambda *a: True, drop=lambda j: None, usenet=lambda: False))
    monkeypatch.setattr(importer, '_ms', lambda s: 0)
    monkeypatch.setattr(worker, 'search_torrents', lambda q, a: [
        {'name': f'{q} Discography {n}', 'bytes': 9 - n, 'magnet': f'magnet:?xt=urn:btih:abc{n}', 'indexer': 'j'} for n in range(3)])

    def finish(m, album, job, info, cfg):
        store.update(album['mbid'], state=store.READY, songs=[[album['only'][0], '/1.flac']])
        return True
    monkeypatch.setattr(worker, '_finish', finish)
    aid, title = importer._from_packs(_song('One - Remastered'))
    assert title == 'One' and opened == ['0', '1'] and store.get(aid)['state'] == store.READY and not worker._active
    assert importer._from_packs(_song('Two'))[1] == 'Two' and opened == ['0', '1', '1']  # 0 is known not to have it
    assert importer._from_packs(_song('Three')) == ('', '') and opened == ['0', '1', '1', '2'] and len(store.all_albums()) == 2

    def busy(*a):
        raise RuntimeError('429 Too Many Requests')
    monkeypatch.setattr(P, 'add_music', busy)
    worker.forget_skips()
    assert importer._from_packs(_song('One', artist='B')) == ('', '') and not worker._active


def test_year_from_isrc():
    assert importer._year({'isrc': 'USUG11801651'}) == '2018' and importer._year({'isrc': 'GBAYE6800011'}) == '1968'
    assert importer._year({'isrc': '', 'year': '2001'}) == '2001' and importer._year({'isrc': 'bad'}) == ''


def test_requested_songs_share_one_list_without_a_playlist(quiet_import, monkeypatch):
    got, built = [], []
    monkeypatch.setattr(importer, '_direct', lambda songs: got.append(songs[0]['title']) or {s['pos']: ('x-1', s['title']) for s in songs})
    monkeypatch.setattr(importer, 'build_playlist', lambda i: built.append(i) or True)
    for title in ('One', 'Two', 'one'):
        iid = store.add_request({'artist': 'A', 'title': title, 'album': 'B'})
        importer._run(iid)
    (i,) = store.imports()
    assert got == ['One', 'Two', 'One'] and i['counts'] == {'ready': 2} and (i['kind'], i['state'], built) == ('requests', 'done', [])
    assert store.requested() == [['A', 'One', 'ready'], ['A', 'Two', 'ready']]


def test_itunes_songs_and_missing_dates(monkeypatch):
    from music import catalog

    def entry(**k):
        return {'im:artist': {'label': 'A'}, 'im:name': {'label': 'S'}, 'im:image': [{'label': 'https://x/55x55bb.png'}], **k}
    monkeypatch.setattr(catalog, '_get', lambda url: {'feed': {'entry': [entry(**{'im:collection': {'im:name': {'label': 'B'}}}), entry(**{'im:releaseDate': {'label': '2020-01-02T'}})]}})
    a, b = catalog._itunes('', 'topsongs')
    assert (a['album'], a['year'], a['song'], a['cover']) == ('B', '', True, 'https://x/300x300bb.png') and (b['album'], b['year']) == ('', '2020')
    assert 'song' not in catalog._itunes('')[0]


def test_song_files_ignore_format_tags_and_guests_before_the_dash():
    found = ['/Marshmello Featuring Khalid - Silence [VBR0].mp3', '/Lupe Fiasco & Guy Sebastian - Battle Scars [Single 2012].mp3',
             '/A - Song (Explicit) [320].mp3']
    assert match.song_files(found[:1], 'Marshmello', 'Silence') == found[:1]
    assert match.song_files(found[1:2], 'Lupe Fiasco', 'Battle Scars') == found[1:2]
    assert match.song_files(found[2:], 'A', 'Song') == found[2:]
    for other in ('/Marshmello, Khalid & Illenium - Silence (Remix).mp3', '/Lupe Fiasco - Battle Scars and Wounds.mp3', '/A - Song (Live) [320].mp3'):
        assert match.song_files([other], other[1:].split(' ')[0].rstrip(','), 'Silence' if 'Silence' in other else
                                'Battle Scars' if 'Scars' in other else 'Song') == []


@pytest.mark.parametrize('credit,first', [
    ('Marshmello feat. Khalid', 'Marshmello'),
    ('Fat Joe, Remy Ma, JAY Z featuring French Montana and InfaRed', 'Fat Joe'),
    ('Black Tiger Sex Machine & Panther', 'Black Tiger Sex Machine & Panther'),  # "&" joins duos too
    ('Axwell /\\ Ingrosso', 'Axwell /\\ Ingrosso'),
    ('Wiz Khalifa x Charlie Puth', 'Wiz Khalifa'),
])
def test_primary_artist(credit, first):
    assert match.primary_artist(credit) == first


@pytest.mark.parametrize('release,artist,album,credit,ok', [
    ('Marshmello Khalid-Silence-16BIT-WEBFLAC-2017-STASIAUDIO', 'Marshmello', 'Silence', 'Marshmello feat. Khalid', True),
    ('Marshmello Khalid-Silence Rude Kid Remix -16BIT-WEBFLAC-2017-STASIAUDIO', 'Marshmello', 'Silence', 'Marshmello feat. Khalid', False),
    ('Marshmello Khalid-Silence-16BIT-WEBFLAC-2017-STASIAUDIO', 'Marshmello', 'Silence', '', False),  # Khalid unknown
    ('Fat Joe - All The Way Up (Remix) (feat. French Montana   Infared) - Single-FLAC', 'Fat Joe', 'All the Way Up (remix)', '', True),
    ('Black Tiger Sex Machine-Zombie x O Fortuna-SINGLE-WEB-2024-XTC', 'Black Tiger Sex Machine', 'Zombie x O Fortuna',
     'Black Tiger Sex Machine & Panther', True),
    ('Marshmello & Bastille - Happier - Single (2018) MP3', 'Marshmello', 'Happier', 'Marshmello & Bastille', True),
])
def test_matches_with_the_full_credit(release, artist, album, credit, ok):
    assert match.matches(release, artist, album, credit) is ok


def test_search_wordings_go_from_the_full_credit_to_the_bare_title():
    assert worker._queries('Fat Joe, Remy Ma, JAY Z featuring French Montana and InfaRed', 'All the Way Up (remix)') == [
        ('Fat Joe, Remy Ma, JAY Z featuring French Montana and InfaRed', 'All the Way Up (remix)'),
        ('Fat Joe', 'All the Way Up (remix)'), ('Fat Joe', 'all the way up')]
    assert worker._queries('Stormzy', 'Heavy Is the Head') == [('Stormzy', 'Heavy Is the Head')]


def test_a_later_wording_is_searched_only_when_the_first_found_nothing(db, monkeypatch):
    asked = []

    def search(a, b):
        asked.append((a, b))
        return [{'name': 'Marshmello Khalid-Silence-16BIT-WEBFLAC-2017-STASIAUDIO', 'bytes': 3e7, 'url': 'u', 'indexer': 'n'}] if a == 'Marshmello' else []
    search.__name__ = 'search_indexers'
    tried = []
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: None)
    monkeypatch.setattr(worker, 'search_indexers', search)
    monkeypatch.setattr(worker, '_submit', lambda c, m, r: tried.append(r['name']) or '')
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'tracks': [], 'min_tracks': 1})
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: True))
    store.add('m1', artist='Marshmello feat. Khalid', title='Silence')
    worker._fetch('m1')
    assert asked == [('Marshmello feat. Khalid', 'Silence'), ('Marshmello', 'Silence')]
    assert tried == ['Marshmello Khalid-Silence-16BIT-WEBFLAC-2017-STASIAUDIO']


def test_obfuscated_names():
    assert match.obfuscated('/m/x/26898700d3fd90d03b639b9682ab55af.flac')
    assert match.obfuscated('HqifhbykXeoPfbfQ12yydNF0ulkU.mp3')
    assert not match.obfuscated('/m/01 - Send Me on My Way.flac')
    assert not match.obfuscated('01-stormzy-big_michael.mp3')


def test_untagged_obfuscated_file_is_matched_by_its_length_alone_when_only_it_fits():
    probed = [{'file': '/a/26898700d3fd90d03b639b9682ab55af.flac', 'title': '', 'ms': 262500},
              {'file': '/a/9f1c2b7d4e5a6b7c8d9e0f1a2b3c4d5e.flac', 'title': '', 'ms': 180000}]
    assert match.pick_tagged(probed, [{'title': 'Send Me On My Way', 'ms': 262000}]) == {'Send Me On My Way': probed[0]['file']}
    probed[1]['ms'] = 264000  # two files that long: no way to tell
    assert match.pick_tagged(probed, [{'title': 'Send Me On My Way', 'ms': 262000}]) == {}
    plain = [{'file': '/a/01 - Intro.flac', 'title': '', 'ms': 262500}]  # a readable name is never matched by length alone
    assert match.pick_tagged(plain, [{'title': 'Send Me On My Way', 'ms': 262000}]) == {}


def test_obfuscated_album_is_linked_by_tags_with_readable_names(db, tmp_path, monkeypatch):
    files = [str(tmp_path / 'mnt' / f'{h}.flac') for h in ('ffff0000aaaa1111bbbb2222', '0000ffffaaaa1111bbbb2222')]
    tags = {files[0]: ('Crown', 200000), files[1]: ('Big Michael', 147000)}  # hash order is not track order
    monkeypatch.setattr(worker, 'probe', lambda fs: [{'file': f, 'title': tags[f][0], 'ms': tags[f][1]} for f in fs])
    monkeypatch.setattr(worker, 'forget_in_plex', lambda paths: None)
    monkeypatch.setattr(worker.jellyfin, 'updated', lambda folder: None)
    mount = SimpleNamespace(files=lambda job, name: (worker.mounts.READY, files))
    store.add('m1', artist='Stormzy', title='Heavy Is the Head')
    info = {'tracks': [{'title': 'Big Michael', 'n': 1, 'ms': 147000}, {'title': 'Crown', 'n': 3, 'ms': 200000}], 'min_tracks': 2}
    assert worker._finish(mount, store.get('m1'), 'job', info, {'library_path': str(tmp_path / 'lib')})
    a = store.get('m1')
    assert sorted(os.path.basename(p) for p in a['files']) == ['01 - Big Michael.flac', '03 - Crown.flac']
    assert {t: os.readlink(p) for t, p in a['songs']} == {'Big Michael': files[1], 'Crown': files[0]}


@pytest.mark.parametrize('release,ok', [
    ('Axwell and Ingrosso - More Than You Know (Remixes) (2017) MP3', True),
    ('Axwell Ingrosso - More Than You Know (Remixes) MP3', True),
    ('Axwell - More Than You Know (Remixes) MP3', False),
])
def test_artist_words_may_be_joined(release, ok):
    assert match.matches(release, 'Axwell /\\ Ingrosso', 'More Than You Know (Remixes)') is ok


def test_holders_are_releases_naming_the_song_the_closest_version_first():
    rs = [{'name': n, 'bytes': b} for n, b in [
        ('Eiffel 65 - Blue (Da Ba Dee) (1999) [CDM]', 60e6), ('Eiffel 65 - Europop (1999) MP3', 90e6),
        ('The.Story.Of.Blue.Da.Ba.Dee.By.Eiffel.65.720p.WEBRip', 5e8),
        ('Eiffel 65-Blue KNY Factory Remix-SINGLE-WEB-FLAC-2022-TVRf', 4e7),
        ('Eiffel 65 - Blue (Gabry Ponte Ice Pop Mix) single', 3e7)]]
    assert [r['name'] for r in match.holders(rs, 'Eiffel 65', 'Blue (Da Ba Dee) - Gabry Ponte Ice Pop Radio')] == [
        'Eiffel 65 - Blue (Gabry Ponte Ice Pop Mix) single', 'Eiffel 65 - Blue (Da Ba Dee) (1999) [CDM]',
        'Eiffel 65-Blue KNY Factory Remix-SINGLE-WEB-FLAC-2022-TVRf']
    assert match.core('Water Verve (Mixed) - DJ Quicksilver Remix') == ['water', 'verve']


def test_usenet_holders_are_opened_first_even_without_debrid(db, monkeypatch):
    found = [{'name': f'Eiffel 65 - Blue (Da Ba Dee) CDM {n}', 'bytes': 6e7, 'url': f'u{n}', 'indexer': 'n'} for n in range(5)]
    asked, opened = [], []
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: None)
    monkeypatch.setattr(worker, 'search_indexers', lambda a, b: asked.append((a, b)) or found)
    monkeypatch.setattr(worker, '_submit', lambda c, m, r: opened.append(r['url']) or 'job')
    monkeypatch.setattr(worker, '_finish', lambda *a: opened[-1] == 'u1')
    monkeypatch.setattr(worker, '_drop', lambda c, job: None)
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: True))
    store.add('s1', artist='Eiffel 65', title='Blue', only=['Blue (Da Ba Dee) - Gabry Ponte Ice Pop Radio'])
    assert worker.fetch_from_packs('s1', 'Eiffel 65', 'Blue (Da Ba Dee) - Gabry Ponte Ice Pop Radio')
    assert asked == [('Eiffel 65', 'blue')] and opened == ['u0', 'u1']
    opened.clear()
    monkeypatch.setattr(worker, '_finish', lambda *a: False)
    store.add('s2', artist='Eiffel 65', title='Blue', only=['Blue (Da Ba Dee) - Gabry Ponte Ice Pop Radio'])
    assert not worker.fetch_from_packs('s2', 'Eiffel 65', 'Blue (Da Ba Dee) - Gabry Ponte Ice Pop Radio')
    assert opened == ['u1', 'u2', 'u3']  # u0 did not have it last time; still no more than USENET_LOOKS


def test_exportify_keeps_every_artist(tmp_path):
    data = ('Track Name,Artist Name(s),Album Name,Album Artist Name(s),ISRC\n'
            'Silence,"Marshmello, Khalid",Silence,"Marshmello, Khalid",USX\n'
            'September,"Earth\\, Wind & Fire",September,"Earth\\, Wind & Fire",USY\n').encode()
    songs = importer._songs(data, 'x.csv')
    assert [(s['artist'], s['credit'], s['album_credit']) for s in songs] == [
        ('Marshmello', 'Marshmello, Khalid', 'Marshmello, Khalid'),
        ('Earth, Wind & Fire', 'Earth, Wind & Fire', 'Earth, Wind & Fire')]


def test_the_import_files_credit_is_searched_and_matched(db, monkeypatch):
    asked, tried = [], []

    def search(a, b):
        asked.append((a, b))
        return [{'name': 'Marshmello Khalid-Silence-16BIT-WEBFLAC-2017-STASIAUDIO', 'bytes': 3e7, 'url': 'u', 'indexer': 'n'}]
    search.__name__ = 'search_indexers'
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: None)
    monkeypatch.setattr(worker, 'search_indexers', search)
    monkeypatch.setattr(worker, '_submit', lambda c, m, r: tried.append(r['name']) or '')
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'tracks': [], 'min_tracks': 1})
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: True))
    store.add('m1', artist='Marshmello', title='Silence', credit='Marshmello, Khalid')
    worker._fetch('m1')
    assert asked == [('Marshmello, Khalid', 'Silence')] and tried == ['Marshmello Khalid-Silence-16BIT-WEBFLAC-2017-STASIAUDIO']


@pytest.mark.parametrize('title,base', [('Freaks - Radio Edit', 'Freaks'), ('Come and Get Your Love - Single Version', 'Come and Get Your Love'),
                                        ('Song (Radio Edit)', 'Song'), ('Blue (Da Ba Dee) - Gabry Ponte Ice Pop Radio', ''),
                                        ('Edit', '')])
def test_edit_base(title, base):
    assert match.edit_base(title) == base


def test_other_recordings_never_pass_for_the_song():
    files = ['/m/01. Redbone - Come And Get Your Love (Re-Recorded - 2024 Remaster).flac']
    assert match.pick_exact(files, [{'title': 'Come and Get Your Love'}], 'Redbone') == {}
    probed = [{'file': '/m/01.mp3', 'title': 'Freaks (Live)', 'ms': 200000}, {'file': '/m/02.mp3', 'title': 'Freaks (Original Mix)', 'ms': 270000}]
    assert match.pick_tagged(probed, [{'title': 'Freaks', 'ms': 0}]) == {'Freaks': '/m/02.mp3'}


def test_an_edit_falls_back_to_the_album_version(monkeypatch):
    seen = []
    monkeypatch.setattr(importer, '_direct', lambda songs: seen.append(('direct', songs[0]['title'], songs[0]['ms'])) or {})
    monkeypatch.setattr(importer, '_single', lambda s: seen.append(('single', s['title'])) or ('a1', s['title']))
    s = {'pos': 3, 'title': 'Freaks - Radio Edit', 'artist': 'Timmy Trumpet', 'ms': 180000, 'isrc': 'X'}
    assert importer._album_version(s, 'Freaks') == ('a1', 'Freaks')
    assert seen == [('direct', 'Freaks', 0), ('single', 'Freaks')]


def test_an_indexer_at_its_limit_rests(monkeypatch):
    from routes import api_tracker
    calls = []

    class R:
        status_code, text = 429, '<?xml version="1.0"?><error code="500" description="Request limit reached. Retry in 109 minutes."/>'
        content = text.encode()
    monkeypatch.setattr(api_tracker.api, 'get', lambda *a, **k: calls.append(1) or R())
    monkeypatch.setattr(worker, '_resting', {})
    cfg = {'url': 'https://x', 'api_key': 'k'}
    assert worker._search_indexer('X_1', cfg, 'q') == [] and worker._search_indexer('X_1', cfg, 'q') == []
    assert calls == [1] and 108 * 60 < worker._resting['X_1'] - worker.time.time() <= 109 * 60


def test_builtin_mount_reports_dead_only_for_failures_that_are_not_retryable(monkeypatch):
    b = worker.mounts.Builtin.__new__(worker.mounts.Builtin)
    b.why = {}
    for body, want in (({'status': 'failed', 'error': 'nntp: article not found'}, worker.mounts.DEAD),
                       ({'status': 'failed', 'retryable': True, 'error': 'timeout'}, worker.mounts.GONE),
                       ({'status': 'importing'}, worker.mounts.WAITING)):
        b.client = SimpleNamespace(_call=lambda *a, body=body, **k: (200, body))
        assert b.files('j') == (want, [])
    assert b.why == {'j': 'nntp: article not found'}


def test_a_release_the_mount_fails_for_good_is_never_tried_again(db, monkeypatch):
    r = {'name': 'A-B-SINGLE-WEB-2024-X', 'bytes': 3e7, 'url': 'u', 'indexer': 'n'}
    opened = []
    mount = SimpleNamespace(usenet=lambda: True, why={}, files=None)

    def files(job, name):
        mount.why[job] = 'encrypted archive: password needed'
        return worker.mounts.DEAD, []
    mount.files = files
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: None)
    monkeypatch.setattr(worker, 'settings', lambda: {'source': 'usenet', 'quality': 'mp3', 'library_path': '/l'})
    monkeypatch.setattr(worker, 'search_indexers', lambda a, b: [r])
    monkeypatch.setattr(worker, '_submit', lambda c, m, rel: opened.append(rel['url']) or 'job')
    monkeypatch.setattr(worker, '_drop', lambda c, job: None)
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'tracks': [], 'min_tracks': 1})
    monkeypatch.setattr(worker.mounts, 'get', lambda: mount)
    store.add('m1', artist='A', title='B')
    worker._fetch('m1')
    assert opened == ['u'] and store.dead(['A-B-SINGLE-WEB-2024-X|30']) == {'A-B-SINGLE-WEB-2024-X|30'}
    worker._useless.clear()  # a restart: only the stored list remembers it
    store.update('m1', state=store.WANTED, tried=[])  # a retry clears the album's tried list
    worker._fetch('m1')
    assert opened == ['u'] and store.get('m1')['state'] == store.FAILED
    assert not worker.fetch_from_packs('m1', 'A', 'B') and opened == ['u']  # nor by the song's own search


def test_knaben_results_join_the_torrent_search_only_when_switched_on(db, monkeypatch):
    sent = []
    hits = [{'title': 'Stormzy - Heavy Is the Head (2019) Mp3 (320kbps)', 'bytes': 130526740, 'seeders': 10, 'tracker': 'The Pirate Bay',
             'magnetUrl': None, 'hash': 'ab' * 20, 'link': None},
            {'title': 'Stormzy - Heavy Is the Head [FLAC]', 'bytes': 4e8, 'seeders': 2, 'tracker': '1337x',
             'magnetUrl': None, 'hash': None, 'link': 'https://knaben.org/t/1'},
            {'title': 'nothing to fetch', 'bytes': 1, 'magnetUrl': None, 'hash': None, 'link': None}]
    fake_api = SimpleNamespace(post=lambda url, **k: sent.append((url, k['json'])) or SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {'hits': hits}))
    monkeypatch.setattr('routes.api_tracker.api', fake_api)
    on = {'knaben': False}
    monkeypatch.setattr(worker, 'get_setting', lambda s, k=None, d=None: {} if s == 'Scrapers' else on.get(k, d))
    assert worker.search_torrents('Stormzy', 'Heavy Is the Head') == [] and not sent
    on['knaben'] = True
    out = worker.search_torrents('Stormzy', 'Heavy Is the Head')
    assert sent[0][0] == worker.KNABEN_URL and sent[0][1]['categories'] == [worker.KNABEN_AUDIO]
    assert [(r['magnet'], r.get('link'), r['indexer']) for r in out] == [
        ('magnet:?xt=urn:btih:' + 'ab' * 20, None, 'Knaben (The Pirate Bay)'), ('', 'https://knaben.org/t/1', 'Knaben (1337x)')]


def test_a_retry_uses_the_kept_search_and_no_indexer_hit(db, monkeypatch):
    calls = []
    xml = b'<rss><channel><item><title>A-B-FLAC-2008-X</title><enclosure url="http://n/get/1" length="300"/></item></channel></rss>'

    def get(url, **k):
        calls.append(k['params']['q'])
        if fail:
            raise TimeoutError()
        return SimpleNamespace(status_code=200, text=xml.decode(), content=xml)
    from routes import api_tracker
    monkeypatch.setattr(api_tracker.api, 'get', get)
    monkeypatch.setattr(worker, 'get_setting', lambda s, *a: {'N': {'type': 'Newznab', 'enabled': True, 'url': 'http://n', 'api_key': 'k'},
                                                              'Out': {'type': 'Newznab', 'enabled': True, 'url': 'http://out', 'api_key': 'k'}}
                        if s == 'Scrapers' else None)
    monkeypatch.setattr(worker, '_resting', {})
    real_get = get

    class RefusedError(Exception):
        response = SimpleNamespace(status_code=503)

    def get(url, **k):  # Out is out of API hits: it rests, and N's results are kept without it
        if url.startswith('http://out'):
            calls.append('out')
            raise RefusedError()
        return real_get(url, **k)
    monkeypatch.setattr(api_tracker.api, 'get', get)
    monkeypatch.setattr('usenet.indexer_quota.allow', lambda *a: True)
    fail = True
    assert worker.search_indexers('A', 'B') == [] and sorted(calls) == ['a b', 'out']
    fail = False  # a failed search is not kept: asked again; Out rests for an hour
    assert [r['name'] for r in worker.search_indexers('A', 'B')] == ['A-B-FLAC-2008-X'] and len(calls) == 3
    assert [r['name'] for r in worker.search_indexers('A', 'B')] == ['A-B-FLAC-2008-X'] and len(calls) == 3
    monkeypatch.setattr(worker, 'SEARCH_FOR', -1)
    worker.search_indexers('A', 'B')
    assert len(calls) == 4 and 'out' not in calls[2:]


def test_a_release_without_the_song_is_not_opened_again_for_it(db, monkeypatch):
    r = {'name': 'T-Freaks-WEB-2014-Z', 'bytes': 1e7, 'url': 'u', 'indexer': 'n'}
    opened = []
    mount = SimpleNamespace(usenet=lambda: True, files=lambda job, name: (worker.mounts.READY, ['/m/01-t-freaks_(extended_mix).mp3']))
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: None)
    monkeypatch.setattr(worker, 'settings', lambda: {'source': 'usenet', 'quality': 'mp3', 'library_path': '/l'})
    monkeypatch.setattr(worker, 'search_indexers', lambda a, b: [r])
    monkeypatch.setattr(worker, '_submit', lambda c, m, rel: opened.append(rel['url']) or 'job')
    monkeypatch.setattr(worker, '_drop', lambda c, job: None)
    monkeypatch.setattr(worker, '_verify', lambda files, picked, wanted: {})
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'tracks': [{'title': 'Freaks - Radio Edit', 'n': 1}], 'min_tracks': 1})
    monkeypatch.setattr(worker.mounts, 'get', lambda: mount)
    store.add('s1', artist='T', title='Freaks', only=['Freaks - Radio Edit'])
    worker._fetch('s1')
    assert opened == ['u']
    worker._useless.clear()  # a restart
    store.update('s1', state=store.WANTED, tried=[])  # a retry
    worker._fetch('s1')
    assert opened == ['u'] and store.get('s1')['state'] == store.FAILED
    store.add('s2', artist='T', title='Freaks', only=['Freaks - Extended Mix'])  # another song may still be in it
    worker._fetch('s2')
    assert opened == ['u', 'u']
