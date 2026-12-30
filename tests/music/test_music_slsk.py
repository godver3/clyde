"""Soulseek through slskd (music/slsk.py) in the local download flow (music/local.py)."""
import json
import time

import pytest

import database  # noqa: F401  (app import order)
from music import local, qbit, slsk, store, worker


def _resp(user, files, free=True, speed=1_000_000, queue=0):
    return {'username': user, 'files': [{'filename': n, 'size': 9_000_000, 'length': ln, 'bitRate': br} for n, ln, br in files],
            'free': free, 'speed': speed, 'queue': queue}


DAX = [
    _resp('mp3guy', [('Music\\Promo Only 2023-02\\18 - Dax - Depression.mp3', 249, 320)], speed=2_000_000),
    _resp('flacguy', [('music\\Dax\\Depression\\01 - Depression.flac', 249, None)], speed=900_000),
    _resp('remix', [('Dax\\Depression (Slowed Remix).flac', 300, None)]),
    _resp('other', [('Dax\\Dear Alcohol.flac', 200, None)]),
    _resp('busy', [('Dax\\Depression.flac', 249, None)], free=False, queue=40),
]


def test_song_candidates_pick_the_exact_version_in_the_wanted_quality():
    found = slsk.song_candidates(DAX, 'Dax', 'Depression', 249000, 'flac', False)
    assert [c['username'] for c in found] == ['flacguy', 'busy', 'mp3guy']  # FLAC first, a free slot first; no remix
    assert found[0]['files'] == [{'filename': 'music\\Dax\\Depression\\01 - Depression.flac', 'size': 9_000_000}]
    wrong_length = [_resp('x', [('Dax\\Depression.flac', 290, None)])]  # 16 % off
    assert slsk.song_candidates(wrong_length, 'Dax', 'Depression', 249000, 'flac', False) == []
    assert slsk.song_candidates(wrong_length, 'Dax', 'Depression', 249000, 'flac', True)[0]['exact'] is False


def test_album_candidates_need_the_album_folder_with_its_tracks():
    files = [(f'Music\\Nine Inch Nails\\The Slip (2008) [FLAC]\\{n:02d} Track.flac', 200, None) for n in range(1, 11)]
    results = [_resp('full', files), _resp('half', files[:4]),
               _resp('mixed', [('Misc\\Various\\01 Song.flac', 200, None)] * 10)]
    found = slsk.album_candidates(results, 'Nine Inch Nails', 'The Slip', 10, 'flac')
    assert [c['username'] for c in found] == ['full'] and len(found[0]['files']) == 10


@pytest.fixture
def soul(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    dl = tmp_path / 'slsk'
    dl.mkdir()
    scfg = {'on': True, 'url': 'http://s', 'key': 'k', 'path': str(dl)}
    monkeypatch.setattr(slsk, 'settings', lambda: dict(scfg))
    monkeypatch.setattr(qbit, 'settings', lambda: {'on': True, 'url': '', 'path': '', 'vpn_url': '', 'vpn_key': '', 'order': 'last', 'mode': 'albums',
                                                   'seed_ratio': 1, 'seed_days': 7, 'category': 'c', 'qbit_path': ''})
    monkeypatch.setattr(worker, 'unavailable_for_local', lambda: '')
    monkeypatch.setattr(worker, 'settings', lambda: {'quality': 'flac', 'other_versions': False, 'library_path': '/l'})
    state = {'transfers': [], 'downloads': [], 'search': DAX}
    monkeypatch.setattr(slsk, 'search', lambda cfg, text: state['search'])
    monkeypatch.setattr(slsk, 'download', lambda cfg, pick: state['downloads'].append(pick))
    monkeypatch.setattr(slsk, 'transfers', lambda cfg, user: state['transfers'])
    monkeypatch.setattr(slsk, 'cancel', lambda cfg, user, files: None)
    state['dl'] = dl
    return state


def _song():
    iid = store.add_request({'artist': 'Dax', 'title': 'Depression'})
    store.add('s1', artist='Dax', title='Depression', only=['Depression'])
    store.update('s1', tracks=[{'title': 'Depression', 'ms': 249000}])
    local.queue('s1', iid, 0)
    return iid


def test_soulseek_downloads_the_song_then_it_is_linked(soul, monkeypatch):
    finished = []
    monkeypatch.setattr(worker, '_finish', lambda mount, album, job, info, cfg, key='', release=None:
                        finished.append((job, mount.files(job))) or True)
    iid = _song()
    local.check(store.downloads())
    assert soul['downloads'][0]['username'] == 'flacguy'
    a, d = store.get('s1'), store.downloads()[0]
    assert a['job_id'] == 'slsk-flacguy' and json.loads(d['slsk'])['username'] == 'flacguy'
    soul['transfers'] = [{'filename': 'music\\Dax\\Depression\\01 - Depression.flac', 'state': 'InProgress', 'bytesTransferred': 4_500_000}]
    local.check(store.downloads())
    assert store.get('s1')['error'] == 'Downloading on Soulseek: 50%'
    (soul['dl'] / 'Depression').mkdir()
    (soul['dl'] / 'Depression' / '01 - Depression.flac').write_bytes(b'fLaC')
    soul['transfers'] = [{'filename': 'music\\Dax\\Depression\\01 - Depression.flac', 'state': 'Completed, Succeeded', 'bytesTransferred': 9_000_000}]
    local.check(store.downloads())
    assert finished and finished[0][0] == 'slsk-flacguy' and finished[0][1][1][0].endswith('01 - Depression.flac')
    assert store.downloads() == [] and store.import_songs(iid, 'ready')


def test_a_failed_soulseek_user_makes_way_for_the_next_then_torrents(soul, monkeypatch):
    _song()
    local.check(store.downloads())
    soul['transfers'] = [{'filename': 'music\\Dax\\Depression\\01 - Depression.flac', 'state': 'Completed, Rejected'}]
    local.check(store.downloads())  # rejected: cleared
    assert store.downloads()[0]['slsk'] == ''
    local.check(store.downloads())  # the next user
    assert [p['username'] for p in soul['downloads']] == ['flacguy', 'busy']
    soul['search'] = []
    soul['transfers'] = []
    local.check(store.downloads())  # the transfer is gone: cleared
    local.check(store.downloads())  # no one left on Soulseek, and no qBittorrent: the song fails
    assert local.SLSK_ROUND in (store.get('s1') or {'tried': [local.SLSK_ROUND]})['tried'] or store.downloads() == []


def test_a_user_who_never_starts_sending_is_replaced(soul, monkeypatch):
    _song()
    local.check(store.downloads())
    soul['transfers'] = [{'filename': 'music\\Dax\\Depression\\01 - Depression.flac', 'state': 'Queued, Remotely', 'bytesTransferred': 0}]
    store.update_download('s1', started=time.time() - slsk.QUEUED_WAIT - 1)
    local.check(store.downloads())
    assert store.downloads()[0]['slsk'] == ''


def test_removing_a_soulseek_album_deletes_its_files_only_inside_the_folder(soul, tmp_path):
    f = soul['dl'] / 'a.flac'
    f.write_bytes(b'x')
    outside = tmp_path / 'keep.flac'
    outside.write_bytes(b'x')
    (tmp_path / 'l1').symlink_to(f)
    (tmp_path / 'l2').symlink_to(outside)
    local.forget_soulseek_files([str(tmp_path / 'l1'), str(tmp_path / 'l2')])
    assert not f.exists() and outside.exists()


def test_local_path_finds_what_slskd_wrote(tmp_path):
    cfg = {'path': str(tmp_path)}
    (tmp_path / 'Depression').mkdir()
    (tmp_path / 'Depression' / '01 - Depression.flac').write_bytes(b'x')
    assert slsk.local_path(cfg, 'music\\Dax\\Depression\\01 - Depression.flac').endswith('Depression/01 - Depression.flac')
    (tmp_path / 'elsewhere').mkdir()
    (tmp_path / 'elsewhere' / 'b.flac').write_bytes(b'x')
    assert slsk.local_path(cfg, 'x\\y\\b.flac').endswith('elsewhere/b.flac')
    assert slsk.local_path(cfg, 'x\\y\\none.flac') == ''


def test_search_releases_lists_soulseek_files_after_the_rest(soul, monkeypatch):
    monkeypatch.setattr(worker, '_search_releases', lambda album, song: [{'name': 'Dax - Depression [Single] FLAC', 'source': 'torrent', 'key': 't'}])
    album = {'mbid': 'm', 'artist': 'Dax', 'title': 'Depression', 'tracks': [{'title': 'Depression', 'ms': 249000}], 'only': []}
    out = worker.search_releases(album, 'Depression')
    assert out[0]['source'] == 'torrent' and [r['indexer'] for r in out[1:]][:2] == ['Soulseek: flacguy', 'Soulseek: busy']
    flac = out[1]
    assert flac['exact'] and flac['free'] and flac['slsk']['files'][0]['filename'].endswith('01 - Depression.flac')


def test_using_a_soulseek_row_downloads_from_that_user(soul, monkeypatch):
    from flask import Flask
    from routes import music_routes
    store.add('m1', artist='Dax', title='Depression', only=['Depression'])
    started = []
    monkeypatch.setattr(worker, 'use_release', lambda mbid, r: started.append(r) or worker._use_release(mbid, r))
    monkeypatch.setattr(worker, '_claim', lambda m: True)
    app = Flask(__name__)
    pick = {'username': 'flacguy', 'files': [{'filename': 'music\\Dax\\Depression\\01 - Depression.flac', 'size': 9}], 'name': '01 - Depression.flac'}
    with app.test_request_context('/music/api/use-release', method='POST', json={
            'mbid': 'm1', 'song': 'Depression', 'release': {'name': 'x', 'key': 'slsk:flacguy:f', 'source': 'soulseek', 'slsk': pick}}):
        assert music_routes.use_release.__wrapped__().get_json()['success']
    assert soul['downloads'][-1]['username'] == 'flacguy'
    a = store.get('m1')
    assert a['job_id'] == 'slsk-flacguy' and local.SLSK_ROUND in a['tried'] and json.loads(store.downloads()[0]['slsk'])['username'] == 'flacguy'
    with app.test_request_context('/music/api/use-release', method='POST', json={
            'mbid': 'm1', 'release': {'name': 'x', 'key': 'k', 'source': 'soulseek', 'slsk': {'username': '', 'files': []}}}):
        resp = music_routes.use_release.__wrapped__()
        assert not (resp[0] if isinstance(resp, tuple) else resp).get_json()['success']


def test_search_reads_answers_only_once_slskd_has_finished(monkeypatch):
    calls, polls = [], iter([{'state': 'InProgress'}, {'state': 'InProgress'}, {'state': 'Completed, TimedOut', 'isComplete': True}])
    monkeypatch.setattr(slsk.time, 'sleep', lambda s: None)

    def call(cfg, method, path, **kw):
        calls.append((method, path.split('/')[-1] if '/' in path else path))
        if method == 'post':
            assert kw['json']['searchTimeout'] == slsk.SEARCH_COLLECT * 1000
            return None
        if path.endswith('/responses'):
            return [{'username': 'u', 'files': [{'filename': 'a.flac'}], 'hasFreeUploadSlot': True}]
        if method == 'get':
            return next(polls)
    monkeypatch.setattr(slsk, '_call', call)
    out = slsk.search({'url': 'x', 'key': 'k'}, 'Sub Urban cradles')
    assert out[0]['username'] == 'u' and [c for c in calls if c[1] == 'responses'] == [('get', 'responses')]
    assert calls.index(('get', 'responses')) > 3  # after the third poll said finished
    monkeypatch.setattr(slsk, '_call', lambda *a, **k: {'state': 'InProgress'} if a[1] == 'get' else None)
    monkeypatch.setattr(slsk, 'SEARCH_WAIT', -1)  # the wait is over before slskd says finished
    with pytest.raises(slsk.SlskError):
        slsk.search({'url': 'x', 'key': 'k'}, 'never ends')  # an unfinished search is not "nobody has it"


def test_song_words_keep_the_remix_and_drop_the_noise():
    assert slsk.song_words('Water Verve (Mixed) - DJ Quicksilver Remix') == ['water', 'verve', 'dj', 'quicksilver', 'remix']
    assert slsk.song_words('CAN\'T STOP THE FEELING! (from DreamWorks Animation\'s "TROLLS")') == ['cant', 'stop', 'the', 'feeling']
    assert slsk.song_words('Home (with Machine Gun Kelly, X Ambassadors & Bebe Rexha)') == ['home']
    assert slsk.song_words('Zombie x O Fortuna') == ['zombie', 'o', 'fortuna']
    qs = slsk.song_queries('Mark Van Dale', 'Water Verve (Mixed) - DJ Quicksilver Remix')
    assert qs[0] == ('Mark Van Dale water verve dj quicksilver remix', True) and qs[1] == ('Mark Van Dale water verve', True)
    assert ('water verve dj quicksilver remix', False) in qs  # the title alone, last


def test_a_remix_needs_its_remixers_file_and_mashups_match_either_way():
    results = [_resp('orig', [('Mark Van Dale\\Water Verve.flac', 400, None)]),
               _resp('remix', [('Mark Van Dale\\Water Verve (DJ Quicksilver Remix).flac', 420, None)])]
    found = slsk.song_candidates(results, 'Mark Van Dale', 'Water Verve (Mixed) - DJ Quicksilver Remix', 420000, 'flac', False)
    assert [c['username'] for c in found] == ['remix']
    mash = [_resp('vs', [('BTSM\\Black Tiger Sex Machine - Zombie vs O Fortuna.mp3', 210, 320)])]
    assert slsk.song_candidates(mash, 'Black Tiger Sex Machine', 'Zombie x O Fortuna', 210000, 'flac', False)


def test_another_artist_name_counts_only_with_the_exact_length():
    results = [_resp('mgk', [('Machine Gun Kelly\\Home.flac', 225, None)]), _resp('other', [('Some Band\\Home.flac', 300, None)])]
    found = slsk.song_candidates(results, 'mgk', 'Home', 225000, 'flac', True)
    assert [c['username'] for c in found] == ['mgk']  # "Some Band - Home" is 75 s off: another song
    assert slsk.song_candidates(results, 'mgk', 'Home', 0, 'flac', True) == []  # no length known: the artist must match


def test_find_song_tries_the_next_wording_when_no_one_answers(monkeypatch):
    asked = []
    monkeypatch.setattr(slsk, 'search', lambda cfg, text: asked.append(text) or (
        [_resp('u', [('Music\\Water Verve - DJ Quicksilver Remix.flac', 420, None)])] if text == 'water verve dj quicksilver remix' else []))
    found, answered = slsk.find_song({}, 'Mark Van Dale', 'Water Verve (Mixed) - DJ Quicksilver Remix', 420000, 'flac', False)
    assert [c['username'] for c in found] == ['u'] and answered == 1
    assert asked[0].startswith('Mark Van Dale') and asked[-1] == 'water verve dj quicksilver remix'
