"""Local music downloads through qBittorrent (music/local.py, music/qbit.py), against a fake qBittorrent."""
import os
import time
from types import SimpleNamespace

import pytest

import database  # noqa: F401  (app import order)
from music import local, mounts, qbit, retry, store, worker

H = 'a' * 40


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, '_useless', {})
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    return tmp_path


class FakeQbit:
    def __init__(self):
        self.added, self.deleted, self.kept, self.limits, self.started = [], [], [], [], []
        self.torrents_ = {}   # hash -> info
        self.files_ = {}      # hash -> files

    def ensure_category(self, category, path):
        pass

    def add(self, magnet, save_path, category):
        self.added.append((magnet, save_path, category))
        self.torrents_[H] = {'hash': H, 'state': 'stoppedDL', 'name': 'A-B'}

    def info(self, h):
        return self.torrents_.get(h)

    def torrents(self, category):
        return list(self.torrents_.values())

    def files(self, h):
        return self.files_.get(h, [])

    def keep_only(self, h, keep, every):
        self.kept.append(sorted(keep))

    def share_limits(self, h, ratio, minutes):
        self.limits.append((ratio, minutes))

    def start(self, h):
        self.started.append(h)

    def delete(self, h, delete_files):
        self.deleted.append((h, delete_files))
        self.torrents_.pop(h, None)


@pytest.fixture
def qb(db, tmp_path, monkeypatch):
    fake = FakeQbit()
    dl = tmp_path / 'dl'
    dl.mkdir()
    cfg = {'on': True, 'url': 'http://q', 'username': 'u', 'password': 'p', 'category': 'clyde-music', 'path': str(dl),
           'qbit_path': '/q/dl', 'seed_ratio': 1.0, 'seed_days': 7.0, 'vpn_url': '', 'vpn_key': '', 'order': 'last', 'mode': 'all'}
    monkeypatch.setattr(qbit, 'settings', lambda: dict(cfg))
    monkeypatch.setattr(qbit, 'client', lambda c=None: fake)
    monkeypatch.setattr(worker, 'unavailable_for_local', lambda: '')
    monkeypatch.setattr(worker, '_magnet', lambda r: f"magnet:?xt=urn:btih:{H}")
    monkeypatch.setattr(worker, '_add_not_wanted', lambda r, name: fake.deleted.append(('not-wanted', r['hash'])))
    fake.cfg, fake.dl = cfg, dl
    return fake


def _album(only=None):
    store.add('m1', artist='A', title='B', only=only or [])
    store.update('m1', tracks=[{'title': 'One', 'n': 1}, {'title': 'Two', 'n': 2}])
    local.queue('m1')
    return store.get('m1')


def test_an_album_downloads_with_only_its_audio_then_seeds(qb, monkeypatch):
    monkeypatch.setattr(local, '_candidates', lambda album, cfg: [{'name': 'A-B-FLAC', 'key': 'k1', 'quality': 'flac', 'seeders': 9}])
    finished = []
    monkeypatch.setattr(worker, '_finish', lambda mount, album, job, info, cfg, key='', release=None:
                        finished.append((type(mount).__name__, mount.files(job)[1], job, key)) or True)
    monkeypatch.setattr(worker, 'settings', lambda: {'library_path': '/l'})
    _album()
    local.check(store.downloads())
    assert qb.added == [(f'magnet:?xt=urn:btih:{H}', f'/q/dl/{H}', 'clyde-music')]  # stops once the file list is in
    assert store.get('m1')['job_id'] == local.PREFIX + H and store.downloads()[0]['hash'] == H
    local.check(store.downloads())  # no file list yet: waits
    assert qb.kept == []
    qb.files_[H] = [{'index': 0, 'name': 'A-B/01 One.flac', 'size': 10, 'progress': 0, 'priority': 1},
                    {'index': 1, 'name': 'A-B/cover.jpg', 'size': 1, 'progress': 0, 'priority': 1},
                    {'index': 2, 'name': 'A-B/02 Two.flac', 'size': 10, 'progress': 0, 'priority': 1}]
    local.check(store.downloads())
    assert qb.kept == [[0, 2]] and qb.limits == [(1.0, 7 * 1440)] and qb.started == [H]
    for f in qb.files_[H]:
        f['priority'] = 1 if f['index'] != 1 else 0
        f['progress'] = 0.5
    local.check(store.downloads())
    assert store.get('m1')['error'] == 'Downloading on qBittorrent: 50%'
    for f in qb.files_[H]:
        f['progress'] = 1
    folder = qb.dl / H / 'A-B'
    folder.mkdir(parents=True)
    for n in ('01 One.flac', '02 Two.flac'):
        (folder / n).write_bytes(b'fLaC')
    local.check(store.downloads())
    assert finished and finished[0][0] == 'Local' and finished[0][2] == local.PREFIX + H and finished[0][3] == 'k1'
    assert sorted(os.path.basename(p) for p in finished[0][1]) == ['01 One.flac', '02 Two.flac']
    assert store.downloads() == [] and qb.deleted == []  # seeding goes on
    qb.torrents_[H]['state'] = 'stoppedUP'  # qBittorrent stopped it at the limit
    local.sweep_seeding()
    assert qb.deleted == [(H, False)] and (folder / '01 One.flac').exists()  # out of qBittorrent, files kept


def test_no_seeding_removes_the_torrent_at_once(qb, monkeypatch):
    qb.cfg['seed_ratio'] = 0
    assert local._limits(qb.cfg) == (0, 0)
    qb.cfg.update(seed_ratio=-1, seed_days=-1)
    assert local._limits(qb.cfg) == (-1, -1)
    qb.cfg.update(seed_ratio=2, seed_days=0.5)
    assert local._limits(qb.cfg) == (2, 720)


def test_the_vpn_must_be_up(qb, monkeypatch):
    monkeypatch.setattr(local, '_candidates', lambda album, cfg: [{'name': 'A-B-FLAC', 'key': 'k1', 'quality': 'flac', 'seeders': 9}])
    monkeypatch.setattr(qbit, 'vpn_status', lambda cfg=None: (False, 'the VPN is stopped'))
    _album()
    local.check(store.downloads())
    assert qb.added == []


def test_a_song_keeps_only_its_file(qb, monkeypatch):
    store.add('s1', artist='Avicii', title='Levels', only=['Levels'])
    store.update('s1', tracks=[{'title': 'Levels', 'n': 0}])
    local.queue('s1', 1, 0)
    monkeypatch.setattr(local, '_candidates', lambda album, cfg: [{'name': 'Avicii Discography', 'key': 'k', 'hash': H, 'quality': 'mp3', 'seeders': 50}])
    local.check(store.downloads())
    qb.files_[H] = [{'index': 0, 'name': 'Avicii/2011 - Levels/01 - Avicii - Levels.mp3', 'size': 9, 'progress': 0, 'priority': 1},
                    {'index': 1, 'name': 'Avicii/2013 - True/01 - Avicii - Wake Me Up.mp3', 'size': 9, 'progress': 0, 'priority': 1}]
    local.check(store.downloads())
    assert qb.kept == [[0]] and store.listing(H)  # the pack's file list is remembered


def test_stalled_or_useless_torrents_make_way_for_the_next(qb, monkeypatch):
    cands = [{'name': 'A-B-FLAC', 'key': 'k1', 'quality': 'flac', 'seeders': 9}]
    monkeypatch.setattr(local, '_candidates', lambda album, cfg: cands)
    _album()
    local.check(store.downloads())
    qb.files_[H] = [{'index': 0, 'name': 'A-B/info.nfo', 'size': 1, 'progress': 0, 'priority': 1}]
    local.check(store.downloads())  # no audio in it
    assert qb.deleted == [(H, True)] and store.downloads()[0]['hash'] == '' and store.get('m1')['job_id'] == ''
    local.check(store.downloads())  # the next round: k1 was tried, none left -> the album fails and sleeps
    a = store.get('m1')
    assert store.downloads() == [] and a['state'] == store.FAILED and a['next_try'] and 'no torrent' in a['error']


def test_stalled_download(qb, monkeypatch):
    monkeypatch.setattr(local, '_candidates', lambda album, cfg: [{'name': 'A-B-FLAC', 'key': 'k1', 'quality': 'flac', 'seeders': 9}])
    _album()
    local.check(store.downloads())
    qb.files_[H] = [{'index': 0, 'name': 'A-B/01 One.flac', 'size': 10, 'progress': 0, 'priority': 1}]
    local.check(store.downloads())
    store.update_download('m1', moved_at=time.time() - local.STALLED - 1)
    local.check(store.downloads())
    assert qb.deleted == [(H, True)]


def test_removing_an_album_deletes_its_torrent_and_files_only_inside_the_download_folder(qb):
    (qb.dl / H).mkdir()
    (qb.dl / H / 'x.flac').write_bytes(b'x')
    qb.torrents_[H] = {'hash': H}
    local.forget(local.PREFIX + H)
    assert qb.deleted == [(H, True)] and not (qb.dl / H).exists()
    outside = qb.dl.parent / 'keep'
    outside.mkdir()
    local._rmtree(str(outside), qb.cfg)
    local._rmtree(str(qb.dl), qb.cfg)  # never the folder itself
    assert outside.exists() and qb.dl.exists()


def test_local_files_are_ready_as_they_are(tmp_path):
    f = tmp_path / 'a.flac'
    f.write_bytes(b'x')
    assert mounts.Local([str(f), str(tmp_path / 'b.jpg')]).files('qbit-x') == (mounts.READY, [str(f)])
    assert mounts.Local([str(tmp_path / 'gone.flac')]).files('qbit-x')[0] == mounts.GONE


def test_nothing_cached_queues_the_album_for_qbittorrent(db, monkeypatch):
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: object())
    monkeypatch.setattr(worker, 'settings', lambda: {'source': 'debrid', 'quality': 'flac', 'library_path': '/l'})
    monkeypatch.setattr(worker, 'search_torrents', lambda a, b, **k: [])
    monkeypatch.setattr(worker, 'search_indexers', lambda a, b: [])
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'tracks': [], 'min_tracks': 1})
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: True))
    on = [True]
    monkeypatch.setattr(local, 'can_download', lambda: on[0])
    store.add('m1', artist='A', title='B')
    worker._fetch('m1')
    assert store.get('m1')['state'] == store.DOWNLOADING and store.downloads()[0]['via'] == 'local'
    on[0] = False
    store.drop_download('m1')
    store.update('m1', state=store.WANTED)
    worker._fetch('m1')
    assert store.get('m1')['state'] == store.FAILED  # off (the default): as before
    store.delete('x1')
    store.add('x1', artist='A', title='B', only=['S'])  # an import's album: its songs go their own way
    on[0] = True
    worker._fetch('x1')
    assert store.get('x1')['state'] == store.FAILED


def test_settings_need_a_real_download_folder(tmp_path):
    from music import config
    assert 'qBittorrent address' in config.prepare({'local_download': True, 'download_path': str(tmp_path)}, {})
    assert 'download folder' in config.prepare({'local_download': True, 'qbit_url': 'http://q', 'download_path': '/nope'}, {})
    new = {'local_download': True, 'qbit_url': 'http://q/', 'download_path': f'{tmp_path}/', 'seed_ratio': 'x', 'seed_days': -5}
    assert config.prepare(new, {}) == ''
    assert new['qbit_url'] == 'http://q' and new['seed_ratio'] == 1.0 and new['seed_days'] == -1.0
    assert config.prepare({'local_download': False, 'download_path': '/nope'}, {}) == ''  # off: not checked


class FakeResponse:
    def __init__(self, status=200, text='Ok.', data=None):
        self.status_code, self.text, self._data = status, text, data

    def json(self):
        return self._data


def test_qbit_client_logs_in_again_when_the_session_expires(monkeypatch):
    c = qbit.Client('http://q/', 'u', 'p')
    calls, answers = [], {'auth/login': [FakeResponse(), FakeResponse()], 'app/version': [FakeResponse(403), FakeResponse(text='v5.0.2')]}
    monkeypatch.setattr(c.session, 'post', lambda url, **k: calls.append(url) or answers['auth/login'].pop(0))
    monkeypatch.setattr(c.session, 'request', lambda m, url, **k: calls.append(url) or answers[url.split('/api/v2/')[1]].pop(0))
    assert c.version() == 'v5.0.2'
    assert [u.split('/api/v2/')[1] for u in calls] == ['auth/login', 'app/version', 'auth/login', 'app/version']
    assert c.session.headers['Referer'] == 'http://q'


def test_share_limits_send_what_qbittorrent_5_requires(monkeypatch):
    c = qbit.Client('http://q', 'u', 'p')
    c._logged_in = True
    sent = []
    monkeypatch.setattr(c.session, 'request', lambda m, url, **k: sent.append(k['data']) or FakeResponse())
    c.share_limits(H, 1.0, 10080)
    assert sent[0]['shareLimitAction'] == 'Stop' and 'shareLimitsMode' in sent[0] and sent[0]['seedingTimeLimit'] == 10080


def test_qbit_5_answers_a_login_with_204(monkeypatch):
    c = qbit.Client('http://q', 'u', 'p')
    monkeypatch.setattr(c.session, 'post', lambda url, **k: FakeResponse(204, ''))
    monkeypatch.setattr(c.session, 'request', lambda m, url, **k: FakeResponse(text='v5.3.1'))
    assert c.version() == 'v5.3.1'


def test_qbit_client_bad_login_and_4x_resume(monkeypatch):
    c = qbit.Client('http://q', 'u', 'bad')
    monkeypatch.setattr(c.session, 'post', lambda url, **k: FakeResponse(text='Fails.'))
    with pytest.raises(qbit.QbitError, match='refused the login'):
        c.version()
    c._logged_in = True
    seen = []
    monkeypatch.setattr(c.session, 'request', lambda m, url, **k: seen.append(url.split('/api/v2/')[1]) or
                        FakeResponse(404 if url.endswith('/start') else 200))
    c.start(H)
    assert seen == ['torrents/start', 'torrents/resume']


def test_vpn_status(monkeypatch):
    cfg = {'vpn_url': 'http://g:8000', 'vpn_key': 'k'}
    answers = {'/v1/vpn/status': FakeResponse(data={'status': 'running'}), '/v1/publicip/ip': FakeResponse(data={'public_ip': '1.2.3.4'})}
    monkeypatch.setattr(qbit.requests, 'get', lambda url, headers=None, timeout=None: answers[url[len('http://g:8000'):]])
    assert qbit.vpn_status(cfg) == (True, '1.2.3.4')
    answers['/v1/vpn/status'] = FakeResponse(data={'status': 'stopped'})
    assert qbit.vpn_status(cfg) == (False, 'the VPN is stopped')
    assert qbit.vpn_status({'vpn_url': '', 'vpn_key': ''}) == (True, '')



def test_songs_go_to_qbittorrent_only_when_local_downloads_are_on(qb, monkeypatch):
    from music import importer
    iid = store.add_request({'artist': 'A', 'title': 'S'})
    s = {**store.import_songs(iid)[0], 'year': '', 'cover': '', 'credit': ''}
    assert importer._download(s) and store.downloads()[0]['via'] == 'local'
    store.drop_download(store.downloads()[0]['mbid'])
    qb.cfg['on'] = False
    assert importer._download(s) is False and store.downloads() == []


def test_an_old_real_debrid_download_row_moves_to_qbittorrent_or_fails(qb, monkeypatch):
    """Rows left by the removed Real-Debrid downloads."""
    iid = store.add_request({'artist': 'A', 'title': 'S'})
    store.add('s1', artist='A', title='S', only=['S'])
    store.add_download('s1', iid, 0, via='rd')
    monkeypatch.setattr(local, 'check', lambda rows: None)
    worker.check_downloads()
    assert store.downloads()[0]['via'] == 'local'
    store.add('s2', artist='A', title='T', only=['T'])
    store.add_download('s2', iid, 0, via='rd')
    qb.cfg['on'] = False
    worker.check_downloads()
    assert store.get('s2') is None


def test_first_skips_cached_sources_for_albums(qb, monkeypatch):
    qb.cfg['order'] = 'first'
    monkeypatch.setattr(worker, 'unavailable', lambda: pytest.fail('no cached search when local is first'))
    store.add('m1', artist='A', title='B')
    worker._fetch('m1')
    assert store.downloads()[0]['via'] == 'local' and store.get('m1')['state'] == store.DOWNLOADING


def test_queue_view_for_the_queue_page(db):
    now = time.time()
    store.add('a1', artist='A', title='Album One')
    store.update('a1', state=store.WORKING)
    store.add('a2', artist='B', title='Two')
    store.update('a2', state=store.DOWNLOADING)
    store.add_download('a2', None, None, via='local')
    store.update_download('a2', selected=1, progress=0.42)
    store.add('a3', artist='C', title='Three')
    store.update('a3', state=store.FAILED, next_try=now + 600)
    store.add('a4', artist='D', title='Four')
    store.update('a4', state=store.FAILED, blacklisted=now)
    store.add('a5', artist='E', title='Done')
    store.update('a5', state=store.READY)
    iid = store.add_request({'artist': 'F', 'title': 'Song'})
    store.set_import(iid, state='fetching')
    v = store.queue_view(now)
    assert [(i['name'], i['status']) for i in v['items']] == [
        ('A - Album One', 'Searching'), ('B - Two', 'Downloading on qBittorrent 42%'), ('C - Three', 'Sleeping')]
    assert v['blacklisted'] == 1 and v['waiting'] == 1


def test_a_torrent_no_tracker_seeds_is_dropped_after_five_minutes(qb, monkeypatch):
    monkeypatch.setattr(local, '_candidates', lambda album, cfg: [{'name': 'A-B-FLAC', 'key': 'k1', 'quality': 'flac', 'seeders': 9}])
    _album()
    local.check(store.downloads())
    qb.torrents_[H].update(num_complete=0, num_seeds=0)
    local.check(store.downloads())
    assert qb.deleted == []  # just added: its trackers may not have answered yet
    store.update_download('m1', started=time.time() - local.NO_SEEDERS_WAIT - 1)
    qb.torrents_[H]['num_complete'] = 1  # one seeder somewhere: it waits
    local.check(store.downloads())
    assert qb.deleted == []
    qb.torrents_[H]['num_complete'] = 0
    local.check(store.downloads())
    assert qb.deleted == [(H, True)]


def test_search_releases_ranks_like_the_automatic_search(db, monkeypatch):
    monkeypatch.setattr(worker, 'settings', lambda: {'quality': 'flac', 'source': 'usenet', 'library_path': '/l'})
    monkeypatch.setattr(worker, '_debrid', lambda: object())
    monkeypatch.setattr(worker, 'not_wanted', lambda r: False)
    monkeypatch.setattr(worker, 'search_indexers', lambda a, b: [{'name': 'A-B-MP3-2008-X', 'bytes': 1e8, 'url': 'http://n/1', 'indexer': 'N'}])
    monkeypatch.setattr(worker, 'search_torrents', lambda a, b: [
        {'name': 'A - B (2008) [FLAC]', 'bytes': 3e8, 'magnet': 'magnet:?xt=urn:btih:' + 'a' * 40, 'indexer': 'J', 'seeders': 2},
        {'name': 'A - B (2008) FLAC', 'bytes': 3.1e8, 'magnet': 'magnet:?xt=urn:btih:' + 'b' * 40, 'indexer': 'J', 'seeders': 50}])
    album = {'mbid': 'm', 'artist': 'A', 'title': 'B', 'tracks': [{'title': 'x'}], 'only': [], 'tried': []}
    out = worker.search_releases(album)
    assert [(r['quality'], r.get('seeders'), r['source']) for r in out] == [('flac', 50, 'torrent'), ('flac', 2, 'torrent'), ('mp3', None, 'usenet')]


def test_a_picked_torrent_no_one_has_cached_goes_to_qbittorrent(qb, monkeypatch):
    store.add('m1', artist='A', title='B')
    store.update('m1', tracks=[{'title': 'One'}])
    monkeypatch.setattr(worker.mounts, 'get', lambda: object())
    monkeypatch.setattr(worker, '_debrid', lambda: object())
    monkeypatch.setattr(worker, '_submit', lambda mount, mbid, r: '')  # not cached
    r = {'name': 'A - B FLAC', 'key': 'k9', 'magnet': f'magnet:?xt=urn:btih:{H}', 'quality': 'flac'}
    worker._use_release('m1', r)
    d = store.downloads()[0]
    assert d['via'] == 'local' and 'k9' in d['pick']
    monkeypatch.setattr(local, '_candidates', lambda album, cfg: pytest.fail('a pick is the only release tried'))
    local.check(store.downloads())
    assert qb.added and store.downloads()[0]['release_key'] == 'k9'


def test_a_picked_release_that_fails_says_so(db, monkeypatch):
    monkeypatch.setattr(local, 'can_download', lambda: False)
    monkeypatch.setattr(worker.mounts, 'get', lambda: object())
    monkeypatch.setattr(worker, '_debrid', lambda: object())
    monkeypatch.setattr(worker, '_submit', lambda mount, mbid, r: '')
    store.add('m1', artist='A', title='B')
    worker._use_release('m1', {'name': 'A - B FLAC', 'key': 'k', 'magnet': 'magnet:x'})
    a = store.get('m1')
    assert a['state'] == store.FAILED and 'switch on local downloads' in a['error']


def test_use_release_endpoint_checks_the_release(db, monkeypatch):
    from flask import Flask
    from routes import music_routes
    app = Flask(__name__)
    used = []
    monkeypatch.setattr(worker, 'use_release', lambda mbid, r: used.append((mbid, r)))
    store.add('5990b23f-6412-3eaf-989c-a4831f4f95f7', artist='A', title='B')

    def post(body):
        with app.test_request_context('/music/api/use-release', method='POST', json=body):
            resp = music_routes.use_release.__wrapped__()
            return (resp[0] if isinstance(resp, tuple) else resp).get_json()
    mbid = '5990b23f-6412-3eaf-989c-a4831f4f95f7'
    assert not post({'mbid': mbid, 'release': {'name': 'x', 'key': 'k', 'source': 'usenet', 'url': 'file:///etc/passwd'}})['success']
    assert not post({'mbid': mbid, 'release': {'name': 'x', 'key': 'k', 'source': 'torrent', 'magnet': 'javascript:1'}})['success']
    assert post({'mbid': mbid, 'release': {'name': 'x', 'key': 'k', 'source': 'usenet', 'url': 'https://n/get/1', 'extra': 1}})['success']
    assert used[-1] == (mbid, {'name': 'x', 'url': 'https://n/get/1', 'key': 'k'})


def test_cache_check_for_the_release_list(db, monkeypatch):
    class P:
        PROVIDER_NAME = 'TorBox'
        added, removed = [], []

        def add_music(self, magnet, on_added, wanted=None):
            self.added.append((magnet, wanted is not None))
            return 't1' if 'a' * 40 in magnet else None

        def remove_torrent(self, tid, reason=None):
            self.removed.append(tid)
    p = P()
    monkeypatch.setattr(worker, '_debrid', lambda: p)
    monkeypatch.setattr(worker, '_cache_known', {})
    monkeypatch.setattr(worker, 'ADD_EVERY', 0)
    cached = {'name': 'x', 'magnet': 'magnet:?xt=urn:btih:' + 'a' * 40, 'key': 'k1'}
    assert worker.debrid_name() == 'TorBox'
    assert worker.release_cached(cached) is True and p.removed == ['t1']  # checked, then taken off the account
    assert worker.release_cached(cached) is True and len(p.added) == 1  # remembered
    assert worker.release_cached({'name': 'y', 'magnet': 'magnet:?xt=urn:btih:' + 'b' * 40, 'key': 'k2'}, 'A', 'Song') is False
    assert p.added[-1][1] is True  # a song: only its file counts
    assert worker.release_cached({'name': 'u', 'url': 'http://n/1', 'key': 'k3'}) is None  # usenet: not a debrid question


def test_use_skips_the_debrid_service_for_a_torrent_known_uncached(qb, monkeypatch):
    store.add('m1', artist='A', title='B')
    monkeypatch.setattr(worker.mounts, 'get', lambda: object())
    monkeypatch.setattr(worker, '_debrid', lambda: object())
    monkeypatch.setattr(worker, '_submit', lambda *a: pytest.fail('known uncached: straight to qBittorrent'))
    monkeypatch.setattr(worker, '_cache_known', {H: (False, time.time())})
    worker._use_release('m1', {'name': 'A - B', 'key': 'k', 'magnet': f'magnet:?xt=urn:btih:{H}'})
    assert store.downloads()[0]['via'] == 'local'


def test_queue_view_merges_the_same_music(db):
    now = time.time()
    store.add('d1', artist='Dax', title='Depression')
    store.update('d1', state=store.DOWNLOADING)
    iid = store.add_request({'artist': 'Dax', 'title': 'Depression'})
    retry.fail_songs(iid, [0])
    v = store.queue_view(now)
    assert [i['name'] for i in v['items']] == ['Dax - Depression'] and v['items'][0]['also'] == 1


def test_an_imports_own_album_entry_is_not_downloaded_as_an_album(db, monkeypatch):
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: object())
    monkeypatch.setattr(worker, 'settings', lambda: {'source': 'debrid', 'quality': 'flac', 'library_path': '/l'})
    monkeypatch.setattr(worker, 'search_torrents', lambda a, b, **k: [])
    monkeypatch.setattr(worker, 'search_indexers', lambda a, b: [])
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: True))
    monkeypatch.setattr(local, 'can_download', lambda: True)
    store.add('x-abc', artist='A', title='B')
    worker._fetch('x-abc')
    assert store.downloads() == [] and store.get('x-abc')['state'] == store.FAILED


def test_search_releases_searches_torrents_fresh(db, monkeypatch):
    calls = []
    monkeypatch.setattr(store, 'cached_search', lambda key, since: calls.append(key) or [])
    monkeypatch.setattr(worker, 'get_setting', lambda s, *a: {} if s == 'Scrapers' else None)
    worker.search_torrents('A', 'B')
    assert calls  # an ordinary search uses what was kept
    calls.clear()
    worker._fresh.on = True
    try:
        worker.search_torrents('A', 'B')
    finally:
        worker._fresh.on = False
    assert calls == []


def test_an_imports_musicbrainz_album_is_not_downloaded_as_an_album(db, monkeypatch):
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: object())
    monkeypatch.setattr(worker, 'settings', lambda: {'source': 'debrid', 'quality': 'flac', 'library_path': '/l'})
    monkeypatch.setattr(worker, 'search_torrents', lambda a, b, **k: [])
    monkeypatch.setattr(worker, 'search_indexers', lambda a, b: [])
    monkeypatch.setattr(worker.catalog, 'details', lambda m: {'tracks': [], 'min_tracks': 1})
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: True))
    monkeypatch.setattr(local, 'can_download', lambda: True)
    store.add('cfb6d690-2574-499d-b88f-9042c1e02bc4', artist='A', title='B')
    worker.fetch_now('cfb6d690-2574-499d-b88f-9042c1e02bc4')  # how the import fetches
    assert store.downloads() == []



def test_qbittorrent_for_albums_only_by_default(qb, monkeypatch):
    from music import slsk
    monkeypatch.setattr(slsk, 'available', lambda cfg=None: False)
    qb.cfg['mode'] = 'albums'
    assert local.can_download() and not local.can_download(song=True)  # a song: no source without Soulseek
    store.add('s1', artist='A', title='S', only=['S'])
    local.queue('s1', None, None)
    monkeypatch.setattr(local, '_candidates', lambda album, cfg: pytest.fail('songs are not searched on qBittorrent'))
    local.check(store.downloads())
    assert store.downloads() == []
    qb.cfg['mode'] = 'off'
    assert not local.can_download()


def test_a_running_song_torrent_stops_when_qbittorrent_is_for_albums_only(qb, monkeypatch):
    monkeypatch.setattr(local, '_candidates', lambda album, cfg: [{'name': 'A-S', 'key': 'k1', 'quality': 'mp3', 'seeders': 9}])
    iid = store.add_request({'artist': 'A', 'title': 'S'})
    store.add('s1', artist='A', title='S', only=['S'])
    local.queue('s1', iid, 0)
    local.check(store.downloads())
    assert qb.added
    qb.cfg['mode'] = 'albums'
    local.check(store.downloads())
    assert qb.deleted == [(H, True)] and store.downloads() == [] and store.import_songs(iid, 'failed')


def test_removing_a_torrent_keeps_files_another_library_entry_links_to(qb, tmp_path):
    # A chart pack gave song A; its torrent is now removed for song B (or B is removed): A's file stays.
    (qb.dl / H).mkdir()
    (qb.dl / H / 'a.flac').write_bytes(b'a')
    (qb.dl / H / 'b.flac').write_bytes(b'b')
    lib = tmp_path / 'lib'
    lib.mkdir()
    (lib / 'a.flac').symlink_to(qb.dl / H / 'a.flac')
    store.add('songA', artist='A', title='Song A', only=['Song A'])
    store.update('songA', files=[str(lib / 'a.flac')], state=store.READY)
    qb.torrents_[H] = {'hash': H}
    local.forget(local.PREFIX + H)
    assert qb.deleted == [(H, False)]
    assert (qb.dl / H / 'a.flac').exists() and not (qb.dl / H / 'b.flac').exists()
